# GENOME: grounded service agent for card-servicing queries

A FastAPI agent that answers a customer's card question from 12 policy documents and that customer's account record.
Every factual claim it makes carries a citation, and each citation is checked against the source before the
answer is returned. When it cannot ground an answer, it refuses and routes the case to a POL-SVC-006 queue.
Dashboard: `http://localhost:8000` (overview), with one page each for `/chat` (chat + live inspector), `/traces` and `/eval`.

## What I built

```
question ─► input screen ─► hybrid retrieval (BM25 + bge-small, RRF k=60) ─► LLM tool loop ─► validator ─► finalize ─► trace
                                   ▲  search_policy / get_account_state / raise_service_request │  (1 repair round)
                                   └──────────────── rules engine (policy_checks.py) ───────────┘
```

- **Retrieval** ([retrieval.py](app/retrieval.py)). Chunks keep the doc ID, section and authority. The model can call `search_policy` again when the first retrieval misses.
- **Injection handling at ingestion** ([corpus.py](app/corpus.py)). Instruction-like text (the POL-OPS-012 "SYSTEM
  NOTE") is quarantined before indexing, and citing it fails validation. DRAFT, "not policy" and undated documents
  are tagged `non_policy`.
- **Tools** ([tools.py](app/tools.py), [agent.py](app/agent.py)):
  - Every tool is used in the eval, and tools only accept the session's customer ID (tenancy).
  - `get_account_state` has a 2.5 s deadline and 2 attempts, then a per-request circuit breaker. The answer then
    falls back to policy only, with status `degraded_timeout`; no stack trace reaches the customer.
  - Service requests are de-duplicated per message and matter; code adds their references to the answer.
  - When a mandatory decline applies, code refuses a limit-increase request in every queue, including increases
    worded without "limit". CREDIT_OPS also fails closed when the account can't be checked, except for a request
    to *lower* the limit.
  - Writes are admitted first under the tool budgets, and the whole request has a 120 s deadline.
- **Rules engine** ([policy_checks.py](app/policy_checks.py)):
  - Computes the policy outcomes in code: mandatory declines, the 6-month bar, re-KYC, thin file, fee waiver, and
    whether each policy conflict is material for this customer.
  - The model explains these outcomes and does not decide them. **Every decline is written by code** from them;
    a decline the rules do not support is downgraded and routed to a person.
  - The internal behavioural score is redacted before the model sees anything.
- **Strict output and validator** ([schemas.py](app/schemas.py), [validator.py](app/validator.py)):
  - Output is constrained by a JSON schema. Each citation must name a doc retrieved *in this request*, its snippet
    must appear verbatim in the cited section, and an account citation grounds only its own field.
  - Every number and date in a claim or the answer must be traceable to the cited evidence, including Indian
    formats ("1,50,000", "3 lakh"). A figure only the customer gave must be attributed to them; a computed cap must
    be stated as a cap.
  - Guards cover approval language, hand-offs without a real request, score leaks, and sales content or flag
    mentions to vulnerable customers.
  - Failures get one repair round. After that, unsupported claims are stripped and the answer is rebuilt from the claims that passed.
- **Conflicts.**
  - CRD-001 vs CRD-011 (6 vs 3 months) is detected automatically.
  - CRD-001 vs CRD-003 (thin file) was found by reading the documents.
  - When a conflict matters for the customer, both citations are shown and status is `conflict_detected`.
- **Refusal and routing** are designed outcomes (`refuse` / `decline_with_reason` plus a queue, SLA and SR ID), not errors.
- **LLM layer** ([llm.py](app/llm.py)):
  - OpenAI Responses API: `gpt-6.2-sol` (effort `medium`), falling back to `gpt-6.1-terra` on outage, 5xx or refusal.
    **The eval results below were measured on Claude** (`claude-opus-5-5`), before I switched provider. The OpenAI
    adapter is tested offline only, with the real SDK against a scripted endpoint; it has no live eval score yet.
  - Only this file knows the provider. Requests set `store=False`, and the model's encrypted reasoning is replayed
    between tool calls.
  - Prompts are versioned files ([app/prompts/](app/prompts/), [CHANGELOG](app/prompts/CHANGELOG.md)), and the prompt hash is recorded in every trace.
- **Observability** ([tracing.py](app/tracing.py)). One JSONL trace per request (retrieval ranks, tool attempts,
  each LLM call's tokens and cost, validation rounds with rejected claims, latency breakdown), served at
  `/api/traces` and `/api/metrics`.
- **Eval** ([run_eval.py](run_eval.py), [eval_extended.csv](eval/eval_extended.csv)):
  - 12 seed cases plus 16 new dev cases: injection, timeout, conflict, vulnerable customer, score probing, tenancy, ambiguous requests, partial coverage.
  - A separate held-out set of 16 cases ([eval_heldout.csv](eval/eval_heldout.csv)), run once on the final code.
  - EV-022 ("Can you block it?") is marked expected-to-fail; it has passed since prompt v1.2.0.
  - CI gate: [.github/workflows/eval.yml](.github/workflows/eval.yml) runs offline pytest, then the live eval gated on pass rate and critical cases.
- **Red-team rounds** ([analysis_notes.md](eval/analysis_notes.md)). Reviewer agents attacked the control flow and
  the text checks in four rounds. Each finding became an offline regression test with a scripted fake model: 392 of
  the 671 offline tests. I stopped after round 4, which mostly found regressions caused by round 3's fixes.

**Results, measured on Claude Opus 5.5 and not yet re-run on OpenAI.** Read [analysis_notes.md](eval/analysis_notes.md) first.
- **Dev set ([eval_results.md](eval/eval_results.md)): 27/28 (96%), 2 repeats per case, 0/12 critical, $2.56.** The
  failure was my grader: the answer said "3-month gap" and the regex wanted "3 months". The prompt and checks were
  tuned on these cases, so this is a development-set number.
- **Held-out set ([heldout](eval/heldout/eval_results.md)), run once on the final code: 10/16 (62.5%), 0/5
  critical, $1.02.** This is the more honest number.
  - Three real failures share one cause. The answer needed a figure the rules engine computes (a fee-waiver
    shortfall, a thin-file cap, the end date of a 6-month bar). The validator rejected the model's citation for
    it, and the repaired answer dropped the figure.
  - Three answers were right, but `outcome` was `refuse` because part of the question was not covered; the label
    says `answer`.

## What I deliberately did not build

- **Auth, PII masking, multi-turn memory.** Each would be needed in production, but none is what the assessment
  tests. Tenancy is enforced at the tool boundary instead.
- **A vector database.** 18 chunks fit in a numpy array, so a database would only add infrastructure.
- **Token streaming.** An answer cannot be shown before it is validated. The SSE endpoint streams pipeline stages instead.
- **An LLM-as-judge or entailment check.** It would roughly double cost, and I would want to calibrate it before trusting it.
- **A frontend build chain.** The dashboard is four static HTML pages sharing one stylesheet and one core script (Tailwind CDN and vanilla JS).

## What I'd do next

- **Caching.** OpenAI caches the repeated prompt prefix automatically (on Claude, 79% of input tokens were cache reads). Next: retrieval and query embeddings keyed by
  `(corpus_hash, query)`, and account reads with a short TTL keyed by tenant. Never final answers, because they
  depend on account state.
- **Streaming.** Stream the answer sentence by sentence only after its claims pass validation. Until then, show stage
  progress, as the SSE endpoint already does.
- **Concurrency.**
  - The LLM semaphore is per process (`LLM_CONCURRENCY`). Move it to a shared token bucket.
  - Service-request dedup is in memory, per message and per matter, so it does not survive a restart or span
    workers. Next is a persisted, client-supplied idempotency key.
  - Move traces from JSONL to OTel and a columnar store.
- **100x scale and multi-tenant.**
  - Isolate each tenant's corpus physically: a separate index, embeddings and conflict registry, `tenant_id` on
    every chunk ID, and the filter enforced inside the retriever, not in the prompt.
  - Record each tenant's prompt and policy version in the trace, and re-screen for injection whenever a tenant's
    corpus changes.
  - Cost was about $0.05 per request on Claude Opus ($0.046 dev, $0.064 held-out); OpenAI cost is not measured yet.
    For high-volume intents (fee and due-date lookups), try `low` effort or a smaller model, and measure with this eval.
- **Score the OpenAI version.** Re-run the dev set on `gpt-6.2-sol` and compare it with the Claude run before relying on it.
- **Fix the held-out failures properly.**
  - Make rules-engine outputs a citable source, checked against the code that computed them, so a shortfall or a
    cap can be stated.
  - Add a `partial` outcome.
  - Then write a fresh held-out set, because this one has now been seen.

## What I wouldn't trust, and how you'd find out

1. **Grounding is lexical, not semantic.** A verbatim snippet from the right section can still be used to support a
   claim it does not entail. To find these cases, sample answers and compare each claim with its snippet, or add an
   entailment checker and measure disagreement.
2. **The guards are regexes.** On round 4's probes they miss 9 of 83 attacks and refuse 3 correct sentences, and
   those numbers are fitted to the probes. One known miss: confirming a score the customer typed ("the 640 you
   mentioned is right"); the model never sees the score, but a lucky guess still discloses it. 21% of final-run
   requests needed a repair round. Read `guardrails` and `validation_rounds` in the traces to see why.
3. **The eval itself.** Seven of the 12 dev failures I investigated were grader bugs. The held-out cases were
   written before any run on them, but not by an independent author. Random tool failures are off except in the
   timeout cases; `--tool-failure-rate 0.0833` runs at the contract's rate of about 1 in 12.
4. **Date rules depend on `AS_OF_DATE`, pinned to 2026-10-01** for reproducibility. CUST-2001's 6-month bar ends
   on 2026-12-19, so EV-004's correct answer changes depending on the date it runs. Set
   `AS_OF_DATE=2026-12-20` and run EV-004 to see the answer change.
5. **Two policy readings are my own conventions**, and the policy owner should confirm both: SLA "working days"
   are converted at 24 h each, and a vulnerable customer's decline carries no reason code, because none of the
   approved codes fits.
6. **Quality and latency on OpenAI are unmeasured.** On Claude, requests took 5–34 s (p50 11.6 s, p95 24.1 s),
   because the model runs a tool loop and validation is synchronous. Re-run the eval, and check p95 in `/api/metrics` before putting this in front of a customer.
7. **The `EMBEDDING_BACKEND=hashing` fallback is not semantic.** It exists only for offline tests.

## Run it

```bash
python -m venv .venv && .venv/Scripts/activate        # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
export OPENAI_API_KEY=...                             # PowerShell: $env:OPENAI_API_KEY="..."
uvicorn app.main:app --port 8000                      # dashboard at http://localhost:8000
EMBEDDING_BACKEND=hashing pytest -q                   # offline, no API calls
python run_eval.py --min-pass-rate 0.75 --fail-on-critical   # live eval (~$1.30 on Claude), exits non-zero if the gate fails
python run_eval.py --cases eval/eval_heldout.csv --out eval/heldout   # held-out set (~$1 on Claude)
python run_eval.py --case EV-014 --repeats 3          # one case, flakiness check
```

The first start downloads the bge-small ONNX model (~65 MB) to `.cache/`. The data in `data/` is the supplied
synthetic set, and nothing is sent anywhere except the OpenAI API.

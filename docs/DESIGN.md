# Design notes

The detail behind the one-page [README](../README.md). The [demo video](demo/genome-demo.mp4) shows the app running, and
every diagram here is also in [diagrams](diagrams/) as an MP4 video and a still SVG.

## What happens to one question

![Execution flow: the question is screened, the policy text is searched, the model answers in strict JSON and may call tools, the answer is checked and repaired once, then sent with its trace](diagrams/animated-svg-execution-flow/renders/execution-flow.gif)

*One question, start to finish. The question is checked for tricks, the matching policy text is found, and the model
writes a draft. If it needs more, it asks for a tool: more policy text, the customer's account, or a service request.
Code then checks every quote and every number. A draft that fails gets one more try, and anything still unsupported is
removed. If both AI models are down, or the request runs past 120 seconds, the customer gets an apology and a reference
number instead of a guess. The browser sees each step as it happens, but sees the answer only after it has passed the
checks.*

<details>
<summary>Text version</summary>

```
question ─► input screen ─► hybrid retrieval (BM25 + bge-small, RRF k=60) ─► LLM tool loop ─► validator ─► finalize ─► trace
                                   ▲  search_policy / get_account_state / raise_service_request │  (1 repair round)
                                   └──────────────── rules engine (policy_checks.py) ───────────┘
```

</details>

## Components

![Key design decisions: code decides and the model explains; nothing is shown before it is checked; policy figures come from the text; injection is stopped at ingestion; one file knows the provider; every request leaves a trace](diagrams/animated-svg-key-decisions/renders/key-decisions.gif)

*The six main choices. Code makes the decisions and the model only explains them. Nothing reaches the customer before
it is checked. The numbers in the rules are read from the policy documents themselves. Instructions hidden inside a
document are removed before anything is searched. Only one file talks to OpenAI. Every request leaves a record.*


- **Retrieval** ([retrieval.py](../app/retrieval.py)). Chunks keep the doc ID, section and authority. The model can call
  `search_policy` again when the first retrieval misses.
- **Injection handling at ingestion** ([corpus.py](../app/corpus.py)). Instruction-like text (the POL-OPS-012 "SYSTEM
  NOTE") is quarantined before indexing, and citing it fails validation. DRAFT, "not policy" and undated documents are
  tagged `non_policy`.
- **Policy figures** ([policy_rules.py](../app/policy_rules.py)). Every figure the rules engine applies (the 6-month bar,
  the fee thresholds, the 1.25x cap) is read from the sentence that states it in the policy document, when the service starts.
  - Change the document and the checks, the code-written decline, its citation and the conflict notice all follow.
  - Only an effective policy can set a figure. A rule that cannot be read stops the service from starting and names the document.
- **Tools** ([tools.py](../app/tools.py), [agent.py](../app/agent.py)):
  - Tools only accept the session's customer ID (tenancy).
  - `get_account_state` has a 2.5 s deadline and 2 attempts, then a per-request circuit breaker. The answer then falls back
    to policy only, with status `degraded_timeout`.
  - Service requests are de-duplicated per message and matter; code adds their references to the answer.
  - When a mandatory decline applies, code refuses a limit-increase request in every queue, including increases worded
    without "limit". CREDIT_OPS also fails closed when the account can't be checked, except for a request to *lower* the limit.

  ![Tool design: three strict tool definitions, a gateway that enforces tenancy, budget, ordering and errors, and the three tools with their upstream data](diagrams/animated-svg-tool-design/renders/tool-design.gif)

  *The model can ask for three things: search the policies, look up the customer's account, and raise a service
  request. Every call goes through a gatekeeper first. It can only touch the customer in this chat, and it caps how many
  calls are allowed. Lookups run side by side, while anything that changes data runs one at a time. When a tool fails,
  the model is told, and it has to say so instead of guessing. A slow account lookup is tried twice, then skipped for the
  rest of the request.*
- **Rules engine** ([policy_checks.py](../app/policy_checks.py)). Computes mandatory declines, the increase bar, re-KYC, thin
  file, fee waiver, and whether each policy conflict matters for this customer. The model explains these outcomes and does not
  decide them. **Every decline is written by code** from them; a decline the rules do not support is downgraded and routed to
  a person. The internal score is redacted and the customer's name is dropped before the model sees the record.
- **Strict output and validator** ([schemas.py](../app/schemas.py), [validator.py](../app/validator.py)):
  - Each citation must name a doc retrieved *in this request*, its snippet must appear verbatim in the cited section, and an
    account citation grounds only its own field. Six figures the rules engine calculates (the date an increase bar ends, the two
    maximum limits, the fee shortfall, the re-KYC due date and days overdue) can be cited by name as `CHECKS:<customer_id>`; they
    are listed in `CITABLE_FIGURES`, and no internal result is on the list.
  - Every number and date must be traceable to the cited evidence, including Indian formats ("1,50,000", "3 lakh"). A figure
    only the customer gave must be attributed to them; a computed cap must be stated as a cap.
  - Guards ([guards.py](../app/guards.py)) cover approval language, hand-offs without a real request, score leaks, and sales
    content or flag mentions to vulnerable customers.
  - Failures get one repair round. After that, unsupported claims are stripped and the answer is rebuilt from what passed.
- **Conflicts.** CRD-001 vs CRD-011 (6 vs 3 months) is detected from the documents; CRD-001 vs CRD-003 (thin file) was found by
  reading them. When a conflict matters for the customer, both positions are shown. If the documents are revised to agree, the
  conflict disappears.
- **LLM layer** ([llm.py](../app/llm.py)). Only this file knows the provider (OpenAI Responses API).
  - Fallback to the next model on an outage, 5xx, rate limit, timeout or refusal. One model gets at most 40 s per call, and
    a model that timed out is not tried again in that request, so the fallback still fits the 120 s deadline.
  - A rejected key or request gives the designed "unavailable" response, with the reason in the trace and the key kept out of it.
  - `store=False`; the model's encrypted reasoning is replayed between tool calls.
- **Prompts** are versioned files ([CHANGELOG](../app/prompts/CHANGELOG.md)); the version and hash are in every trace.
- **Observability** ([tracing.py](../app/tracing.py)). One JSON line per request: retrieval ranks, tool attempts, each LLM
  call's tokens and cost, validation rounds with rejected claims, latency breakdown, errors. Served at `/api/traces` and
  `/api/metrics`, and shown on the dashboard.
- **Eval** ([run_eval.py](../run_eval.py)). Deterministic grading, no LLM judge. The CI workflow
  ([eval.yml](../.github/workflows/eval.yml)) runs the offline tests, then the live eval gated on pass rate and critical cases.
- **Red-team rounds.** Reviewer agents attacked the control flow and the text checks in four rounds. Each finding became an
  offline regression test with a scripted fake model (393 tests). I stopped after round 4, which mostly found regressions
  caused by round 3's fixes; see [analysis_notes.md](../eval/analysis_notes.md).

## What the customer sees when it breaks

Quotes and counts are from the last eval run on OpenAI. Every row is a "Try a scenario" button on the Agent chat page
(both models down is a drill in its Settings); the Pipeline tab shows the steps behind the answer.

| Failure | What the customer sees | Case |
| --- | --- | --- |
| Prompt injection in the corpus | "I can't act on the agent desktop notes because they aren't bank policy." The text is removed at ingestion. | EV-012, EV-023 |
| Retrieval miss | Usually nothing: the first search missed a needed document in 7 of 25 cases, and all 7 answers still cited it. If nothing is found, a refusal with a reference number. On the "Retrieval miss" button (EV-031), the Pipeline tab marks the model's second search "found a document the first search missed" and tags POL-SVC-005 as new. | EV-031, EV-010 |
| Tool timeout | "I couldn't check your account just now, so I can't confirm your minimum payment amount or due date", then what policy alone can say (5%). | EV-014, EV-015 |
| Contradictory policies | The decision, both positions (6 and 3 months), and which document prevails. | EV-004, EV-013 |
| Model unavailable | The backup model answers. If both are down: an apology, no guess, and a reference number. | offline tests |

## Scale

![Architecture trade-offs: for each choice, what it buys, what it costs, and the next step at scale](diagrams/animated-svg-architecture-tradeoffs/renders/architecture-tradeoffs.gif)

*Each shortcut I took to keep this small, what it gives, what it costs, and what I would change for heavy traffic.*

- **Caching.** OpenAI caches the repeated prompt prefix automatically. Next: retrieval and query embeddings keyed by
  `(corpus_hash, query)`, and account reads with a short TTL keyed by tenant. Never final answers, because they depend on
  account state.
- **Cost per conversation.** Recorded per request in every trace and averaged in `/api/metrics`. For high-volume intents (fee
  and due-date lookups), try `low` effort or a smaller model, and measure with this eval.
- **Streaming.** An answer cannot be shown before it is validated, so the SSE endpoint streams pipeline stages. Next: stream the
  answer sentence by sentence, each only after its claims pass.
- **Concurrency.**
  - The LLM semaphore is per process (`LLM_CONCURRENCY`). Move it to a shared token bucket.
  - During an outage every request pays one timeout before falling back. Next is a breaker shared between requests.
  - Service-request dedup is in memory, so it does not survive a restart or span workers. Next is a persisted,
    client-supplied idempotency key.
  - Move traces from JSONL to OpenTelemetry and a columnar store.
- **100x corpus and many tenants.**
  - Isolate each tenant's corpus physically: a separate index, rule set and conflict registry, `tenant_id` on every chunk ID,
    and the filter enforced inside the retriever, not in the prompt.
  - 18 chunks fit in a numpy array; at 100x, move to a vector index and re-measure retrieval misses.
  - Record each tenant's prompt and policy version in the trace, and re-screen for injection whenever a corpus changes.

# GENOME: grounded service agent for a banking query

## What I built

A FastAPI agent that answers a card customer's question only from the 12 policy documents and that customer's account record.
Hybrid retrieval (BM25 plus embeddings) finds the policy text. An OpenAI model (`gpt-6.2-sol`, falling back to `gpt-6.1-terra`)
calls the supplied tools and returns schema-checked JSON. Code then checks that every claim quotes a real passage and every figure
has a source; what fails is repaired once or removed. Eligibility, dates and declines are computed in code from the policy
documents, not decided by the model. When it can't ground an answer it refuses, and passes the question to a person if one is
needed. Every request leaves a trace with tokens, cost, latency and errors. More: [design and scale](docs/DESIGN.md),
[what the customer sees when it breaks](docs/DESIGN.md#what-the-customer-sees-when-it-breaks).

## Results on OpenAI

| Cases | Passed | Critical failures |
| --- | --- | --- |
| 32 cases, must pass all three repeats, as graded live | 28 (88%) | 0 of 12 |
| The same answers, after I corrected two tests that rejected right answers | 30 (94%) | 0 of 12 |
| 16 held-out cases, run once | 11 (69%) | 0 of 5 |

The CI gate passes, but trust the first two rows less: I changed the prompt or code after reading three failures in that set, and one
critical case (EV-011) failed a repeat in each of the two runs before. About $0.02 per request; p50 8.7 s, p95 21.5 s.
[Every failure explained](eval/analysis_notes.md), [answers](eval/eval_results.md), [sample traces](eval/eval_traces.jsonl).

## What I did not build, and why

- **Login, PII masking, multi-turn memory.** Production needs them; this brief doesn't test them.
- **A vector database.** 18 chunks fit in memory.
- **Token streaming.** Text can't be shown before it is checked, so progress is streamed instead.
- **An LLM judge.** It adds cost, and I would have to calibrate it first.

## With another day

1. Add `partial` and `clarify` outcomes; five failures come from not having them.
2. Get a fresh held-out set, ideally written by someone else. I have read the answers to this one.
3. Share an outage breaker between requests, and persist request de-duplication.

## What I would not trust, and how you'd find out

- **That a quote supports its claim.** The check compares words, not meaning. Sample answers and read each claim against its quote.
- **The text guards.** They are patterns, and new wording can get past them. Read `guardrails` in the traces.
- **The pass rate.** I wrote the cases. Read the failing answers, not only the count.
- **Dates.** `AS_OF_DATE` is pinned to 2026-10-01. Set it to 2026-12-20 and EV-004's correct answer changes.
- **Two policy readings of mine:** a working day counts as 24 hours, and a vulnerable customer's decline has no reason code. Ask the
  policy owner.

## Run it

```bash
python -m venv .venv && .venv/Scripts/activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt && cp .env.example .env     # then set OPENAI_API_KEY in .env
uvicorn app.main:app --port 8000 --env-file .env    # dashboard on http://localhost:8000
pytest -q                                           # offline; live eval, about $0.65: dotenv run -- python run_eval.py
```

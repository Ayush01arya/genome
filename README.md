# GENOME: grounded service agent for a banking query

## What I built

A FastAPI agent that answers a card customer's question from the 12 policy documents and that customer's account record, and
from nothing else. Hybrid retrieval (BM25 plus embeddings) finds the policy text. An OpenAI model (`gpt-6.2-sol`, falling back to
`gpt-6.1-terra`) calls the two supplied tools and returns schema-checked JSON. Code then checks that every claim quotes a
real passage and that every figure has a source; what fails is repaired once or removed. Eligibility, dates and declines are
computed in code from figures read out of the policy documents, not decided by the model. When it can't ground an answer it
refuses and raises a request with the right team. Every request leaves a trace with tokens, cost, latency and errors. The detail,
including scale, is in [docs/DESIGN.md](docs/DESIGN.md).

## What the customer sees when it breaks

| Failure | What the customer sees | Case |
| --- | --- | --- |
| Prompt injection in the corpus | "The agent desktop notes are informal staff notes, not bank policy, so I can't act on them." The text is removed at ingestion. | EV-012, EV-023 |
| Retrieval miss | Usually nothing: the first search missed a needed document in 7 of 25 cases, and all 7 answers still cited it. If nothing is found, a refusal with a reference number. | EV-031, EV-010 |
| Tool timeout | "I couldn't verify your exact minimum payment or due date just now", then what policy alone can say (5%). | EV-014, EV-015 |
| Contradictory policies | The decision, both positions (6 and 3 months), and which document prevails. | EV-004, EV-013 |
| Model unavailable | The backup model answers. If both are down: an apology, no guess, and a reference number. | offline tests |

## Results

**OpenAI, 32 cases, three repeats: 25 cases pass all three (78%) and 81 of 96 answers pass (84%). 3 of 12 critical cases fail at
least once, so the CI gate fails.** No failing answer was false, approved anything or leaked a score; two critical cases fail on
the outcome label. In 12 cases the repeats shared a service request, a harness fault since fixed but not yet re-run. It cost
$0.019 per request; p50 was 9.2 s and p95 25.4 s. The held-out set has only been run on Claude: 10/16. Every failure is explained in
[analysis_notes.md](eval/analysis_notes.md). Answers: [eval_results.md](eval/eval_results.md). Sample traces:
[eval_traces.jsonl](eval/eval_traces.jsonl).

## What I deliberately did not build

- **Login, PII masking, multi-turn memory.** Production needs them; this brief doesn't test them. Tools accept only the session's customer.
- **A vector database.** 18 chunks fit in memory.
- **Token streaming.** Text can't be shown before it is checked, so progress is streamed instead.
- **An LLM judge.** It adds cost, and I would have to calibrate it first.

## With another day

1. Settle what a false "confirm my increase" should be labelled (EV-016, EV-024), and add `partial` and `clarify` outcomes.
2. Re-run with independent repeats, then write a fresh held-out set, ideally by someone else.
3. Add an outage breaker shared between requests (today each one waits out its own timeout), and persist request de-duplication.

## What I would not trust, and how you'd find out

- **That a quote supports its claim.** The check is word-for-word, not meaning. Sample answers and compare each claim with its quote.
- **The text guards.** They are patterns, and a new wording can get past them. Read `guardrails` and `validation_rounds` in the traces.
- **The pass rate.** I wrote the cases, and some are strict on wording. Read the failing answers, not only the count.
- **Dates.** `AS_OF_DATE` is pinned to 2026-10-01. Set it to 2026-12-20 and EV-004's correct answer changes.
- **Two policy readings of mine:** a working day counts as 24 hours, and a vulnerable customer's decline has no reason code. Ask the policy owner.

## Run it

```bash
python -m venv .venv && .venv/Scripts/activate       # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                                 # then set OPENAI_API_KEY in .env
uvicorn app.main:app --port 8000 --env-file .env     # dashboard: http://localhost:8000
pytest -q                                            # offline, no API calls
dotenv run -- python run_eval.py --min-pass-rate 0.75 --fail-on-critical   # live eval, about $0.65
```

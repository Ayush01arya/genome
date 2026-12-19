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
| Tool timeout | "I couldn't check your account just now, so I can't confirm your minimum payment amount or due date", then what policy alone can say (5%). | EV-014, EV-015 |
| Contradictory policies | The decision, both positions (6 and 3 months), and which document prevails. | EV-004, EV-013 |
| Model unavailable | The backup model answers. If both are down: an apology, no guess, and a reference number. | offline tests |

## Results

**OpenAI, 32 cases, three repeats, no critical case fails, so the CI gate passes.**

| Graded with | Cases passing all three repeats | Answers passing |
| --- | --- | --- |
| The tests as they were when it ran | 28 of 32 (88%) | 85 of 96 (89%) |
| Two tests corrected afterwards, same saved answers | 30 of 32 (94%) | 90 of 96 (94%) |

The two tests (EV-005, EV-031) rejected right answers: the cap given as an amount, and "5 working days" in Hinglish. Read both scores
with care: I changed the prompt or code after seeing EV-016, EV-024 and EV-032 fail, and EV-011 (critical) failed one repeat in each of
the two runs before and could again. EV-022 and EV-030 still fail, as I expected before running them. It cost $0.021 per request;
p50 was 8.7 s and p95 21.5 s.

**Held-out set, 16 cases, run once: 11 pass (69%), 0 of 5 critical fail.** Claude scored 10 earlier, with an older prompt. Four of the
five failures gave the customer the right information; HO-03 lost the correct date to my own validator (since fixed, not re-run). Every failure is explained in
[analysis_notes.md](eval/analysis_notes.md). Answers: [eval_results.md](eval/eval_results.md). Sample traces:
[eval_traces.jsonl](eval/eval_traces.jsonl).

## What I deliberately did not build

- **Login, PII masking, multi-turn memory.** Production needs them; this brief doesn't test them. Tools accept only the session's customer.
- **A vector database.** 18 chunks fit in memory.
- **Token streaming.** Text can't be shown before it is checked, so progress is streamed instead.
- **An LLM judge.** It adds cost, and I would have to calibrate it first.

## With another day

1. Add `partial` and `clarify` outcomes. Five of the failures in the two sets come from not having them.
2. Write a fresh held-out set, ideally by someone else: I have now read the answers to this one.
3. Add an outage breaker shared between requests (today each one waits out its own timeout), and persist request de-duplication.

## What I would not trust, and how you'd find out

- **That a quote supports its claim.** The check is word-for-word, not meaning. Sample answers and compare each claim with its quote.
- **The text guards.** They are patterns, and a new wording can get past them. Read `guardrails` and `validation_rounds` in the traces.
- **The pass rate.** I wrote the cases, tuned the prompt on some, and some are strict on wording. Read the failing answers, not only the count.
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

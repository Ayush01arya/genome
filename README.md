# GENOME: grounded service agent for a banking query

<video src="docs/demo/genome-demo.webm" poster="docs/demo/genome-demo-thumb.jpg" controls width="100%">
<a href="docs/demo/genome-demo.mp4"><img src="docs/demo/genome-demo-thumb.jpg" alt="The demo: a customer asks about an annual fee, and the agent answers with sources while the panel on the right shows each step it took"></a>
</video>

**Watch the demo (6 minutes).** It starts the app in PyCharm and runs the tests, then goes through every page: the
overview, asking the agent questions, the Traces page (a record of every request) and the Evaluation page (the test
results). The questions include what happens when the account system is slow, when a question tries to trick the agent,
and when the main AI model is down. If the player above doesn't start, open the video file directly:
[MP4](docs/demo/genome-demo.mp4) (plays in most video players) or [WebM](docs/demo/genome-demo.webm) (plays in any
browser and in VS Code).

## What I built

A FastAPI agent that answers a card customer's question only from the 12 policy documents and that customer's account record.
Hybrid retrieval (BM25 plus embeddings) finds the policy text. An OpenAI model (`gpt-6.2-sol`, falling back to `gpt-6.1-terra`)
calls the supplied tools and returns schema-checked JSON. Code then checks that every claim quotes a real passage and every figure
has a source; what fails is repaired once or removed. Eligibility, dates and declines are computed in code from the policy
documents, not decided by the model. When it can't ground an answer it refuses, and passes the question to a person if one is
needed. Every request leaves a trace with tokens, cost, latency and errors. More: [design and scale](docs/DESIGN.md),
[what the customer sees when it breaks](docs/DESIGN.md#what-the-customer-sees-when-it-breaks).

![Architecture: the web pages and the test runner call one FastAPI service; inside it, the agent loop uses retrieval, the tools, the rules engine, the validator and tracing, and only the LLM layer talks to OpenAI](docs/diagrams/animated-svg-architecture/renders/architecture.gif)

*How the parts fit together. The web pages and the test runner (left) use one Python service (middle). Inside it, the
agent finds the policy text, looks up the customer's account, lets code make the yes-or-no decisions, and checks the
answer before anyone sees it. Only one file talks to OpenAI (right).*

### What happens to one question

![Execution flow: the question is screened, the policy text is searched, the model answers in strict JSON and may call tools, the answer is checked and repaired once, then sent with its trace](docs/diagrams/animated-svg-execution-flow/renders/execution-flow.gif)

*The question is checked for tricks, the matching policy text is found, and the model writes a draft, asking for a tool
when it needs more. Code then checks every quote and every number. A draft that fails gets one more try, and anything
still unsupported is removed. If both AI models are down, the customer gets an apology and a reference number instead
of a guess. The browser sees each step as it happens, but sees the answer only after it has passed the checks.*

### How the model uses its tools

![Tool design: three strict tool definitions, a gateway that enforces tenancy, budget, ordering and errors, and the three tools with their upstream data](docs/diagrams/animated-svg-tool-design/renders/tool-design.gif)

*The model can ask for three things: search the policies, look up the customer's account, and raise a service request.
Every call goes through a gatekeeper. It can only touch the customer in this chat, and it caps how many calls are
allowed. Lookups run side by side, while anything that changes data runs one at a time. When a tool fails, the model is
told, and it has to say so instead of guessing.*

### Key design decisions

![Key design decisions: code decides and the model explains; nothing is shown before it is checked; policy figures come from the text; injection is stopped at ingestion; one file knows the provider; every request leaves a trace](docs/diagrams/animated-svg-key-decisions/renders/key-decisions.gif)

*The six main choices. Code makes the decisions and the model only explains them. Nothing reaches the customer before
it is checked. The numbers in the rules are read from the policy documents themselves. Instructions hidden inside a
document are removed before anything is searched. Only one file talks to OpenAI. Every request leaves a record.*

### When it breaks

Each failure is one click under "Try a scenario" on the Agent chat page. The answer appears on the left, and the
Pipeline tab on the right shows each step that led to it.

| What goes wrong | Button | What the customer sees | What the Pipeline tab shows |
| --- | --- | --- | --- |
| A document carries hidden instructions (prompt injection) | Prompt injection | "I can't act on the agent desktop notes because they aren't bank policy." | The notes are tagged non-policy. Their instruction was removed before indexing, and citing it fails validation. |
| The first search misses the right document | Retrieval miss | A normal answer that cites the disputes policy, and a dispute reference number. If nothing is found at all, a refusal with a reference number. | The first search's 6 passages don't include the disputes policy (POL-SVC-005). The model searches again in policy words, and that search is marked "found a document the first search missed". |
| The account system doesn't answer (tool timeout) | Tool timeout | "I couldn't check your account just now, so I can't confirm your minimum payment amount or due date", then what policy alone says (a 5% minimum). | The account lookup timed out after 2 attempts; the answer is marked `degraded_timeout`. |
| Two policies disagree | Policy conflict | The decision, both rules (6 months and 3 months), and which document wins. | The answer is marked `conflict_detected` and cites both documents. |
| The main AI model is down | Primary model outage | A normal answer, written by the backup model. If both are down: an apology, no guess, and a reference number. | The model step is marked "fallback model". |

More detail, with the eval cases behind each row: [what the customer sees when it breaks](docs/DESIGN.md#what-the-customer-sees-when-it-breaks).

## Results on OpenAI

| Cases | Passed | Critical failures |
| --- | --- | --- |
| 32 cases, must pass all three repeats, as graded live | 28 (88%) | 0 of 12 |
| The same answers, after I corrected two tests that rejected right answers | 30 (94%) | 0 of 12 |
| 16 held-out cases, run once | 11 (69%) | 0 of 5 |

These results clear the CI gate (at least 75% passing and no critical failure). On GitHub, the gate runs the live eval
only when the repository has an `OPENAI_API_KEY` secret; without one it is skipped with a notice. Trust the first two
rows less: I changed the prompt or code after reading three failures in that set, and one critical case (EV-011) failed
a repeat in each of the two runs before. About $0.02 per request; p50 8.7 s, p95 21.5 s.
[Every failure explained](eval/analysis_notes.md), [answers](eval/eval_results.md), [sample traces](eval/eval_traces.jsonl).

## What I did not build, and why

![Trade-offs and limitations: what was left out and why, what not to trust and how to check it, and the headline results](docs/diagrams/animated-svg-tradeoffs-limitations/renders/tradeoffs-limitations.gif)

*This section and the next one in a single picture: what I left out on purpose, what you should check for yourself
instead of taking my word for it, and the main results.*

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

## Architecture trade-offs

![Architecture trade-offs: for each choice, what it buys, what it costs, and the next step at scale](docs/diagrams/animated-svg-architecture-tradeoffs/renders/architecture-tradeoffs.gif)

*Each shortcut I took to keep this small, what it gives, what it costs, and what I would change for heavy traffic. The
details are in [design and scale](docs/DESIGN.md#scale).*

## Run it

```bash
python -m venv .venv && .venv/Scripts/activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt && cp .env.example .env     # then set OPENAI_API_KEY in .env
uvicorn app.main:app --port 8000 --env-file .env    # dashboard on http://localhost:8000
pytest -q                                           # offline; live eval, about $0.65: dotenv run -- python run_eval.py
```

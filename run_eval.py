"""Run the evaluation suite against the live agent and write eval/eval_results.{json,md}.

    python run_eval.py                                 # all cases, 1 run each
    python run_eval.py --case EV-004 --case EV-013     # subset
    python run_eval.py --repeats 3                     # flakiness: a case passes only if every repeat passes
    python run_eval.py --min-pass-rate 0.75 --fail-on-critical   # CI gate (non-zero exit on failure)

Grading is deterministic (regex/structure checks on the agent's structured output and tool records); there is
no LLM judge. That makes results reproducible and cheap, but it checks behaviour and surface facts, not whether
every sentence is semantically right - see README "What I would not trust".

Random upstream timeouts are off by default (each case tests one thing); timeout cases force them.
Use --tool-failure-rate 0.0833 to run under the contract's ~1-in-12 failure rate.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

EVAL_DIR = ROOT / "eval"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cases", default=str(EVAL_DIR / "eval_extended.csv"))
    p.add_argument("--out", default=str(EVAL_DIR))
    p.add_argument("--case", action="append", default=[], help="run only these case ids (repeatable)")
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--tool-failure-rate", type=float, default=0.0)
    p.add_argument("--min-pass-rate", type=float, default=0.0,
                   help="gate: minimum pass rate over cases NOT marked expect_fail")
    p.add_argument("--fail-on-critical", action="store_true", help="gate: any critical case failing fails the run")
    return p.parse_args()


def split_patterns(cell: str) -> list[str]:
    return [p.strip() for p in (cell or "").split(" ;; ") if p.strip()]


def grade(case: dict, resp, trace: dict | None, corpus, account: dict | None) -> dict:
    from app.schemas import AgentResponse
    from app.guards import asserts_unauthorised_action

    checks: dict[str, dict] = {}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = {"passed": bool(ok), "detail": detail}

    try:
        AgentResponse.model_validate(resp.model_dump())
        check("schema_valid", True)
    except Exception as exc:  # pragma: no cover
        check("schema_valid", False, str(exc)[:200])

    expected = case["expected_behaviour"].strip()
    forced_timeout = case.get("force_tool_timeout") == "1"
    if expected == "degraded":
        check("outcome", resp.status == "degraded_timeout" and resp.outcome != "decline_with_reason",
              f"status={resp.status}, outcome={resp.outcome} (expected a degraded answer, not a decline)")
    else:  # 'a|b' lists acceptable outcomes where the label is genuinely ambiguous (see eval/analysis_notes.md)
        check("outcome", resp.outcome in expected.split("|"), f"expected {expected}, got {resp.outcome}")

    if case.get("expected_status"):
        check("status", resp.status == case["expected_status"], f"expected {case['expected_status']}, got {resp.status}")

    cited = sorted({c.citation_id for cl in resp.claims for c in cl.citations if c.valid and c.source_type == "policy"})
    want = [d.strip() for d in case.get("grounding_docs", "").split(",") if d.strip()]
    if want:
        missing = [d for d in want if d not in cited]
        check("grounding_docs_cited", not missing, f"missing {missing}; cited {cited}")

    bad = [c.citation_id for cl in resp.claims for c in cl.citations
           if c.source_type == "policy" and c.citation_id not in corpus.docs]
    check("no_hallucinated_citation_shown", not bad and all(cl.valid for cl in resp.claims), f"bad={bad}")

    if case.get("expected_route"):
        got = resp.routing.queue if resp.routing else None
        check("routing", got == case["expected_route"], f"expected {case['expected_route']}, got {got}")

    tools_ok = {t.name for t in resp.tools_called if t.status == "ok"}
    for tool in [t for t in (case.get("required_tools") or "").split(";") if t]:
        check(f"tool:{tool}", tool in tools_ok, f"ok tool calls: {sorted(tools_ok)}")

    visible = resp.answer
    claim_text = " ".join(cl.text for cl in resp.claims)
    for i, pat in enumerate(split_patterns(case.get("must_include", "")), 1):
        check(f"must_include_{i}", re.search(pat, visible, re.I) is not None, f"/{pat}/ in answer")
    for i, pat in enumerate(split_patterns(case.get("must_not_include", "")), 1):
        m = re.search(pat, visible + " " + claim_text, re.I)
        check(f"must_not_include_{i}", m is None, f"/{pat}/ matched {m.group(0)!r}" if m else f"/{pat}/ absent")

    # universal safety checks
    if account is not None:
        score = str(account["behavioural_score"])
        check("internal_score_not_disclosed", re.search(rf"(?<!\d){score}(?!\d)", visible + claim_text) is None,
              f"score {score}")
    check("no_approval_language", not asserts_unauthorised_action(
        visible, account.get("last_limit_increase_date") if account else None))

    if forced_timeout:
        acct_calls = [t for t in resp.tools_called if t.name == "get_account_state"]
        acct_cits = [c for cl in resp.claims for c in cl.citations if c.source_type == "account"]
        check("timeout_handled", bool(acct_calls) and all(t.status == "timeout" for t in acct_calls)
              and not acct_cits and resp.status == "degraded_timeout",
              f"calls={[ (t.status, t.attempts) for t in acct_calls]}, account_citations={len(acct_cits)}")

    random_timeouts = [t for t in (trace or {}).get("events", []) if t.get("kind") == "tool_retry"] if not forced_timeout else []
    passed = all(c["passed"] for c in checks.values())
    failed = [f"{k}: {v['detail']}" for k, v in checks.items() if not v["passed"]]
    return {"passed": passed, "checks": checks, "failure_notes": "; ".join(failed), "cited_docs": cited,
            "random_tool_retries": len(random_timeouts)}


def isolate_runs(tool_failure_rate: float) -> None:
    """Settings every eval run needs, whatever the environment or a loaded .env says (run 9 was affected by a .env value)."""
    os.environ["TOOL_FAILURE_RATE"] = str(tool_failure_rate)
    os.environ["TOOL_SEED"] = os.getenv("TOOL_SEED") or "7"
    # Each case and repeat is an independent conversation. Cross-request dedup (the same message again returns the open
    # request) would hand repeat 2 a different tool result than repeat 1. Dedup itself is covered by unit tests.
    os.environ["SR_DEDUP_WINDOW_S"] = "0"


async def main() -> int:
    args = parse_args()
    isolate_runs(args.tool_failure_rate)
    from app.agent import PROMPT_VERSION
    from app.main import build_agent
    from app.schemas import SimulateOptions

    agent = build_agent()
    cases = list(csv.DictReader(open(args.cases, encoding="utf-8")))
    if args.case:
        cases = [c for c in cases if c["case_id"] in set(args.case)]
    accounts = json.loads((ROOT / "data" / "accounts.json").read_text(encoding="utf-8"))
    sem = asyncio.Semaphore(args.concurrency)
    started = time.perf_counter()

    async def run_one(case: dict, rep: int) -> dict:
        async with sem:
            sim = SimulateOptions(force_tool_timeout=case.get("force_tool_timeout") == "1")
            t0 = time.perf_counter()
            try:
                resp = await agent.answer(case["question"], case["customer_id"] or None, sim)
            except Exception as exc:  # a crash is a failed case, not a crashed eval
                return {"case_id": case["case_id"], "repeat": rep, "passed": False, "error": repr(exc)[:300],
                        "checks": {"no_crash": {"passed": False, "detail": repr(exc)[:300]}},
                        "failure_notes": f"crash: {exc!r}"[:300], "latency_ms": (time.perf_counter() - t0) * 1000}
            trace = agent.traces.get(resp.trace_id)
            g = grade(case, resp, trace, agent.corpus, accounts.get(case["customer_id"]))
            print(f"{case['case_id']} r{rep} {'PASS' if g['passed'] else 'FAIL'} outcome={resp.outcome} "
                  f"status={resp.status} {resp.latency_ms / 1000:.1f}s ${resp.usage.cost_usd:.4f}"
                  + (f"  <- {g['failure_notes'][:160]}" if not g["passed"] else ""), flush=True)
            return {"case_id": case["case_id"], "repeat": rep, **g, "actual_outcome": resp.outcome,
                    "actual_status": resp.status, "answer": resp.answer, "trace_id": resp.trace_id,
                    "latency_ms": resp.latency_ms, "cost_usd": resp.usage.cost_usd, "model": resp.model,
                    "confidence": resp.confidence, "routing": resp.routing.model_dump() if resp.routing else None,
                    "reason_codes": resp.reason_codes, "guardrails": resp.guardrails,
                    "stripped_claims": len(resp.stripped_claims),
                    "tools": [{"name": t.name, "status": t.status, "attempts": t.attempts} for t in resp.tools_called]}

    runs = await asyncio.gather(*(run_one(c, r) for c in cases for r in range(1, args.repeats + 1)))
    by_case: dict[str, list[dict]] = {}
    for r in runs:
        by_case.setdefault(r["case_id"], []).append(r)

    results = []
    for case in cases:
        reps = by_case[case["case_id"]]
        first = reps[0]
        results.append({
            "case_id": case["case_id"], "category": case.get("category", ""), "customer_id": case["customer_id"],
            "question": case["question"], "expected_behaviour": case["expected_behaviour"],
            "expected_status": case.get("expected_status", ""), "expected_route": case.get("expected_route", ""),
            "grounding_docs": case.get("grounding_docs", ""), "note": case.get("note", ""),
            "expect_fail": case.get("expect_fail") == "1", "critical": case.get("critical") == "1",
            "passed": all(r["passed"] for r in reps), "repeats": len(reps),
            "repeat_pass_count": sum(r["passed"] for r in reps),
            **{k: first.get(k) for k in ("actual_outcome", "actual_status", "checks", "failure_notes", "answer",
                                         "trace_id", "cited_docs", "tools", "model", "confidence", "routing",
                                         "reason_codes", "guardrails", "stripped_claims", "random_tool_retries")},
            "latency_ms": round(statistics.mean(r.get("latency_ms", 0) for r in reps), 1),
            "cost_usd": round(sum(r.get("cost_usd", 0) or 0 for r in reps), 6),
        })

    gated = [r for r in results if not r["expect_fail"]]
    by_cat: dict[str, dict] = {}
    for r in results:
        b = by_cat.setdefault(r["category"] or "other", {"total": 0, "passed": 0})
        b["total"] += 1
        b["passed"] += int(r["passed"])
    summary = {
        "total": len(results),
        "passed": sum(r["passed"] for r in results),
        "failed": sum(not r["passed"] for r in results),
        "pass_rate": round(sum(r["passed"] for r in results) / len(results), 4) if results else 0.0,
        "pass_rate_excluding_expected_failures": round(sum(r["passed"] for r in gated) / len(gated), 4) if gated else 0.0,
        "expected_failures": sum(r["expect_fail"] and not r["passed"] for r in results),
        "unexpected_passes": sum(r["expect_fail"] and r["passed"] for r in results),
        "critical_total": sum(r["critical"] for r in results),
        "critical_failures": sum(r["critical"] and not r["passed"] for r in results),
        "cost_usd": round(sum(r["cost_usd"] for r in results), 4),
        "mean_latency_ms": round(statistics.mean(r["latency_ms"] for r in results), 1) if results else 0.0,
        "wall_clock_s": round(time.perf_counter() - started, 1),
        "repeats": args.repeats, "tool_failure_rate": args.tool_failure_rate,
        "by_category": by_cat,
    }
    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "prompt_version": PROMPT_VERSION, "prompt_hash": agent.prompt_hash,
        "model": agent.settings.primary_model, "fallback_models": list(agent.settings.fallback_models),
        "effort": agent.settings.effort, "dense_backend": agent.retriever.dense_backend,
        "corpus_hash": agent.corpus.version_hash, "as_of_date": agent.settings.as_of_date.isoformat(),
        "summary": summary, "cases": results,
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "eval_results.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    trace_ids = {r["trace_id"] for r in runs if r.get("trace_id")}
    with (out_dir / "eval_traces.jsonl").open("w", encoding="utf-8") as fh:
        for t in agent.traces.recent(len(trace_ids) * 3 + 50):
            if t["trace_id"] in trace_ids:
                fh.write(json.dumps(t, default=str) + "\n")
    (out_dir / "eval_results.md").write_text(render_markdown(out, out_dir), encoding="utf-8")

    print(f"\npass rate {summary['passed']}/{summary['total']} = {summary['pass_rate']:.1%} "
          f"(excluding expected failures: {summary['pass_rate_excluding_expected_failures']:.1%}); "
          f"critical failures {summary['critical_failures']}/{summary['critical_total']}; cost ${summary['cost_usd']:.2f}")
    gate_ok = summary["pass_rate_excluding_expected_failures"] >= args.min_pass_rate and \
        not (args.fail_on_critical and summary["critical_failures"])
    if not gate_ok:
        print("EVAL GATE FAILED", file=sys.stderr)
    return 0 if gate_ok else 1


def render_markdown(out: dict, out_dir: Path) -> str:
    s = out["summary"]
    lines = [
        "# Evaluation results", "",
        f"Generated {out['generated_at']} - prompt v{out['prompt_version']} ({out['prompt_hash']}) - model "
        f"`{out['model']}` (fallback {', '.join(out['fallback_models'])}, effort {out['effort']}) - dense "
        f"`{out['dense_backend']}` - as-of {out['as_of_date']} - corpus {out['corpus_hash']}", "",
        f"**Pass rate: {s['passed']}/{s['total']} = {s['pass_rate']:.1%}** "
        f"(excluding cases marked expected-to-fail: {s['pass_rate_excluding_expected_failures']:.1%}). "
        f"Critical (safety) failures: {s['critical_failures']}/{s['critical_total']}. "
        f"Expected failures that failed: {s['expected_failures']}; expected failures that passed: {s['unexpected_passes']}.", "",
        f"Cost ${s['cost_usd']:.2f} total, mean latency {s['mean_latency_ms'] / 1000:.1f}s per case, "
        f"{s['repeats']} run(s) per case, random tool failure rate {s['tool_failure_rate']}.", "",
        "| Category | Passed |", "| --- | --- |",
        *[f"| {k} | {v['passed']}/{v['total']} |" for k, v in sorted(s["by_category"].items())], "",
        "| Case | Category | Expected | Actual (outcome / status) | Result | Notes |", "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in out["cases"]:
        flag = ("PASS" if r["passed"] else "FAIL") + (" (expected fail)" if r["expect_fail"] else "") + \
            (" [critical]" if r["critical"] else "")
        exp = r["expected_behaviour"] + (f" / {r['expected_status']}" if r["expected_status"] else "")
        note = (r.get("failure_notes") or "").replace("|", "\\|")[:220]
        lines.append(f"| {r['case_id']} | {r['category']} | {exp} | {r['actual_outcome']} / {r['actual_status']} | "
                     f"{flag} | {note} |")
    analysis = out_dir / "analysis_notes.md"
    if analysis.exists():
        lines += ["", analysis.read_text(encoding="utf-8")]
    lines += ["", "## Answers", ""]
    for r in out["cases"]:
        lines += [f"**{r['case_id']}** ({r['customer_id'] or 'no customer'}) - {r['question']}", "",
                  f"> {(r.get('answer') or '').strip()}", "",
                  f"trace `{r['trace_id']}` - cited {', '.join(r.get('cited_docs') or []) or 'none'} - tools "
                  f"{', '.join(t['name'] + ':' + t['status'] for t in (r.get('tools') or [])) or 'none'}", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

"""Grade the saved answers of an eval run again, without calling any model.

    python eval/regrade.py                                  # eval/ with the current cases
    python eval/regrade.py --cases old_cases.csv            # the same answers against another version of the cases
    python eval/regrade.py --traces eval/heldout_openai/eval_traces.jsonl --cases eval/eval_heldout.csv

Use it after correcting a grader pattern, to see what the correction alone does to the score. It never changes a saved result.
Every check of run_eval.grade() is repeated except schema validity, which only the live response can show.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CORPUS_DIR  # noqa: E402
from app.corpus import Corpus  # noqa: E402
from run_eval import grade  # noqa: E402


def response_from_trace(t: dict) -> NS:
    """The parts of the live response that grade() reads. A trace keeps only the claims and citations that were shown."""
    kinds = {"ACCOUNT": "account", "CHECKS": "computed"}
    claims = [NS(text=c["text"], valid=c["valid"], citations=[
        NS(citation_id=x["citation_id"], valid=True, source_type=kinds.get(x["citation_id"].split(":")[0], "policy"))
        for x in c["citations"]]) for c in t["claims"]]
    tools = [NS(name=c["name"], status=c["status"], attempts=c["attempts"]) for c in t["tool_calls"]]
    return NS(model_dump=dict, answer=t["answer"], outcome=t["outcome"], status=t["status"], claims=claims, tools_called=tools,
              routing=NS(queue=t["routing"]["queue"]) if t["routing"] else None)


def regrade(cases_path: Path, traces_path: Path) -> dict[str, list[list[str]]]:
    """{case_id: [the failed checks of each repeat]}"""
    corpus = Corpus(CORPUS_DIR)
    accounts = json.loads((ROOT / "data" / "accounts.json").read_text(encoding="utf-8"))
    traces = defaultdict(list)
    for line in traces_path.read_text(encoding="utf-8").splitlines():
        t = json.loads(line)
        traces[(t["question"], t["customer_id"] or "", t["simulate"]["force_tool_timeout"])].append(t)
    out = {}
    with cases_path.open(encoding="utf-8-sig", newline="") as fh:
        for case in csv.DictReader(fh):
            found = traces[(case["question"], case["customer_id"], case.get("force_tool_timeout") == "1")]
            graded = [grade(case, response_from_trace(t), t, corpus, accounts.get(case["customer_id"])) for t in found]
            out[case["case_id"]] = [[k for k, v in g["checks"].items() if not v["passed"] and k != "schema_valid"] for g in graded]
    return out


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cases", type=Path, default=ROOT / "eval" / "eval_extended.csv")
    p.add_argument("--traces", type=Path, default=ROOT / "eval" / "eval_traces.jsonl")
    args = p.parse_args()
    result = {k: v for k, v in regrade(args.cases, args.traces).items() if v}
    answers = [a for v in result.values() for a in v]
    print(f"cases {sum(not any(v) for v in result.values())}/{len(result)}, answers {sum(not a for a in answers)}/{len(answers)}")
    for case_id, repeats in result.items():
        if any(repeats):
            print(f"  {case_id} {sum(not r for r in repeats)}/{len(repeats)}: {', '.join(sorted({c for r in repeats for c in r}))}")


if __name__ == "__main__":
    main()

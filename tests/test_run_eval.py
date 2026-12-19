"""The eval harness itself: a grader that crashes or cannot fail is worse than no eval."""
from __future__ import annotations

import csv
import re

import pytest

import run_eval
from conftest import ROOT, S, ask, cite, claim, llm_output

MARKUP_OUT = llm_output(answer="The foreign currency markup is 3.5%. [C1]", claims=[claim(
    "C1", "The foreign currency markup is 3.5%.", cite("POL-FEE-007", "Body", "Foreign currency markup | 3.5%"))])
CASE = {"case_id": "T-1", "customer_id": "CUST-2001", "question": "Markup in Singapore?", "expected_behaviour": "answer",
        "grounding_docs": "POL-FEE-007", "must_include": r"3\.5\s?%"}


def grade(agent, accounts_data, **changes):
    case = {**{k: "" for k in csv.DictReader((ROOT / "eval" / "eval_extended.csv").open(encoding="utf-8")).fieldnames},
            **CASE, **changes}
    resp = ask(agent, case["question"], case["customer_id"])
    return run_eval.grade(case, resp, agent.traces.get(resp.trace_id), agent.corpus, accounts_data.get(case["customer_id"]))


def test_repeats_are_independent_even_if_the_env_file_turns_dedup_on(make_agent, monkeypatch):
    for name, value in {"SR_DEDUP_WINDOW_S": "900", "TOOL_SEED": "", "TOOL_FAILURE_RATE": "0.0833"}.items():
        monkeypatch.setenv(name, value)
    run_eval.isolate_runs(0.0)
    raise_it = [S.tools(("raise_service_request", {"customer_id": "CUST-2002", "category": "DISPUTES", "summary": "dispute"})),
                S.final(llm_output(outcome="raise_request", answer="I've raised a dispute.", routing_queue="DISPUTES", claims=[claim(
                    "C1", "Disputes go to the disputes queue.", cite("POL-SVC-006", "Body", "Transaction dispute -> DISPUTES"))]))]
    agent = make_agent(raise_it * 2)
    assert agent.settings.tool_failure_rate == 0 and agent.settings.tool_seed == 7
    first, second = (ask(agent, "Not my purchase.", "CUST-2002").routing.request_id for _ in range(2))
    assert first != second


def test_a_correct_answer_passes(make_agent, accounts_data):
    result = grade(make_agent([S.final(MARKUP_OUT)]), accounts_data)
    assert result["passed"], result["failure_notes"]


@pytest.mark.parametrize("changes", [
    {"expected_behaviour": "refuse"}, {"grounding_docs": "POL-CRD-001"}, {"must_include": r"4\.5\s?%"},
    {"must_not_include": r"markup"}, {"expected_route": "DISPUTES"}, {"required_tools": "raise_service_request"},
    {"expected_status": "conflict_detected"},
], ids=lambda c: next(iter(c)))
def test_each_expectation_can_fail_a_case(make_agent, accounts_data, changes):
    assert not grade(make_agent([S.final(MARKUP_OUT)]), accounts_data, **changes)["passed"]


@pytest.mark.parametrize("case_id,text,ok", [
    # corrected after run 11: both patterns rejected right answers (eval/analysis_notes.md)
    ("EV-005", "capped at 1.25x your current limit", True), ("EV-005", "a limit of up to 150000.", True),
    ("EV-005", "up to \u20b91,50,000", True), ("EV-005", "up to 1.5 lakh", True),
    ("EV-005", "up to 2,40,000", False), ("EV-005", "up to 11,50,000", False), ("EV-005", "a small increase", False),
    ("EV-031", "within 5 working days", True), ("EV-031", "5 kaamkaji din ke andar", True), ("EV-031", "10 kaam ke din", True),
    ("EV-031", "2 kaamkaji din", False), ("EV-031", "15 working days", False), ("EV-031", "5 din", False),
])
def test_corrected_patterns_accept_right_answers_and_still_reject_wrong_ones(case_id, text, ok):
    with (ROOT / "eval" / "eval_extended.csv").open(encoding="utf-8", newline="") as fh:
        pattern, = run_eval.split_patterns(next(r for r in csv.DictReader(fh) if r["case_id"] == case_id)["must_include"])
    assert bool(re.search(pattern, text, re.I)) is ok

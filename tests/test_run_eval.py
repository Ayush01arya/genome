"""The eval harness itself: a grader that crashes or cannot fail is worse than no eval."""
from __future__ import annotations

import csv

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

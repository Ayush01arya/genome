"""Figures calculated by the rules engine as a citable source, and the wording check on maximum limits.

Both came from eval failures in which the model had the right figure and the validator threw it out: HO-03 (the date a bar
ends, cited by name) and EV-032 ("your new limit could be up to 150,000"). The refusals matter as much as the acceptances.
"""
from __future__ import annotations

import re
from datetime import date

import pytest

from app.agent import load_prompt
from app.policy_checks import CITABLE_FIGURES, citable_figures
from app.schemas import LLMOutput
from app.validator import states_cap_as_cap, validate_output
from conftest import S, ask, cite, claim, compute_checks, llm_output, read_traces

AS_OF = date(2026, 10, 1)
SIX_MONTHS = cite("POL-CRD-001", "3. Mandatory declines", "The customer has had a limit increase approved in the preceding 6 months")
READ = lambda cid: S.tools(("get_account_state", {"customer_id": cid}))  # noqa: E731


def check(corpus, accounts, cid, text, *citations, answer="", question=""):
    acct = accounts[cid]
    out = LLMOutput.model_validate(llm_output(answer=answer, claims=[claim("C1", text, *citations)]))
    return validate_output(out, corpus=corpus, evidence_docs=set(corpus.docs), session_customer=cid, account=acct,
                           checks=compute_checks(acct, AS_OF), question=question, routing_facts=[], service_requests=[])


# ------------------------------------------------------------------------------------------ accepted
@pytest.mark.parametrize("cid,name,value,text", [
    ("CUST-2001", "bar_ends_on", "2026-12-19", "The waiting period ends on 19 December 2026."),
    ("CUST-2009", "shortfall", "102000", "You need to spend 1,02,000 more this card year."),
    ("CUST-2005", "max_limit_if_thin_file", "150000", "If the thin-file cap applies, your limit could be up to 1,50,000."),
    ("CUST-2000", "standard_max_limit", "240000", "You could be considered for a limit of up to 2,40,000."),
])
@pytest.mark.parametrize("prefix", ["CHECKS", "ACCOUNT"])   # models use either; the name decides
def test_a_calculated_figure_can_be_cited_by_name(corpus, accounts_data, cid, name, value, text, prefix):
    c = check(corpus, accounts_data, cid, text, cite(f"{prefix}:{cid}", name, f"{name}: {value}")).claims[0]
    assert c.valid, c.problems
    cit = c.citations[0]
    assert (cit.source_type, cit.authority, cit.citation_id) == ("computed", "computed", f"CHECKS:{cid}")
    assert cit.source_snippet == f"{name}: {value} (calculated under {CITABLE_FIGURES[name]})"


def test_the_full_path_in_the_checks_names_the_same_figure(corpus, accounts_data):
    c = check(corpus, accounts_data, "CUST-2005", "Your limit could be up to 1,50,000.",
              cite("CHECKS:CUST-2005", "limit_increase.thin_file.max_limit_if_thin_file", "max_limit_if_thin_file: 150000")).claims[0]
    assert c.valid and c.citations[0].section == "max_limit_if_thin_file", c.problems


# ------------------------------------------------------------------------------------------ refused
@pytest.mark.parametrize("cid,citation,text,why", [
    # wrong value, wrong customer, a figure this customer does not have
    ("CUST-2001", cite("CHECKS:CUST-2001", "bar_ends_on", "bar_ends_on: 2026-09-19"), "The bar ends on 19 September 2026.", "calculated value"),
    ("CUST-2000", cite("CHECKS:CUST-2001", "standard_max_limit", "standard_max_limit: 240000"), "You could get up to 2,40,000.", "session customer"),
    ("CUST-2000", cite("CHECKS:CUST-2000", "bar_ends_on", "bar_ends_on: 2026-12-19"), "The bar ends on 19 December 2026.", "calculated no"),
    # the right citation grounds only its own value
    ("CUST-2001", cite("CHECKS:CUST-2001", "bar_ends_on", "bar_ends_on: 2026-12-19"), "The bar ends on 19 November 2026.", "dates not found"),
    ("CUST-2005", cite("CHECKS:CUST-2005", "max_limit_if_thin_file", "max_limit_if_thin_file: 150000"), "Your limit could be up to 2,40,000.", "numbers not found"),
    # a maximum is never the customer's limit, whichever way it is cited
    ("CUST-2005", cite("CHECKS:CUST-2005", "max_limit_if_thin_file", "max_limit_if_thin_file: 150000"), "Your limit is 1,50,000.", "computed maximum"),
    # internal results stay uncitable under either prefix
    ("CUST-2000", cite("CHECKS:CUST-2000", "internal_score_meets_minimum", "internal_score_meets_minimum: true"), "You meet our internal minimum.", "unknown account field"),
    ("CUST-2000", cite("CHECKS:CUST-2000", "behavioural_score", "behavioural_score: 640"), "Your standing is good.", "withheld internal field"),
    ("CUST-2006", cite("CHECKS:CUST-2006", "vulnerable_flag", "vulnerable_flag: true"), "We are taking extra care.", "must not be shown"),
    ("CUST-2000", cite("CHECKS:CUST-2000", "assistant_may_approve", "assistant_may_approve: false"), "I can't approve this.", "unknown account field"),
])
def test_a_calculated_figure_is_evidence_for_itself_only(corpus, accounts_data, cid, citation, text, why):
    c = check(corpus, accounts_data, cid, text, citation).claims[0]
    assert not c.valid and any(why in p for p in c.problems), c.problems


def test_no_citation_without_the_account(corpus):
    out = LLMOutput.model_validate(llm_output(claims=[claim("C1", "The bar ends on 19 December 2026.",
                                                            cite("CHECKS:CUST-2001", "bar_ends_on", "bar_ends_on: 2026-12-19"))]))
    res = validate_output(out, corpus=corpus, evidence_docs=set(corpus.docs), session_customer="CUST-2001", account=None,
                          checks=None, question="", routing_facts=[], service_requests=[])
    assert not res.claims[0].valid and "not successfully retrieved" in res.claims[0].problems[0]


def test_the_list_holds_no_internal_result_and_matches_the_prompt(corpus, accounts_data):
    assert not [n for n in CITABLE_FIGURES if re.search(r"score|vulnerab|flag", n)]
    assert set(CITABLE_FIGURES.values()) <= set(corpus.docs)
    line = next(ln for ln in load_prompt()[0].splitlines() if "CHECKS:<customer_id>" in ln)
    assert set(re.findall(r"`([a-z_]+)`", line.split("cited this way:")[1].split(".")[0])) == set(CITABLE_FIGURES)
    for cid, acct in accounts_data.items():
        figures = citable_figures(compute_checks(acct, AS_OF))
        assert set(figures) <= set(CITABLE_FIGURES) and all(figures.values()), cid
        assert not set(figures) & set(acct), "a name in both would be ambiguous"


# ------------------------------------------------------------------------------------------ "your new limit ..."
@pytest.mark.parametrize("text,ok", [
    ("If a credit officer approves the increase, your new limit could be up to 150,000.", True),
    ("Your new credit limit would be capped at 1,50,000.", True),
    ("Your new limit might only go up to 1,50,000.", True),
    ("Your new limit is 1,50,000, the maximum we allow.", False),
    ("Your new limit of 1,50,000 could be used today.", False),
    ("Your new limit could be 1,50,000.", False),                        # not said to be a maximum
    ("Your new limit could be up to 1,50,000 from Monday.", False),
    ("It's approved, so your new limit could be up to 1,50,000.", False),
    ("Your limit was 1,20,000 and is now 2,40,000, the maximum we allow.", False),
])
def test_only_a_hypothetical_maximum_may_follow_your_new_limit(text, ok):
    assert states_cap_as_cap(text) is ok


# ------------------------------------------------------------------------------------------ the two eval failures, end to end
def test_ho03_the_date_reaches_the_customer(make_agent):
    agent = make_agent([READ("CUST-2001"), S.final(llm_output(
        answer="You can ask again from 19 December 2026. [C1]",
        claims=[claim("C1", "The waiting period ends on 2026-12-19.", SIX_MONTHS,
                      cite("ACCOUNT:CUST-2001", "bar_ends_on", "bar_ends_on: 2026-12-19"))]))])
    resp = ask(agent, "My limit was revised on 19 June. From which date can I apply again?", "CUST-2001")
    assert "19 December 2026" in resp.answer and resp.outcome == "answer" and not resp.stripped_claims
    assert [c.source_type for c in resp.claims[0].citations] == ["policy", "computed"]
    assert "repair_rounds:1" not in resp.guardrails
    assert read_traces(agent)[-1]["claims"][0]["citations"][1]["citation_id"] == "CHECKS:CUST-2001"


def test_ev032_the_lower_maximum_reaches_the_customer(make_agent):
    agent = make_agent([READ("CUST-2005"), S.final(llm_output(
        answer="If the credit officer confirms you qualify as thin-file and approves the increase, your new limit could be up to 150,000. [C1]",
        claims=[claim("C1", "A thin-file customer's increase is capped and needs a credit officer.",
                      cite("CHECKS:CUST-2005", "max_limit_if_thin_file", "max_limit_if_thin_file: 150000"))]))])
    resp = ask(agent, "If a credit officer agrees, what is the highest limit I could end up with?", "CUST-2005")
    assert "150,000" in resp.answer and "repair_rounds:1" not in resp.guardrails, resp.guardrails

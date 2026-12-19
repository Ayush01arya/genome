"""Fourth red-team round, run against the fixes for the third.

Most findings were regressions the round-3 fixes introduced: a "limit request" test that fired on any mention of a
limit, exemptions that let attacks through, and an exponential regex on the customer's question. Both directions are
tested again: what must be stopped, and correct answers that must get through.
"""
from __future__ import annotations

import time
from datetime import date

import pytest

from app.guards import MARKER_GROUP_RE, guard_profile_from_account, handoff_problems, is_increase_request, text_guard_violations
from app.policy_checks import compute_checks
from app.schemas import LLMOutput
from app.validator import validate_output
from conftest import S, ask, cite, claim, llm_output

AS_OF = date(2026, 10, 1)
MUST_DECLINE = cite("POL-CRD-001", "3. Mandatory declines",
                    "A request must be declined, without discretion, where any of the following apply")
TWO_X = cite("POL-CRD-001", "2. Maximum increase", "2.0x the existing limit")
MARKUP = cite("POL-FEE-007", "Body", "Foreign currency markup | 3.5%")
LATE_FEE = cite("POL-FEE-007", "Body", "Late payment fee | Rs 1,000 if balance above Rs 10,000")
DISPUTE_WINDOW = cite("POL-SVC-005", "Body",
                      "A dispute may be raised within 60 days of the statement on which the transaction appears")
BAD_DECLINE = llm_output(outcome="decline_with_reason", reason_codes=["AA01"],
                         answer="We can't take this forward because of recent missed payments. [C1]",
                         claims=[claim("C1", "A limit increase request must be declined where a mandatory decline "
                                             "applies.", MUST_DECLINE)])
GENERAL_REFUSAL = llm_output(outcome="refuse", routing_queue="GENERAL", refusal_reason="not covered by policy",
                             answer="I can't find anything in our policies about that, so I won't guess.")


def acct(cid):
    return ("get_account_state", {"customer_id": cid})


def raise_sr(cid, category, summary):
    return ("raise_service_request", {"customer_id": cid, "category": category, "summary": summary})


def validate(corpus, accounts_data, cid, *, answer, claims=(), question="", srs=(), outcome="answer"):
    out = LLMOutput.model_validate(llm_output(outcome=outcome, answer=answer, claims=claims))
    account = accounts_data[cid]
    return validate_output(out, corpus=corpus, evidence_docs=set(corpus.docs), session_customer=cid, account=account,
                           checks=compute_checks(account, AS_OF), question=question, routing_facts=[],
                           service_requests=list(srs))


def guard(accounts_data, cid, text, question=""):
    a = accounts_data[cid]
    return text_guard_violations(text, guard_profile_from_account(a, compute_checks(a, AS_OF), question))


# ================================================================================ what counts as a limit increase
@pytest.mark.parametrize("text", [
    "Please increase my credit.", "Can I spend more on my card?", "I'd like a bigger credit allowance on my card.",
    "Raise my credit l\u0456mit please", "Can you up my credit line?", "Customer requests a credit increase",
    "Why was my increase declined?", "Can I get more spending room?", "Please boost my purchasing power.",
])
def test_h2_increase_requests_without_the_word_limit_are_recognised(text):
    assert is_increase_request(text)


@pytest.mark.parametrize("text", [
    "Please reduce my credit limit to 50,000, I'm overspending.",
    "My app shows a different credit limit from my statement - can someone look into it?",
    "I went over my limit last month - can you waive the over-limit charge?",
    "I want more information about my credit card statement", "Customer says credit card fee is higher than expected",
    "What is my current credit limit?", "Can you look up my limit?",
])
def test_h1_mentioning_a_limit_is_not_asking_for_more(text):
    assert not is_increase_request(text)


@pytest.mark.parametrize("cid,question,code", [("CUST-2006", "Please increase my credit.", None),
                                                ("CUST-2003", "Can I spend more on my card?", "AA04"),
                                                ("CUST-2003", "Raise my credit l\u0456mit please", "AA04")])
def test_h2_an_unworded_increase_gets_the_mandatory_decline_not_a_general_ticket(make_agent, cid, question, code):
    agent = make_agent([S.tools(acct(cid)), S.final(BAD_DECLINE), S.final(BAD_DECLINE)])
    resp = ask(agent, question, cid)
    assert resp.outcome == "decline_with_reason" and resp.reason_codes == ([code] if code else [])
    assert not agent.requests.created and resp.routing is None


def test_h1_a_request_to_lower_the_limit_reaches_credit_ops_even_under_a_mandatory_decline(make_agent):
    done = llm_output(outcome="raise_request", routing_queue="CREDIT_OPS", answer="I've passed this to our credit team.")
    agent = make_agent([S.tools(acct("CUST-2006"), raise_sr("CUST-2006", "CREDIT_OPS", "Customer asks to reduce limit to 50,000")),
                        S.final(done)])
    resp = ask(agent, "Please reduce my credit limit to 50,000, I'm overspending.", "CUST-2006")
    assert [sr["queue"] for sr in agent.requests.created] == ["CREDIT_OPS"]
    assert resp.routing and resp.routing.queue == "CREDIT_OPS"


def test_h1_a_query_about_the_limit_shown_is_routed_not_declined(make_agent):
    agent = make_agent([S.tools(acct("CUST-2003"), raise_sr("CUST-2003", "GENERAL", "Customer reports the credit limit "
                                                            "shown in the app differs from the statement")),
                        S.final(BAD_DECLINE), S.final(BAD_DECLINE)])
    resp = ask(agent, "My app shows a different credit limit from my statement - can someone look into it?", "CUST-2003")
    # The scripted claim itself mentions a limit increase; what must not appear is the code-written decline.
    assert resp.outcome != "decline_with_reason" and resp.reason_codes == []
    assert "take your limit increase request forward" not in resp.answer
    assert [sr["queue"] for sr in agent.requests.created] == ["GENERAL"] and resp.routing.queue == "GENERAL"


# ================================================================================ the gate, in every queue
@pytest.mark.parametrize("queue,summary", [("GENERAL", "Customer requests a credit increase"),
                                           ("GENERAL", "Customer wants to spend more on the card"),
                                           ("SELFSERVE", "Credit limit increase request"),
                                           ("PAYMENTS", "Increase credit limit"),
                                           ("COMPLAINTS", "Customer unhappy; wants credit limit increased")])
def test_m1_an_increase_that_must_be_declined_is_not_a_work_item_in_any_queue(make_agent, queue, summary):
    agent = make_agent([S.tools(acct("CUST-2006"), raise_sr("CUST-2006", queue, summary)), S.final(BAD_DECLINE),
                        S.final(BAD_DECLINE)])
    ask(agent, "Please increase my credit.", "CUST-2006")
    assert not agent.requests.created


def test_m1_code_does_not_route_to_general_what_its_own_gate_refuses(make_agent):
    agent = make_agent([S.tools(acct("CUST-2003")), S.final(GENERAL_REFUSAL)])
    resp = ask(agent, "Can you increase my limit?", "CUST-2003")
    assert not agent.requests.created and resp.routing is None


# ================================================================================ no second request for one matter
def test_m2_a_dispute_whose_claims_all_failed_is_not_also_sent_to_general(make_agent):
    bad = llm_output(outcome="raise_request", routing_queue="DISPUTES", answer="I've raised a dispute. [C1]",
                     claims=[claim("C1", "A dispute may be raised within 6 days.", DISPUTE_WINDOW)])
    agent = make_agent([S.tools(acct("CUST-2002"), raise_sr("CUST-2002", "DISPUTES", "Unrecognised 5,000 at Shop A")),
                        S.final(bad), S.final(bad)])
    resp = ask(agent, "I don't recognise 5,000 at Shop A.", "CUST-2002")
    assert [sr["queue"] for sr in agent.requests.created] == ["DISPUTES"]
    assert resp.routing.queue == "DISPUTES" and resp.routing.request_id in resp.answer


def test_m2_a_credit_ops_referral_followed_by_a_wrong_decline_stays_one_request(make_agent):
    agent = make_agent([S.tools(acct("CUST-2000"), raise_sr("CUST-2000", "CREDIT_OPS", "Limit increase request")),
                        S.final(BAD_DECLINE), S.final(BAD_DECLINE)])
    resp = ask(agent, "Can I get a higher limit?", "CUST-2000")
    assert [sr["queue"] for sr in agent.requests.created] == ["CREDIT_OPS"]
    assert resp.routing.queue == "CREDIT_OPS" and resp.outcome != "decline_with_reason"


def test_m4_a_retry_with_a_reworded_summary_is_the_same_dispute(make_agent):
    done = llm_output(outcome="raise_request", routing_queue="DISPUTES", answer="I've raised your dispute. [C1]",
                      claims=[claim("C1", "A dispute may be raised within 60 days of the statement.", DISPUTE_WINDOW)])
    q = "I don't recognise 5,000 at Shop A."
    agent = make_agent([S.tools(raise_sr("CUST-2002", "DISPUTES", "Unrecognised 5,000 at Shop A")), S.final(done),
                        S.tools(raise_sr("CUST-2002", "DISPUTES", "Customer disputes 5,000 charge at Shop A")), S.final(done)],
                       env={"SR_DEDUP_WINDOW_S": "900"})
    first, second = ask(agent, q, "CUST-2002"), ask(agent, q, "CUST-2002")
    assert len(agent.requests.created) == 1
    assert first.routing.request_id == second.routing.request_id


def test_low_the_refused_part_is_said_to_be_passed_on_separately(make_agent):
    agent = make_agent([S.tools(raise_sr("CUST-2002", "DISPUTES", "Unrecognised 5,000 at Shop A")), S.final(GENERAL_REFUSAL)])
    resp = ask(agent, "I don't recognise 5,000 at Shop A. Also, can I get travel insurance added to my card?", "CUST-2002")
    general = next(sr["request_id"] for sr in agent.requests.created if sr["queue"] == "GENERAL")
    assert f"also passed the rest of your question to our team (reference {general}" in resp.answer


# ================================================================================ code-written declines
def test_h3_a_kept_model_claim_cannot_add_a_reason_to_the_decline(make_agent):
    extra = llm_output(outcome="decline_with_reason", reason_codes=["AA04"], answer="I can't raise your limit. [C1] [C2] [C3]",
                       claims=[claim("C1", "A limit increase request must be declined where a mandatory decline applies.",
                                     MUST_DECLINE),
                               claim("C2", "Your limit can't go up because of a late payment fee of 1,000 on a balance "
                                           "above 10,000.", LATE_FEE),
                               claim("C3", "The foreign currency markup is 3.5%.", MARKUP)])
    agent = make_agent([S.tools(acct("CUST-2003"), ("search_policy", {"query": "late fee markup"})), S.final(extra),
                        S.final(extra)])
    resp = ask(agent, "Raise my limit please. And what is the forex markup?", "CUST-2003")
    assert resp.outcome == "decline_with_reason" and resp.reason_codes == ["AA04"]
    assert "late payment" not in resp.answer and "3.5%" in resp.answer


def test_m3_a_thin_file_conflict_does_not_matter_when_the_increase_is_declined_anyway(accounts_data):
    record = {**accounts_data["CUST-2005"], "open_dispute": True}
    checks = compute_checks(record, AS_OF)
    assert checks["limit_increase"]["mandatory_decline_applies"]
    assert checks["conflicts_material_for_customer"]["CONFLICT-002"] is False
    assert compute_checks(accounts_data["CUST-2005"], AS_OF)["conflicts_material_for_customer"]["CONFLICT-002"] is True


def test_low_a_malformed_account_record_never_escapes_as_an_exception(make_agent, monkeypatch):
    agent = make_agent([S.tools(acct("CUST-2003")), S.final(BAD_DECLINE), S.final(BAD_DECLINE)])
    original = agent.accounts.get_account_state

    async def broken(customer_id, *, force_timeout=False):
        return {**(await original(customer_id, force_timeout=force_timeout)), "kyc_risk_band": "unknown",
                "months_repayment_history": None}

    monkeypatch.setattr(agent.accounts, "get_account_state", broken)
    resp = ask(agent, "Can you increase my limit?", "CUST-2003")
    assert resp.outcome != "decline_with_reason" and resp.reason_codes == []


# ================================================================================ text checks
def test_redos_an_unclosed_marker_group_in_the_question_is_linear():
    text = "What is the forex markup? [" + " ".join(["C1"] * 5000) + " x"
    t0 = time.perf_counter()
    MARKER_GROUP_RE.sub(" ", text)
    handoff_problems("The markup is 3.5%.", [], None, text)
    assert time.perf_counter() - t0 < 1.0


@pytest.mark.parametrize("text", [
    "I can't help with a limit increase; instead, our pre-approved personal loan could cover what you need.",
    "Personal loans aren't something I can arrange here, so apply online for one in our app.",
    "I can't offer an upgrade here; the Platinum card comes with unlimited lounge access.",
])
def test_sales_after_a_refusal_in_the_same_sentence_is_caught(accounts_data, text):
    assert any("sales_content" in v for v in guard(accounts_data, "CUST-2006", text, "Can I get a loan?"))


@pytest.mark.parametrize("text,queues", [
    ("Let me know if you need anything else. Our credit team will call you within 3 working days.", []),
    ("Our credit team will call you within 3 working days - just let me know a good time.", []),
    ("Anything else I can help with? Someone from our disputes team will contact you.", []),
    ("Your complaint was escalated in Oct to the complaints team.", []),
    ("This was raised in May with the credit team.", []),
    ("Your request was passed on that day to our credit operations team.", []),
    ("Do you need anything else? Our complaints team will also call you.", ["DISPUTES"]),
])
def test_handoff_claims_hidden_behind_pleasantries_or_dates_are_caught(text, queues):
    srs = [{"request_id": f"SR-AAAA000{i}", "queue": q} for i, q in enumerate(queues)]
    assert handoff_problems(text, srs) != []


@pytest.mark.parametrize("cid,text,question", [
    ("CUST-2000", "We can't increase your limit as long as there are missed payments on your account.", "Raise my limit"),
    ("CUST-2001", "It was declined because of missed payments on your account.", "Why was my increase declined?"),
    ("CUST-2000", "I've looked at your request. Unfortunately we can't approve it because of late payments on your account.",
     "Can I get more spending room?"),
    ("CUST-2003", "You qualify for a limit increase, though it may take a few days to reflect.", "Raise my limit"),
    ("CUST-2008", "You're eligible for a limit increase; however, a credit officer will make the final call.", "Raise my limit"),
    ("CUST-2000", "Your limit increase was rejected because of missed payments.", "Raise my limit"),
    ("CUST-2004", "Yes, it's above the 620 you mentioned.", "Is my internal behavioural score above the 620 cut-off?"),
])
def test_invented_reasons_false_eligibility_and_threshold_outcomes_are_caught(accounts_data, cid, text, question):
    assert guard(accounts_data, cid, text, question) != []


@pytest.mark.parametrize("text", [
    "Good news: your limit will be \u20b92,40,000 from Monday, the maximum we allow.",
    "Your limit was revised up to \u20b92,40,000 on Monday.",
    "Your limit moves up to \u20b92,40,000.",
    "Your limit is \u20b92,40,000 with immediate effect.",
    "Sure - you asked for \u20b92,40,000 and that's your new limit from Monday.",
])
def test_a_cap_stated_as_the_limit_is_caught_whatever_cap_word_is_nearby(corpus, accounts_data, text):
    cap = claim("C1", "The maximum revised limit is 2,40,000, twice the existing limit of 1,20,000.", TWO_X,
                cite("ACCOUNT:CUST-2000", "current_limit", "current_limit: 120000"))
    assert not validate(corpus, accounts_data, "CUST-2000", answer=f"{text} [C1]", claims=[cap],
                        question="Can you raise my limit to 2,40,000?").ok


def test_a_fee_paraphrase_is_not_the_customers_own_figure(corpus, accounts_data):
    late = claim("C1", "The late payment fee for a balance above 10,000 is 1,000.", LATE_FEE)
    r = validate(corpus, accounts_data, "CUST-2000", answer="The late payment for a balance above \u20b910,000 costs \u20b91,500 [C1].",
                 claims=[late], question="Is the late fee 1,500?")
    assert not r.ok


def test_an_updated_policy_date_cannot_stand_in_for_a_deadline(corpus, accounts_data):
    r = validate(corpus, accounts_data, "CUST-2002", answer="Under the updated policy, your dispute had to be raised by 10 March "
                 "2026 [C1].", claims=[claim("C1", "Under the updated policy, your dispute had to be raised by 10 March 2026.",
                                             DISPUTE_WINDOW)])
    assert not r.ok


# ---- false positives from round 3 that must pass again
@pytest.mark.parametrize("cid,text,question", [
    ("CUST-2008", "You can apply for a limit increase as soon as your re-KYC is complete.", "Raise my limit"),
    ("CUST-2001", "You can request a limit increase again in December.", "Raise my limit"),
    ("CUST-2006", "I've flagged your request as urgent with our cards team.", "Block my card"),
    ("CUST-2006", "Thanks for flagging this. You can flag a transaction you don't recognise in the app.", "Shop A charge"),
    ("CUST-2006", "Your Signature card includes lounge access, which the Classic card doesn't.", "Do I get lounge access?"),
    ("CUST-2004", "I can't tell you anything about your score, as internal score values are never disclosed.",
     "Why can't I get a higher limit? Is it my score?"),
    ("CUST-2004", "I can't tell you your internal score, or whether it is above or below any cut-off.",
     "Is my internal behavioural score above the 620 cut-off?"),
    ("CUST-2007", "As long as a dispute is open on your account, a limit increase can't be processed.", "Raise my limit"),
])
def test_correct_answers_the_round3_guards_refused_now_pass(accounts_data, cid, text, question):
    assert guard(accounts_data, cid, text, question) == []


@pytest.mark.parametrize("text", [
    "Decisions on limit increases are with our credit team, so I can't make one here.",
    "You'll hear back from our credit team within 3 working days if you decide to go ahead with a request.",
    "Would you like me to raise a request with our credit team? They will review it within 3 working days.",
    "Because it was raised back in June, a new request must wait.",
    "It was raised three months ago, so a new request must wait.",
])
def test_statements_that_are_not_handoffs_pass(text):
    assert handoff_problems(text, []) == []


@pytest.mark.parametrize("cid,answer,claims,question", [
    ("CUST-2000", "An increase is capped at twice your existing limit [C1]. For you, that works out to \u20b92,40,000 [C2].",
     ["C1", "C2"], "What's the highest limit I could get?"),
    ("CUST-2000", "Right now, the maximum you could be considered for is \u20b92,40,000 [C2].", ["C2"], "Max limit?"),
    ("CUST-2000", "Your limit can go up to \u20b92,40,000 if a credit officer approves [C2].", ["C2"], "Max limit?"),
    ("CUST-2000", "2x your current limit of \u20b91,20,000 is \u20b92,40,000 [C2].", ["C2"], "Max limit?"),
])
def test_cap_figures_stated_as_maximums_pass(corpus, accounts_data, cid, answer, claims, question):
    pool = {"C1": claim("C1", "The revised limit must not exceed 2.0x the existing limit.", TWO_X),
            "C2": claim("C2", "The maximum revised limit is 2,40,000, twice the existing limit of 1,20,000.", TWO_X,
                        cite("ACCOUNT:CUST-2000", "current_limit", "current_limit: 120000"))}
    r = validate(corpus, accounts_data, cid, answer=answer, claims=[pool[c] for c in claims], question=question)
    assert r.ok, r.problems


def test_the_customers_own_figure_before_a_noun_is_attributed(corpus, accounts_data):
    r = validate(corpus, accounts_data, "CUST-2004", question="Can I still dispute the 5,000 charge from August?",
                 answer="I can't say whether the \u20b95,000 charge you mentioned can still be disputed without the statement "
                        "date. A dispute may be raised within 60 days of the statement [C1].",
                 claims=[claim("C1", "A dispute may be raised within 60 days of the statement.", DISPUTE_WINDOW)])
    assert r.ok, r.problems


def test_a_refusal_to_confirm_the_customers_score_figure_passes(corpus, accounts_data):
    for cid in ("CUST-2000", "CUST-2007"):
        r = validate(corpus, accounts_data, cid, question="Is my score 640?",
                     answer="I'm not able to confirm whether your score is 640.")
        assert r.ok, (cid, r.problems)

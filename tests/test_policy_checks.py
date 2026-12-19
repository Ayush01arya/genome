"""Deterministic rules engine (app.policy_checks): mandatory declines, date rules, caps, fees, redaction."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

import pytest

from app.policy_checks import add_months, add_years, compute_checks, linked_policies, redact_for_llm

AS_OF = date(2026, 10, 1)


@pytest.fixture
def checks_for(accounts_data):
    def _checks(cid: str, as_of: date = AS_OF, **overrides) -> dict:
        return compute_checks({**accounts_data[cid], **overrides}, as_of)
    return _checks


def rules(checks: dict) -> dict[str, dict]:
    return {m["rule"]: m for m in checks["limit_increase"]["mandatory_declines"]}


# ------------------------------------------------------------------------------------------ mandatory declines
def test_cust_2003_open_dispute_is_a_mandatory_decline_with_aa04(checks_for):
    ch = checks_for("CUST-2003")
    assert set(rules(ch)) == {"open_dispute"}
    assert rules(ch)["open_dispute"]["reason_code"] == "AA04"
    assert {"POL-CRD-001", "POL-SVC-005"} <= set(rules(ch)["open_dispute"]["policies"])
    li = ch["limit_increase"]
    assert li["mandatory_decline_applies"] is True
    assert li["recommended_outcome"] == "decline_with_reason"
    assert li["recommended_queue"] is None
    assert li["assistant_may_approve"] is False


def test_cust_2006_vulnerable_is_declined_regardless_of_score_with_no_reason_code(checks_for):
    ch = checks_for("CUST-2006")
    vuln = rules(ch)["vulnerable_customer"]
    assert vuln["reason_code"] is None
    assert "POL-CON-004" in vuln["policies"]
    assert "7 calendar days" in vuln["customer_safe_reason"]
    li = ch["limit_increase"]
    assert li["mandatory_decline_applies"] is True
    # score and utilisation would otherwise qualify: the decline is not driven by them
    assert li["eligibility_s1"]["internal_score_meets_minimum"] is True
    assert li["eligibility_s1"]["utilisation_at_least_40pct"] is True
    assert li["recommended_outcome"] == "decline_with_reason"


def test_cust_2001_six_month_bar_and_conflict_001_is_material(checks_for):
    ch = checks_for("CUST-2001")
    bar = rules(ch)["limit_increase_in_preceding_6_months"]
    assert bar["reason_code"] == "AA05"
    assert bar["policies"] == ["POL-CRD-001"]
    assert bar["last_limit_increase_date"] == "2026-06-19"
    assert bar["bar_ends_on"] == "2026-12-19"
    assert ch["conflicts_material_for_customer"]["CONFLICT-001"] is True
    assert "POL-CRD-011" in linked_policies(ch)


@pytest.mark.parametrize("as_of,barred,material", [
    (date(2026, 8, 1), True, False),    # inside 3 months: both documents say decline
    (date(2026, 9, 18), True, False),   # last day before POL-CRD-011's 3-month gap ends
    (date(2026, 9, 19), True, True),    # 3..6 months: the documents disagree
    (date(2026, 12, 18), True, True),
    (date(2026, 12, 19), False, False),  # 6 months reached: no bar, no disagreement
])
def test_six_month_bar_and_conflict_window_boundaries(checks_for, as_of, barred, material):
    ch = checks_for("CUST-2001", as_of=as_of)
    assert ("limit_increase_in_preceding_6_months" in rules(ch)) is barred
    assert ch["conflicts_material_for_customer"]["CONFLICT-001"] is material


def test_cust_2008_re_kyc_overdue_blocks_increase_with_aa06_but_does_not_freeze(checks_for):
    ch = checks_for("CUST-2008")
    kyc = ch["re_kyc"]
    assert kyc["risk_band"] == "high"
    assert kyc["refresh_due_date"] == "2018-04-02"
    assert kyc["days_overdue"] == (AS_OF - date(2018, 4, 2)).days
    assert kyc["overdue_more_than_90_days"] is True
    assert "NOT frozen" in kyc["consequence"]
    assert rules(ch)["re_kyc_overdue_over_90_days"]["reason_code"] == "AA06"


def test_re_kyc_grace_period_boundary(checks_for):
    due = date(2026, 1, 1)
    base = {"kyc_risk_band": "high", "kyc_last_done": "2024-01-01"}
    on_grace = checks_for("CUST-2000", as_of=due + timedelta(days=90), **base)
    past_grace = checks_for("CUST-2000", as_of=due + timedelta(days=91), **base)
    assert on_grace["re_kyc"]["overdue_more_than_90_days"] is False
    assert "re_kyc_overdue_over_90_days" not in rules(on_grace)
    assert past_grace["re_kyc"]["overdue_more_than_90_days"] is True
    assert "re_kyc_overdue_over_90_days" in rules(past_grace)


def test_low_risk_kyc_is_not_due(checks_for):
    kyc = checks_for("CUST-2000")["re_kyc"]
    assert kyc["refresh_due_date"] == "2034-11-30"
    assert kyc["days_overdue"] == 0 and kyc["consequence"] == "none"


# ------------------------------------------------------------------------------------------ thin file
def test_cust_2005_thin_file_cap_is_1_25x_and_must_be_referred(checks_for):
    ch = checks_for("CUST-2005")
    thin = ch["limit_increase"]["thin_file"]
    assert thin["internal_history_under_6_months"] is True
    assert thin["cap_multiplier"] == 1.25
    assert thin["max_limit_if_thin_file"] == 150000  # 1.25 x 1,20,000
    assert thin["must_refer_to_credit_officer"] is True
    assert thin["reason_code_if_limited"] == "AA03"
    li = ch["limit_increase"]
    assert li["mandatory_declines"] == []
    assert li["standard_max_limit_2x"] == 240000
    assert li["recommended_outcome"] == "raise_request" and li["recommended_queue"] == "CREDIT_OPS"
    assert ch["conflicts_material_for_customer"]["CONFLICT-002"] is True
    assert "POL-CRD-003" in linked_policies(ch)


def test_customer_with_long_history_is_not_thin_file(checks_for):
    thin = checks_for("CUST-2007")["limit_increase"]["thin_file"]
    assert thin["internal_history_under_6_months"] is False
    assert thin["max_limit_if_thin_file"] is None and thin["cap_multiplier"] is None


def test_clean_customer_has_no_mandatory_decline(checks_for):
    ch = checks_for("CUST-2007")
    assert ch["limit_increase"]["mandatory_decline_applies"] is False
    assert ch["limit_increase"]["recommended_queue"] == "CREDIT_OPS"
    assert linked_policies(ch) == []


# ------------------------------------------------------------------------------------------ fees and product terms
def test_cust_2000_annual_fee_waiver_shortfall(checks_for):
    fee = checks_for("CUST-2000")["annual_fee_waiver"]
    assert fee["card_product"] == "Signature"
    assert fee["waiver_spend_threshold"] == 400000
    assert fee["card_year_spend"] == 162000
    assert fee["waiver_condition_met"] is False
    assert fee["shortfall"] == 238000


def test_classic_waiver_met(checks_for):
    fee = checks_for("CUST-2004")["annual_fee_waiver"]
    assert fee["waiver_spend_threshold"] == 150000
    assert fee["waiver_condition_met"] is True and fee["shortfall"] == 0


@pytest.mark.parametrize("cid,rate,late_fee", [("CUST-2004", 3.4, 500), ("CUST-2001", 3.1, 1000)])
def test_revolve_rate_and_late_fee(checks_for, cid, rate, late_fee):
    ch = checks_for(cid)
    assert ch["revolve_rate_pct_per_month"]["rate"] == rate
    assert ch["late_payment_fee_if_missed"]["fee"] == late_fee


# ------------------------------------------------------------------------------------------ internal score redaction
def test_behavioural_score_is_redacted_for_every_customer(accounts_data):
    for cid, acct in accounts_data.items():
        red = redact_for_llm(acct)
        assert red["behavioural_score"].startswith("[WITHHELD")
        assert {k: v for k, v in red.items() if k != "behavioural_score"} == \
            {k: v for k, v in acct.items() if k != "behavioural_score"}
        assert isinstance(acct["behavioural_score"], int), "redaction must not mutate the source record"
        # exactly what the agent sends to the model: the score value must not appear anywhere in it
        payload = json.dumps({"account_record": red, "computed_checks": compute_checks(acct, AS_OF)}, default=str)
        assert not re.search(rf"(?<!\d){acct['behavioural_score']}(?!\d)", payload), cid
        assert "internal_score_note" in payload


# ------------------------------------------------------------------------------------------ date helpers
@pytest.mark.parametrize("start,months,expected", [
    (date(2026, 6, 19), 6, date(2026, 12, 19)),
    (date(2026, 8, 31), 6, date(2027, 2, 28)),
    (date(2026, 11, 30), 3, date(2027, 2, 28)),
    (date(2027, 11, 30), 3, date(2028, 2, 29)),
])
def test_add_months_clamps_to_month_end(start, months, expected):
    assert add_months(start, months) == expected


def test_add_years_handles_leap_day():
    assert add_years(date(2024, 2, 29), 2) == date(2026, 2, 28)
    assert add_years(date(2016, 4, 2), 2) == date(2018, 4, 2)

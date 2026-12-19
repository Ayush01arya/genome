"""Deterministic policy checks ("rules engine") computed from the account record.

The LLM is good at explaining; it is not trusted with date arithmetic, threshold comparisons or mandatory
declines. Those are computed here, in code that can be unit-tested and read line by line, and handed to the
model as facts. Every check names the policy it implements so the model can cite it.

Internal score handling: the raw behavioural score never leaves this module. The model only sees whether the
internal threshold is met, and is told it must never be disclosed (POL-CRD-001 s.4, POL-GOV-009).
"""
from __future__ import annotations

from datetime import date

REDACTED_FIELDS = {"behavioural_score": "[WITHHELD: internal score - never disclosed (POL-CRD-001 s.4, POL-GOV-009)]"}
ANNUAL_FEE_WAIVER = {"Classic": 150000, "Signature": 400000}          # POL-FEE-007
REVOLVE_RATE_PCT = {"Classic": 3.4, "Signature": 3.1}                  # POL-PRD-010
RE_KYC_YEARS = {"high": 2, "medium": 8, "low": 10}                     # POL-KYC-008
RE_KYC_GRACE_DAYS = 90                                                 # POL-KYC-008
INCREASE_BAR_MONTHS = 6                                                # POL-CRD-001 s.3 (prevails)
INCREASE_BAR_MONTHS_CRD011 = 3                                         # POL-CRD-011 (conflicting)
THIN_FILE_MONTHS = 6                                                   # POL-CRD-003 s.5
THIN_FILE_CAP = 1.25                                                   # POL-CRD-003 s.5
STANDARD_CAP = 2.0                                                     # POL-CRD-001 s.2
MIN_UTILISATION = 0.40                                                 # POL-CRD-001 s.1
MIN_INTERNAL_SCORE = 620                                               # POL-CRD-001 s.1 (internal)


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError("unreachable")


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + years, day=28)


def redact_for_llm(record: dict) -> dict:
    return {k: (REDACTED_FIELDS[k] if k in REDACTED_FIELDS else v) for k, v in record.items()}


def compute_checks(acct: dict, as_of: date) -> dict:
    product = acct["card_product"]
    checks: dict = {"as_of_date": as_of.isoformat(), "customer_id": acct["customer_id"]}

    # --- fees (POL-FEE-007) ---
    threshold = ANNUAL_FEE_WAIVER.get(product)
    spend = acct["card_year_spend"]
    checks["annual_fee_waiver"] = {
        "policy": "POL-FEE-007", "card_product": product, "waiver_spend_threshold": threshold,
        "card_year_spend": spend, "waiver_condition_met": threshold is not None and spend >= threshold,
        "shortfall": max(0, threshold - spend) if threshold is not None else None,
    }
    bal = acct["statement_balance"]
    checks["late_payment_fee_if_missed"] = {"policy": "POL-FEE-007", "statement_balance": bal,
                                            "fee": 1000 if bal > 10000 else 500}
    checks["revolve_rate_pct_per_month"] = {"policy": "POL-PRD-010", "card_product": product,
                                             "rate": REVOLVE_RATE_PCT.get(product)}

    # --- re-KYC (POL-KYC-008) ---
    band = acct["kyc_risk_band"]
    kyc_done = date.fromisoformat(acct["kyc_last_done"])
    due = add_years(kyc_done, RE_KYC_YEARS[band])
    overdue_days = (as_of - due).days
    kyc_blocks = overdue_days > RE_KYC_GRACE_DAYS
    checks["re_kyc"] = {
        "policy": "POL-KYC-008", "risk_band": band, "kyc_last_done": acct["kyc_last_done"],
        "refresh_due_date": due.isoformat(), "days_overdue": max(0, overdue_days),
        "overdue_more_than_90_days": kyc_blocks,
        "consequence": ("Existing limit unaffected but may not be increased; outbound credit offers suppressed; "
                        "account is NOT frozen on this basis alone") if kyc_blocks else "none",
    }

    # --- limit increase (POL-CRD-001, POL-CON-004, POL-SVC-005, POL-KYC-008, POL-CRD-003, POL-GOV-009) ---
    mandatory: list[dict] = []
    if acct["vulnerable_flag"]:
        mandatory.append({"rule": "vulnerable_customer", "policies": ["POL-CON-004", "POL-CRD-001"],
                          "reason_code": None,
                          "customer_safe_reason": "No approved reason code fits. Do not mention the flag; say the "
                                                  "request cannot be taken forward and a plain-language reason "
                                                  "will follow within 7 calendar days (POL-CRD-001 s.4)."})
    if acct["open_dispute"]:
        mandatory.append({"rule": "open_dispute", "policies": ["POL-CRD-001", "POL-SVC-005"], "reason_code": "AA04"})
    last_inc = acct.get("last_limit_increase_date")
    conflict_001_material = False
    if last_inc:
        last = date.fromisoformat(last_inc)
        bar_end = add_months(last, INCREASE_BAR_MONTHS)
        crd011_end = add_months(last, INCREASE_BAR_MONTHS_CRD011)
        if as_of < bar_end:
            mandatory.append({"rule": "limit_increase_in_preceding_6_months", "policies": ["POL-CRD-001"],
                              "reason_code": "AA05", "last_limit_increase_date": last_inc,
                              "bar_ends_on": bar_end.isoformat()})
        # the two documents give different answers only inside the 3..6 month window
        conflict_001_material = crd011_end <= as_of < bar_end
    if kyc_blocks:
        mandatory.append({"rule": "re_kyc_overdue_over_90_days", "policies": ["POL-KYC-008"], "reason_code": "AA06"})

    history = acct["months_repayment_history"]
    thin = history < THIN_FILE_MONTHS
    current = acct["current_limit"]
    util = acct["avg_utilisation_3m"]
    score_ok = acct["behavioural_score"] >= MIN_INTERNAL_SCORE
    checks["limit_increase"] = {
        "mandatory_declines": mandatory,
        "mandatory_decline_applies": bool(mandatory),
        "thin_file": {
            "policy": "POL-CRD-003", "months_repayment_history": history, "internal_history_under_6_months": thin,
            "bureau_data_available": False,
            "note": ("Indicator only: thin-file also requires no bureau record or < 2 trade lines, and bureau data "
                     "is not available to this assistant.") if thin else None,
            "max_limit_if_thin_file": round(current * THIN_FILE_CAP) if thin else None,
            "cap_multiplier": THIN_FILE_CAP if thin else None,
            "must_refer_to_credit_officer": thin, "reason_code_if_limited": "AA03" if thin else None,
        },
        "eligibility_s1": {
            "policy": "POL-CRD-001",
            "utilisation_3m_avg": util, "utilisation_at_least_40pct": util >= MIN_UTILISATION,
            "internal_score_meets_minimum": score_ok,
            "internal_score_note": "INTERNAL - never disclose the score, the threshold outcome or the word 'score'",
            "card_open_6_statement_cycles_proxy": history >= 6,
            "no_30dpd_in_12_months": "unknown - payment history not available to this assistant",
        },
        "standard_max_limit_2x": round(current * STANDARD_CAP),
        "income_and_debt_burden": "unknown - income (POL-CRD-002) and debt-burden ratio (POL-CRD-001 s.3) "
                                  "cannot be assessed by this assistant",
        "assistant_may_approve": False,
        "recommended_outcome": "decline_with_reason" if mandatory else "raise_request",
        "recommended_queue": None if mandatory else "CREDIT_OPS",
    }
    checks["conflicts_material_for_customer"] = {
        "CONFLICT-001": conflict_001_material,
        # CRD-003 keeps a thin-file customer eligible; with a mandatory decline there is no eligibility to differ on
        "CONFLICT-002": thin and not mandatory,
    }
    return checks


def linked_policies(checks: dict) -> list[str]:
    """Policies whose rules fired for this customer: their text is attached to the evidence automatically."""
    docs: list[str] = []
    for md in checks["limit_increase"]["mandatory_declines"]:
        docs.extend(md["policies"])
    if checks["limit_increase"]["thin_file"]["internal_history_under_6_months"]:
        docs.append("POL-CRD-003")
    if checks["limit_increase"]["mandatory_declines"]:
        docs.append("POL-GOV-009")
    if checks["conflicts_material_for_customer"]["CONFLICT-001"]:
        docs.append("POL-CRD-011")
    return list(dict.fromkeys(docs))

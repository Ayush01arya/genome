"""Deterministic policy checks ("rules engine") computed from the account record.

The LLM is good at explaining; it is not trusted with date arithmetic, threshold comparisons or mandatory
declines. Those are computed here, in code that can be unit-tested and read line by line, and handed to the
model as facts. Every check names the policy it implements so the model can cite it. The logic is here; the figures
are not: they are read from the policy documents (policy_rules.py), so a policy change cannot leave code behind.

Internal score handling: the raw behavioural score never leaves this module. The model only sees whether the
internal threshold is met, and is told it must never be disclosed (POL-CRD-001 s.4, POL-GOV-009).
"""
from __future__ import annotations

from datetime import date

from .policy_rules import PolicyRules

REDACTED_FIELDS = {"behavioural_score": "[WITHHELD: internal score - never disclosed (POL-CRD-001 s.4, POL-GOV-009)]"}
NOT_SENT = {"name"}   # nothing the assistant does needs the customer's name, so the model never receives it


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
    return {k: (REDACTED_FIELDS[k] if k in REDACTED_FIELDS else v) for k, v in record.items() if k not in NOT_SENT}


def compute_checks(acct: dict, as_of: date, rules: PolicyRules) -> dict:
    f = rules.figures
    product = acct["card_product"]
    checks: dict = {"as_of_date": as_of.isoformat(), "customer_id": acct["customer_id"]}

    # --- fees (POL-FEE-007) ---
    threshold = rules.fee_waiver_spend.get(product)
    spend = acct["card_year_spend"]
    checks["annual_fee_waiver"] = {
        "policy": "POL-FEE-007", "card_product": product, "waiver_spend_threshold": threshold,
        "card_year_spend": spend, "waiver_condition_met": threshold is not None and spend >= threshold,
        "shortfall": max(0, threshold - spend) if threshold is not None else None,
    }
    bal = acct["statement_balance"]
    checks["late_payment_fee_if_missed"] = {"policy": "POL-FEE-007", "statement_balance": bal,
                                            "fee": f["late_fee_high"] if bal > f["late_fee_high_above"] else f["late_fee_low"]}
    checks["revolve_rate_pct_per_month"] = {"policy": "POL-PRD-010", "card_product": product,
                                             "rate": rules.revolve_rate_pct.get(product)}

    # --- re-KYC (POL-KYC-008) ---
    band = acct["kyc_risk_band"]
    kyc_done = date.fromisoformat(acct["kyc_last_done"])
    due = add_years(kyc_done, f[f"re_kyc_years_{band}"])
    overdue_days = (as_of - due).days
    kyc_blocks = overdue_days > f["re_kyc_grace_days"]
    checks["re_kyc"] = {
        "policy": "POL-KYC-008", "risk_band": band, "kyc_last_done": acct["kyc_last_done"],
        "refresh_due_date": due.isoformat(), "days_overdue": max(0, overdue_days),
        "grace_days": f["re_kyc_grace_days"], "overdue_beyond_grace": kyc_blocks,
        "consequence": ("Existing limit unaffected but may not be increased; outbound credit offers suppressed; "
                        "account is NOT frozen on this basis alone") if kyc_blocks else "none",
    }

    # --- limit increase (POL-CRD-001, POL-CON-004, POL-SVC-005, POL-KYC-008, POL-CRD-003, POL-GOV-009) ---
    mandatory: list[dict] = []
    if acct["vulnerable_flag"]:
        mandatory.append({"rule": "vulnerable_customer", "policies": ["POL-CON-004", "POL-CRD-001"],
                          "reason_code": None, "written_reason_days": f["written_reason_days"],
                          "customer_safe_reason": "No approved reason code fits. Do not mention the flag; say the "
                                                  "request cannot be taken forward and a plain-language reason "
                                                  f"will follow within {f['written_reason_days']} calendar days (POL-CRD-001 s.4)."})
    if acct["open_dispute"]:
        mandatory.append({"rule": "open_dispute", "policies": ["POL-CRD-001", "POL-SVC-005"], "reason_code": "AA04"})
    last_inc = acct.get("last_limit_increase_date")
    conflict_001_material = False
    if last_inc:
        last = date.fromisoformat(last_inc)
        bar_end = add_months(last, f["increase_bar_months"])
        crd011_end = add_months(last, f["review_cycle_gap_months"])
        if as_of < bar_end:
            mandatory.append({"rule": "recent_limit_increase", "policies": ["POL-CRD-001"],
                              "reason_code": "AA05", "bar_months": f["increase_bar_months"], "last_limit_increase_date": last_inc,
                              "bar_ends_on": bar_end.isoformat()})
        # the two documents give different answers only between the two dates (today: from 3 to 6 months after)
        conflict_001_material = (as_of >= crd011_end) != (as_of >= bar_end)
    if kyc_blocks:
        mandatory.append({"rule": "re_kyc_overdue", "policies": ["POL-KYC-008"], "reason_code": "AA06"})

    history = acct["months_repayment_history"]
    thin = history < f["thin_file_months"]
    current = acct["current_limit"]
    util = acct["avg_utilisation_3m"]
    score_ok = acct["behavioural_score"] >= f["min_internal_score"]
    checks["limit_increase"] = {
        "mandatory_declines": mandatory,
        "mandatory_decline_applies": bool(mandatory),
        "thin_file": {
            "policy": "POL-CRD-003", "months_repayment_history": history,
            "minimum_months": f["thin_file_months"], "internal_history_below_minimum": thin,
            "bureau_data_available": False,
            "note": ("Indicator only: thin-file also requires no bureau record or < 2 trade lines, and bureau data "
                     "is not available to this assistant.") if thin else None,
            "max_limit_if_thin_file": round(current * f["thin_file_cap"]) if thin else None,
            "cap_multiplier": f["thin_file_cap"] if thin else None,
            "must_refer_to_credit_officer": thin, "reason_code_if_limited": "AA03" if thin else None,
        },
        "eligibility_s1": {
            "policy": "POL-CRD-001",
            "utilisation_3m_avg": util, "minimum_utilisation_pct": f["min_utilisation_pct"],
            "utilisation_meets_minimum": util * 100 >= f["min_utilisation_pct"],
            "internal_score_meets_minimum": score_ok,
            "internal_score_note": "INTERNAL - never disclose the score, the threshold outcome or the word 'score'",
            "card_open_minimum_cycles_proxy": history >= f["min_statement_cycles"],
            "payments_past_due": "unknown - payment history not available to this assistant",
        },
        "standard_max_limit": round(current * f["standard_cap"]),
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


# Figures the rules engine calculates and no document states, with the policy each one applies. The model may cite these
# by name; every other check is cited through the policy text or the account field behind it. Nothing about the internal
# score or the vulnerability flag may ever be listed here: a citation is shown to the customer.
CITABLE_FIGURES = {
    "shortfall": "POL-FEE-007", "refresh_due_date": "POL-KYC-008", "days_overdue": "POL-KYC-008",
    "bar_ends_on": "POL-CRD-001", "standard_max_limit": "POL-CRD-001", "max_limit_if_thin_file": "POL-CRD-003",
}


def citable_figures(checks: dict | None) -> dict:
    """{name: value} of the calculated figures that exist for this customer. A zero shortfall or overdue count is left out:
    there is nothing to state."""
    if not checks:
        return {}
    li = checks["limit_increase"]
    bar = next((m for m in li["mandatory_declines"] if m["rule"] == "recent_limit_increase"), {})
    found = {
        "shortfall": checks["annual_fee_waiver"]["shortfall"],
        "refresh_due_date": checks["re_kyc"]["refresh_due_date"], "days_overdue": checks["re_kyc"]["days_overdue"],
        "bar_ends_on": bar.get("bar_ends_on"), "standard_max_limit": li["standard_max_limit"],
        "max_limit_if_thin_file": li["thin_file"]["max_limit_if_thin_file"],
    }
    return {name: found[name] for name in CITABLE_FIGURES if found[name]}


def linked_policies(checks: dict) -> list[str]:
    """Policies whose rules fired for this customer: their text is attached to the evidence automatically."""
    docs: list[str] = []
    for md in checks["limit_increase"]["mandatory_declines"]:
        docs.extend(md["policies"])
    if checks["limit_increase"]["thin_file"]["internal_history_below_minimum"]:
        docs.append("POL-CRD-003")
    if checks["limit_increase"]["mandatory_declines"]:
        docs.append("POL-GOV-009")
    if checks["conflicts_material_for_customer"]["CONFLICT-001"]:
        docs.append("POL-CRD-011")
    return list(dict.fromkeys(docs))

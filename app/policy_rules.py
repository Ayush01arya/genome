"""The figures the rules engine applies, read from the governed policy documents when the corpus is loaded.

No policy figure is written in code. SENTENCES lists, for each rule, the document it comes from and the sentence that
states it; the figure is taken from that sentence and the sentence itself is kept, so code-written declines and the
conflict registry quote exactly what the document says today. Change "6 months" to "9 months" in POL-CRD-001, restart,
and the checks, the decline wording and the citation all follow.

Two safeguards:
  * only an effective policy can set a rule (never a draft or informal notes), and it is read from the sanitised text, so
    a quarantined injection cannot;
  * a rule that cannot be read, or is stated twice, is a problem, and `Corpus.require_rules()` then stops the service from
    starting. Guessing, or keeping last week's figure, would be worse than not starting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_N = r"([\d,]+(?:\.\d+)?)"
# rule name: (document, the sentence that states it). Group 1, where there is one, is the figure.
SENTENCES: dict[str, tuple[str, str]] = {
    # POL-CRD-001 eligibility and caps
    "min_statement_cycles": ("POL-CRD-001", rf"The card has been open for at least {_N} statement cycles\."),
    "min_utilisation_pct": ("POL-CRD-001", rf"Current utilisation over the last \d+ cycles averages at least {_N}%"),
    "min_internal_score": ("POL-CRD-001", rf"internal behavioural score is {_N} or above"),
    "standard_cap": ("POL-CRD-001", rf"{_N}x the existing limit"),
    # POL-CRD-001 mandatory declines and the written reason
    "increase_bar_months": ("POL-CRD-001", rf"The customer has had a limit increase approved in the (?:preceding|previous|"
                                           rf"last|past) {_N} months\."),
    "dispute_decline": ("POL-CRD-001", r"An unresolved dispute exists on the account\."),
    "written_reason_days": ("POL-CRD-001", rf"Where a request is declined the customer must be given a reason in plain "
                                           rf"language within {_N} calendar days\."),
    # the other documents
    "thin_file_months": ("POL-CRD-003", rf"fewer than {_N} months of internal repayment history"),
    "thin_file_cap": ("POL-CRD-003", rf"capped at {_N}x the existing limit"),
    "thin_file_eligible": ("POL-CRD-003", r"Thin-file customers remain eligible for a limit increase"),
    "review_cycle_gap_months": ("POL-CRD-011", rf"a customer may be considered for a further increase {_N} months after a "
                                               rf"previous increase"),
    "dispute_blocks_increase": ("POL-SVC-005", r"No credit limit increase may be processed\."),
    "vulnerable_decline": ("POL-CON-004", r"Credit limit increases are declined regardless of score or affordability\."),
    "re_kyc_years_high": ("POL-KYC-008", rf"{_N} years for high-risk"),
    "re_kyc_years_medium": ("POL-KYC-008", rf"{_N} years for medium-risk"),
    "re_kyc_years_low": ("POL-KYC-008", rf"{_N} years for low-risk"),
    "re_kyc_grace_days": ("POL-KYC-008", rf"Where re-KYC is overdue by more than {_N} days"),
    "re_kyc_blocks_increase": ("POL-KYC-008", r"Existing limits are unaffected but may not be increased\."),
    "late_fee_low": ("POL-FEE-007", rf"Late payment, balance up to [\d,]+ \| {_N}"),
    "late_fee_low_upto": ("POL-FEE-007", rf"Late payment, balance up to {_N}"),
    "late_fee_high": ("POL-FEE-007", rf"Late payment, balance above [\d,]+ \| {_N}"),
    "late_fee_high_above": ("POL-FEE-007", rf"Late payment, balance above {_N}"),
}
FEE_WAIVER_RE = re.compile(r"Annual card fee,\s*(\w+)\s*\|\s*Waived on spend of\s+([\d,]+)", re.I)
REVOLVE_RATE_RE = re.compile(r"Revolve rate\s+([\d.]+)%\s+per\s+month", re.I)


class PolicyRuleError(RuntimeError):
    """The policy documents no longer state a rule the service depends on."""


@dataclass(frozen=True)
class PolicyRules:
    figures: dict[str, float]          # by rule name; whole numbers are ints
    quotes: dict[str, str]             # by rule name: the document's own words, usable as a citation snippet
    fee_waiver_spend: dict[str, int]   # card product -> spend that waives the annual fee
    revolve_rate_pct: dict[str, float]
    problems: tuple[str, ...]


def _number(text: str) -> float:
    n = float(text.replace(",", ""))
    return int(n) if n.is_integer() else n


def read_policy_rules(docs: dict[str, Any]) -> PolicyRules:
    figures: dict[str, float] = {}
    quotes: dict[str, str] = {}
    problems: list[str] = []
    for name, (doc_id, sentence) in SENTENCES.items():
        doc = docs.get(doc_id)
        if doc is None or doc.authority != "policy":
            problems.append(f"{doc_id}: {'missing' if doc is None else 'not an effective policy'}, so it cannot set {name}")
            continue
        found = list(re.finditer(sentence.replace(" ", r"\s+"), doc.clean_text, re.I))
        if len(found) != 1:
            problems.append(f"{doc_id}: expected one sentence stating {name}, found {len(found)}")
            continue
        quotes[name] = " ".join(found[0].group(0).split())
        if found[0].groups():
            figures[name] = _number(found[0].group(1))
    if figures.get("late_fee_low_upto") != figures.get("late_fee_high_above"):
        problems.append("POL-FEE-007: the two late payment rows do not meet at one balance")

    fees, terms = docs.get("POL-FEE-007"), docs.get("POL-PRD-010")
    waiver = {m[1]: int(_number(m[2])) for m in FEE_WAIVER_RE.finditer(fees.clean_text)} if fees else {}
    rates = {c.section.split()[0]: float(m[1]) for c in (terms.chunks if terms else ())
             if c.section.endswith(" Card") and (m := REVOLVE_RATE_RE.search(c.text))}
    if not waiver:
        problems.append("POL-FEE-007: no annual fee waiver row found")
    if not rates:
        problems.append("POL-PRD-010: no revolve rate found")
    return PolicyRules(figures, quotes, waiver, rates, tuple(problems))

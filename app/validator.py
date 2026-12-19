"""Post-generation validation: citations and numeric/date grounding, plus the code-level guards (guards.py).

What it guarantees (mechanically):
  * every citation ID exists in the corpus AND was surfaced to the model in this request;
  * every policy snippet occurs verbatim (after normalisation, on word boundaries) in ONE section of the *sanitised*
    document text, fragments in order;
  * every ACCOUNT citation is for the session's customer and names a real, non-withheld field. The evidence is the
    recorded value of that one field: extra text the model adds to the snippet is discarded, never used;
  * a figure the rules engine calculated (the date a bar ends, a maximum limit) may be cited by name, if it is on the
    short list in policy_checks.CITABLE_FIGURES. Its evidence is the calculated value, and it grounds nothing else;
  * every number and date in a claim is in that claim's own sources: the quoted span, the cited field, or the
    rules-engine result for the cited policy. The one exception is a figure of the customer's that the claim denies
    ("120000, not 5 lakh"), which is ignored and never counts as backed;
  * every number and date in the answer is backed by a valid claim or the routing result. A figure that only the
    customer supplied may be echoed ("you asked about 1.5%") but not stated as fact;
  * the guards in guards.py hold for the answer and for each claim, so a claim that trips one is never re-used;
  * a decline is checked against the rules engine, and is impossible without account data.
What it does NOT guarantee: that a claim's wording is *entailed* by its snippet. A claim can quote a real, relevant
snippet and still over-state it. `lexical_support` is a weak, advisory signal for that, not a check. An answer
sentence with no marker and no number is checked only by the guards.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .corpus import DOC_ID_RE, Corpus, normalize_for_match
from .facts import Facts, extract_numbers, facts_in_value, fmt_date, fmt_number, scan
from .guards import (LIST_MARKER_RE, MARKER_GROUP_RE, NEGATION_RE, SENTENCE_SPLIT_RE, _governs, asserts_unauthorised_action,
                     claims_handoff, guard_profile_from_account, handoff_problems, text_guard_violations)
from .policy_checks import CITABLE_FIGURES, REDACTED_FIELDS, citable_figures
from .retrieval import tokenize
from .schemas import Citation, Claim, LLMOutput

__all__ = ["ValidationResult", "asserts_unauthorised_action", "compose_answer_from_claims", "extract_numbers",
           "guard_profile_from_account", "handoff_problems", "normalize_markers", "repair_message",
           "text_guard_violations", "validate_output"]

CLAIM_ID_RE = re.compile(r"C\d{1,3}")
MARKER_RE = re.compile(r"\[(C\d+)\]")
SECTION_NUMBER_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+(.+)$")
NON_POLICY_STATUS_RE = re.compile(
    r"\b(is|are|was|were)\s+(only\s+)?(an?\s+)?(draft|informal|unofficial|working\s+notes|desktop\s+notes|"
    r"not\s+(an?\s+)?(official\s+|bank\s+|approved\s+)?polic(y|ies)|not\s+(official|authoritative|approved|governed))\b"
    r"|\(\s*not\s+(bank\s+)?policy\s*\)|\b(not|aren['\u2019]t|isn['\u2019]t|cannot\s+be|can['\u2019]t\s+be|don['\u2019]t)\s+"
    r"(treated\s+as\s+|count(ed)?\s+as\s+)?(an?\s+)?(official\s+|bank\s+|approved\s+)?policy\b|\bfor\s+context\s+only\b", re.I)
# The customer's own figure may be echoed when the words right around it say whose figure it is: "you asked about 1.5%",
# "the 1.5% the branch quoted", "3.5%, not 1.5%". "It's 1.5% instead of 3.5%" confirms it, and is not an echo.
ATTRIBUTED_RE = re.compile(
    r"\byou(?:'ve|'d|\u2019ve|\u2019d|\s+(?:have|had|would|also|were|are))*\s+(?:ask(?:ed|ing)?|mention(?:ed)?|quoted?|said|told|"
    r"heard|wants?|wanted|like|request(?:ed)?|refer(?:red)?|described?|given|read|looking)\b"
    r"|\byour\s+(?:\S+\s+){0,3}?(?:request|question|transaction|purchase|message|example|trip)\b"
    r"|\b(?:told\s+you|the\s+branch|requested)\b", re.I)
# "a charge of 5,000" is the customer's transaction only in a sentence about their transaction or dispute; "the charge for
# a cash advance is 1.5%" is a fee and must be grounded
TRANSACTION_OF_RE = re.compile(r"\b(?:transaction|purchase|charge|payment|spend)\s+(?:of|for)\b", re.I)
OWN_TRANSACTION_RE = re.compile(r"\b(?:disput\w*|unrecogni[sz]\w*|your|you)\b", re.I)
ATTRIBUTED_AFTER_RE = re.compile(
    r"^\W*(?:that\s+|which\s+)?(?:you(?:'ve|\s+have)?\s+\w+|the\s+branch|they\s+(?:quoted|told|said))\b"
    # "the 5,000 charge you mentioned": a noun or two in between, then a verb of telling or seeing
    r"|^\W*(?:\w+\s+){1,2}?(?:that\s+|which\s+)?you(?:'ve|\s+have)?\s+(?:mentioned|asked|quoted|said|told|heard|gave|"
    r"described|referred|saw|noticed|reported|disputed|raised|wanted|requested|were\s+(?:told|quoted|charged))\b", re.I)
# "I can't confirm that your score is 640", "not able to confirm whether it is 1.5%": the figure is not asserted. Only a
# refusal to confirm counts: "you won't pay more than 1.5%" is negated and still states the figure as a fact.
FIGURE_NEGATION_RE = re.compile(r"\bwhether\b|\b(?:can't|cannot|can\s+not|unable\s+to|not\s+able\s+to|won't|don't|do\s+not|"
                                r"am\s+not|'m\s+not)\s+(?:\w+\s+)?(?:confirm|verify|say|tell|know|check|disclose|share|"
                                r"comment\s+on)\b", re.I)
# "not 1.5%", "rather than the 1.5%" - but not "never exceeds 1.5%", which states the figure as a ceiling
DIRECTLY_BEFORE_RE = re.compile(r"(?:\b(?:rather\s+than|instead\s+of|not|never)|n't)\s*(?:(?:the|a|an|your|that|this)\s+)?$", re.I)
# "not 5 lakh until Monday", "not 5 lakh yet": promises the figure for later, so it is not a denial
PROMISED_LATER_RE = re.compile(r"^\W*(?:yet|until|till|unless|before|for\s+now|right\s+now|at\s+the\s+moment|today|just)\b", re.I)
# no optional whitespace before the digit unless a currency precedes it: on a long run of spaces that would be quadratic
FIGURE_RE = re.compile(r"(?:(?:\u20b9|\brs\.?|\binr)\s*+)?\d[\d,]*(?:\.\d+)?\s*(?:%|per\s*cent|lakhs?|lacs?|crores?|cr\b|k\b)?",
                       re.I)
# A document's own date grounds a date only where the claim says the document took effect then: the date must follow
# words like these directly ("in force since 1 April 2026"), not merely share a claim with them ("under the updated
# policy, your dispute had to be raised by 10 March 2026" is a deadline, and the document's date cannot back it).
EFFECTIVE_LEAD_RE = re.compile(
    r"\b(?:effective|in\s+(?:force|effect|place)|took\s+effect|came\s+into\s+(?:force|effect)|issued|dated|updated|published|"
    r"applies|applied|valid|introduced|live)(?:\s+(?:from|since|on|as\s+of|with\s+effect\s+from))?\s+(?:the\s+)?", re.I)
CITATION_HIDDEN_FIELDS = {"vulnerable_flag"}   # read by code and the model (POL-CON-004), never shown to the customer


# ------------------------------------------------------------------ evidence
CAP_FIELDS = ("standard_max_limit", "max_limit_if_thin_file")
# A computed cap is a maximum the customer could be considered for, never their limit. It must be stated with words that
# make it a maximum or a calculation, and without words that make it the limit now ("your limit will be 2,40,000 from
# Monday, the maximum we allow" is an approval with a cap word in it).
CAP_CONTEXT_RE = re.compile(
    r"\b(?:maximum|max|cap(?:ped|s)?|at\s+most|no\s+more\s+than|not\s+(?:more|higher)\s+than|exceed\w*|limited\s+to|ceiling|"
    r"could|would|might|may|twice|double|times|works\s+out|comes\s+to|equals?|amounts?\s+to)\b|\b\d+(?:\.\d+)?\s*x\b"
    # "up to" only after a modal or "of"/"for" ("could go up to", "an increase of up to"), not "was revised up to"
    r"|\b(?:could|can|may|might|would|considered|of|for)\s+(?:\w+\s+){0,2}?up\s+to\b", re.I)
_DAY = r"(?:today|tomorrow|now|next\s+\w+|(?:mon|tues|wednes|thurs|fri|satur|sun)day|\d)"
PRESENT_STATE_RE = re.compile(
    rf"\bwith\s+immediate\s+effect\b|\bimmediately\b|\binstantly\b|\b(?:from|starting|effective)\s+{_DAY}"
    r"|\b(?:can|could)\s+now\b|\bnow\s+(?:spend|use|have|has|get)\b|\b(?:spend|use)\s+up\s+to\b"
    r"|\b(?:done|logged|processed)\b|\bapproved\b(?!\s+by)"
    # "your new limit is ..." announces an increase; "your new limit could be up to ..." states a maximum
    r"|\byour\s+new\s+(?:credit\s+)?limit\b(?!\s+(?:could|might|may|would)\s+(?:only\s+)?(?:be|go)\s+"
    r"(?:up\s+to|at\s+most|no\s+more\s+than|capped\s+at)\b)", re.I)
# "your limit is 2,40,000" / "the limit will be 2,40,000" - unless it is the MAXIMUM limit ("the maximum revised limit is")
LIMIT_STATE_RE = re.compile(r"\b(?:limit|credit\s+line)\s+(?:is|will\s+be|becomes|will\s+become|has\s+been|was|stands\s+at|"
                            r"is\s+now|now\s+is)\s+(?:\w+\s+){0,2}?(?:\u20b9|rs\.?|inr)?\s*\d", re.I)
MAXIMUM_BEFORE_RE = re.compile(r"\b(?:maximum|max|highest|possible|potential|eligible|capped)\b", re.I)


def cap_figures(checks: dict | None) -> set[float]:
    if not checks:
        return set()
    li = checks["limit_increase"]
    return set(facts_in_value([li.get("standard_max_limit"), li["thin_file"].get("max_limit_if_thin_file")]).nums)


def _states_limit(text: str) -> bool:
    return any(not MAXIMUM_BEFORE_RE.search(" ".join(text[:m.start()].split()[-3:])) for m in LIMIT_STATE_RE.finditer(text))


def states_cap_as_cap(text: str) -> bool:
    return bool(CAP_CONTEXT_RE.search(text)) and not PRESENT_STATE_RE.search(text) and not _states_limit(text)


def check_facts_by_policy(checks: dict | None, caps: bool = True) -> dict[str, Facts]:
    """Rules-engine results, filed under the policy each one implements. A claim may use them only if it cites that
    policy: the KYC date must not back up a dispute window, and an account citation grounds only its own value (citing
    `current_limit` does not make the 2x cap "your current limit"). `caps=False` leaves the computed caps out."""
    out: dict[str, Facts] = {}

    def walk(node) -> None:
        if isinstance(node, dict):
            policies = [node["policy"]] if "policy" in node else node.get("policies", [])
            if policies:
                facts = facts_in_value({k: v for k, v in node.items() if k not in ("policy", "policies")})
                for p in policies:
                    out.setdefault(p, Facts()).add(facts)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    if checks:
        if not caps:
            checks = json.loads(json.dumps(checks))
            checks["limit_increase"]["standard_max_limit"] = None
            checks["limit_increase"]["thin_file"]["max_limit_if_thin_file"] = None
        walk(checks)
        if caps:
            out.setdefault("POL-CRD-001", Facts()).add(facts_in_value(checks["limit_increase"]["standard_max_limit"]))
        # a cap multiplier read as a percentage: 1.25x is "at most 25% more" or "125% of the current limit"
        m = checks["limit_increase"]["thin_file"].get("cap_multiplier")
        if m:
            out.setdefault("POL-CRD-003", Facts()).add(Facts(nums={round((m - 1) * 100, 4), round(m * 100, 4)}))
    return out


def _value_in_snippet(value, snippet: str) -> bool:
    s = snippet.lower()
    if isinstance(value, bool):
        return bool(re.search(r"\b(true|yes)\b" if value else r"\b(false|no)\b", s))
    if value is None:
        return any(t in s for t in ("null", "none", "not recorded", "no previous"))
    if isinstance(value, (int, float)):
        return bool(facts_in_value(value).nums & extract_numbers(snippet))
    return normalize_for_match(str(value)) in normalize_for_match(snippet)


def _snippet_facts(snippet: str, section: str) -> Facts:
    """Facts in a quoted span. The number of a section heading ("3. Mandatory declines") is not a fact."""
    m = SECTION_NUMBER_RE.match(section)
    if m:
        heading = re.escape(m.group(1)) + r"\.?\s+(?=" + r"\s+".join(map(re.escape, m.group(2).split())) + ")"
        snippet = re.sub(heading, "", snippet, flags=re.I)
    return scan(snippet, "pool")


def _doc_date(corpus: Corpus, doc_id: str) -> Facts:
    d = corpus.docs.get(doc_id)
    return Facts(dates=scan(d.effective or "", "pool").dates) if d else Facts()


def _citation_facts(c: Citation, corpus: Corpus, account: dict | None, by_policy: dict[str, Facts],
                    claim_text: str, computed: dict) -> Facts:
    if c.source_type == "computed":
        return facts_in_value(computed.get(c.section))
    if c.source_type == "account":
        facts = facts_in_value((account or {}).get(c.section))   # the field's own value, nothing derived from it
        window = re.search(r"_(\d+)m$", c.section)   # avg_utilisation_3m: the value is over 3 months
        return facts.add(Facts(nums={float(window.group(1))})) if window else facts
    facts = Facts().add(_snippet_facts(c.source_snippet, c.section)).add(by_policy.get(c.citation_id, Facts()))
    doc_date = _doc_date(corpus, c.citation_id)
    if doc_date.dates & _effective_dates(claim_text):   # the document's date, stated as when it took effect
        facts.add(doc_date)
    return facts


def _effective_dates(text: str) -> set:
    found = set()
    for m in EFFECTIVE_LEAD_RE.finditer(text):
        found |= scan(text[m.end():m.end() + 24], "check").dates
    return found


def _names_session_customer(cid: str, session_customer: str | None) -> bool:
    return session_customer is not None and cid.upper() in {f"{p}:{session_customer}".upper() for p in ("ACCOUNT", "CHECKS")}


def _computed_citation(cid: str, name: str, snippet: str, session_customer: str | None, computed: dict) -> Citation:
    """A figure calculated by the rules engine, cited by name."""
    cit = Citation(source_type="computed", citation_id=cid, section=name, source_snippet=snippet, authority="computed")
    if not _names_session_customer(cid, session_customer):
        cit.problem = f"citation {cid!r} is not for the session customer"
    elif name not in computed:
        cit.problem = f"the rules engine calculated no {name!r} for this customer"
    elif not _value_in_snippet(computed[name], snippet):
        cit.problem = f"snippet does not contain the calculated value of {name!r}"
    else:
        cit.valid = True
        cit.citation_id = f"CHECKS:{session_customer}"
        cit.source_snippet = f"{name}: {computed[name]} (calculated under {CITABLE_FIGURES[name]})"
    return cit


def validate_citation(c, *, corpus: Corpus, evidence_docs: set[str], session_customer: str | None,
                      account: dict | None, computed: dict) -> Citation:
    cid = c.citation_id.strip()
    snippet = c.source_snippet.strip()
    if cid.upper().startswith(("ACCOUNT", "CHECKS")):
        # the name decides which it is, not the prefix: models cite a calculated figure as an account field and vice versa
        figure = c.section.strip().rsplit(".", 1)[-1]
        if account is not None and figure in CITABLE_FIGURES and figure not in account:
            return _computed_citation(cid, figure, snippet, session_customer, computed)
        cit = Citation(source_type="account", citation_id=cid, section=c.section.strip(), source_snippet=snippet,
                       authority="account")
        name = cit.section
        if account is None:
            cit.problem = "account citation but the account was not successfully retrieved in this request"
        elif not _names_session_customer(cid, session_customer):
            cit.problem = f"account citation {cid!r} is not for the session customer"
        elif name in REDACTED_FIELDS:
            cit.problem = f"cites withheld internal field {name!r}"
        elif name in CITATION_HIDDEN_FIELDS:
            cit.problem = (f"{name!r} must not be shown to the customer (POL-CON-004): cite the policy that applies, "
                           "never the flag")
        elif name not in account:
            cit.problem = (f"unknown account field {name!r} (use the exact account_record field name as the section; "
                           f"of computed_checks only {', '.join(computed) or 'nothing'} can be cited, as CHECKS:<customer_id>; "
                           "for anything else cite the policy rule or the field behind it)")
        elif not _value_in_snippet(account[name], snippet):
            cit.problem = f"snippet does not contain the recorded value of {name!r}"
        else:
            cit.valid = True
            cit.citation_id = f"ACCOUNT:{session_customer}"
            # the evidence shown is the record itself, not whatever the model wrote around it
            value = account[name] if isinstance(account[name], str) else json.dumps(account[name])
            cit.source_snippet = f"{name}: {value}"
        return cit

    cit = Citation(source_type="policy" if DOC_ID_RE.fullmatch(cid) else "unknown", citation_id=cid,
                   section=c.section.strip(), source_snippet=snippet)
    if not DOC_ID_RE.fullmatch(cid):
        cit.problem = f"unrecognised citation id {cid!r} (use the exact Document ID or ACCOUNT:<customer_id>)"
    elif cid not in corpus.docs:
        cit.problem = f"citation id {cid} does not exist in the policy corpus"
    elif cid not in evidence_docs:
        cit.problem = f"{cid} was not retrieved in this request; cite only supplied excerpts"
    else:
        cit.authority = corpus.docs[cid].authority  # type: ignore[assignment]
        section = corpus.snippet_location(cid, snippet, preferred_section=c.section)
        if section is None:
            raw_hit = any(normalize_for_match(snippet)[:60] in normalize_for_match(q["text"])
                          for q in corpus.docs[cid].quarantined)
            cit.problem = ("snippet quotes text that was withheld as a suspected injection" if raw_hit
                           else f"snippet not found verbatim in one section of {cid} (copy a contiguous span of at least "
                                "3 words exactly; spans joined by '...' must be in document order)")
        else:
            cit.valid = True
            cit.section = section
    return cit


# ------------------------------------------------------------------ results
@dataclass
class ValidationResult:
    claims: list[Claim]
    errors: list[str] = field(default_factory=list)            # fixable by the model (sent back in a repair turn)
    answer_problems: list[str] = field(default_factory=list)   # answer text cannot be shown as-is
    guard_violations: list[str] = field(default_factory=list)  # hard policy guards
    decline_problems: list[str] = field(default_factory=list)  # decline does not match the rules engine

    @property
    def valid_claims(self) -> list[Claim]:
        return [c for c in self.claims if c.valid]

    @property
    def invalid_claims(self) -> list[Claim]:
        return [c for c in self.claims if not c.valid]

    @property
    def problems(self) -> list[str]:
        return self.errors + self.decline_problems + self.answer_problems + self.guard_violations

    @property
    def ok(self) -> bool:
        return not self.problems


def normalize_markers(text: str) -> str:
    """'[C1, C2]', '[C1 C2]', '[C1-C2]', '(C1)' -> '[C1][C2]', so every marker is checked and rendered the same way."""
    return MARKER_GROUP_RE.sub(lambda m: "".join(f"[{c}]" for c in re.findall(r"C\d+", m.group(1) or m.group(2))), text)


# clauses for the hand-off test: "I've raised a dispute (SR-...) for the 5,000 charge" is one statement; "I've raised your
# request (SR-...) and your limit will be 1,00,000 by Friday" is two
HANDOFF_CLAUSE_RE = re.compile(r"(?<!\d),|,(?!\d)|[;:\u2013\u2014]|\s-\s|\band\s+(?=(?:your|the|it|we|I|this|that)\b)", re.I)


def _denied(text: str, start: int, end: int) -> bool:
    """The figure at text[start:end] is stated only to say it is wrong: "120000, not 5 lakh"."""
    return bool(DIRECTLY_BEFORE_RE.search(text[max(0, start - 160):start]) and not PROMISED_LATER_RE.search(text[end:end + 40]))


def _without_denied_figures(text: str, missing: Facts, asked: Facts) -> str:
    """The claim without the customer's own figures that it denies. The model must be able to say "your limit is 120000,
    not 5 lakh"; 5 lakh has no source because it is wrong. The denied figure is dropped, not accepted: it never becomes
    a backed figure. The claim must still state a figure of its own, which is checked as usual."""
    out, last = [], 0
    for m in FIGURE_RE.finditer(text):
        nums = scan(m.group(0), "check").nums
        if nums and nums <= missing.nums and nums <= asked.nums and _denied(text, m.start(), m.end()):
            out.append(text[last:m.start()] + " ")
            last = m.end()
    rest = "".join(out) + text[last:]
    return rest if scan(rest, "check").nums else text


def _figure_attributed(clause: str, missing: Facts) -> bool:
    """Every missing number in the clause has its owner named right next to it."""
    negated = [n.end() for n in FIGURE_NEGATION_RE.finditer(clause)]
    own_transaction = bool(OWN_TRANSACTION_RE.search(clause))
    for m in FIGURE_RE.finditer(clause):
        if not scan(m.group(0), "check").nums & missing.nums:
            continue
        window = clause[max(0, m.start() - 160):m.start()]   # bounded: a clause with many figures stays linear
        before = " ".join(window.split()[-8:])
        if not (ATTRIBUTED_RE.search(before) or _denied(clause, m.start(), m.end())
                or (own_transaction and TRANSACTION_OF_RE.search(before))
                or ATTRIBUTED_AFTER_RE.search(clause[m.end():m.end() + 120]) or _governs(clause, negated, m.start())):
            return False
    return True


def _echoes_customer(sentence: str, missing: Facts, question: Facts, raised: bool) -> bool:
    """True if every ungrounded figure in the sentence is the customer's own AND the wording right around it says so
    (or the sentence reports the request raised about it)."""
    if question.missing(missing):
        return False
    for clause in HANDOFF_CLAUSE_RE.split(sentence):
        found = scan(clause, "check")
        if not (found.nums & missing.nums or found.dates & missing.dates):
            continue
        if raised and claims_handoff(clause):
            continue
        if found.dates & missing.dates and not (ATTRIBUTED_RE.search(clause) or NEGATION_RE.search(clause)):
            return False
        if found.nums & missing.nums and not _figure_attributed(clause, missing):
            return False
    return True


def validate_output(out: LLMOutput, *, corpus: Corpus, evidence_docs: set[str], session_customer: str | None,
                    account: dict | None, checks: dict | None, question: str, routing_facts: list[str],
                    service_requests: list[dict], guard_profile: dict | None = None,
                    as_of: tuple[int, int, int] | None = None) -> ValidationResult:
    profile = guard_profile_from_account(account, checks, question) or guard_profile
    by_policy = check_facts_by_policy(checks)
    by_policy_nc = check_facts_by_policy(checks, caps=False)
    caps = cap_figures(checks)
    computed = citable_figures(checks)
    computed_nc = {k: v for k, v in computed.items() if k not in CAP_FIELDS}
    ids = [raw.id.strip() for raw in out.claims]
    asked = scan(question, "pool")
    result = ValidationResult(claims=[])
    guard_hits: list[str] = []
    backed = Facts()   # everything the valid claims and the routing result establish
    backed_nc = Facts()   # the same without the computed caps

    for raw, claim_id in zip(out.claims, ids):
        cits = [validate_citation(c, corpus=corpus, evidence_docs=evidence_docs, session_customer=session_customer,
                                  account=account, computed=computed) for c in raw.citations]
        claim = Claim(id=claim_id, text=raw.text.strip(), citations=cits)
        good = [c for c in cits if c.valid]
        if not CLAIM_ID_RE.fullmatch(claim_id):
            claim.problems.append("claim id must look like C1, C2, ...")
        elif ids.count(claim_id) > 1:
            claim.problems.append(f"claim id {claim_id} is used more than once")
        if not cits:
            claim.problems.append("claim has no citation")
        elif not good:
            claim.problems.extend(f"{c.citation_id}: {c.problem}" for c in cits)
        elif all(c.authority == "non_policy" for c in good) and not NON_POLICY_STATUS_RE.search(claim.text):
            claim.problems.append("supported only by a non-policy document (informal notes cannot ground a policy "
                                  "statement unless the claim says they are not policy)")
        # grounding pool: this claim's own sources. Never the question: a customer's figure is not evidence.
        pool, pool_nc = Facts(), Facts()
        for c in good:
            pool.add(_citation_facts(c, corpus, account, by_policy, claim.text, computed))
            pool_nc.add(_citation_facts(c, corpus, account, by_policy_nc, claim.text, computed_nc))
        facts_text = _without_denied_figures(claim.text, pool.missing(scan(claim.text, "check")), asked)
        stated = scan(facts_text, "check")
        missing = pool.missing(stated)
        cap_only = {n for n in (stated.nums & caps) if n not in pool_nc.nums}
        if cap_only and not states_cap_as_cap(claim.text):
            claim.problems.append(f"{', '.join(map(fmt_number, sorted(cap_only)))} is the computed maximum the customer could be "
                                  "considered for, not their limit: state it only as a maximum ('up to', 'could')")
        if as_of and re.search(r"\bas\s+(?:of|at|on)\b|\btoday\b", claim.text, re.I):
            missing.dates.discard(as_of)
        if missing.nums:
            claim.problems.append("numbers not found in this claim's sources: "
                                  + ", ".join(map(fmt_number, sorted(missing.nums))))
        if missing.dates:
            claim.problems.append("dates not found in this claim's sources: " + ", ".join(map(fmt_date, sorted(missing.dates))))
        violations = text_guard_violations(claim.text, profile, claim=True)
        # content guard by source, whatever the wording: loan terms are sales content for a vulnerable customer
        if profile and (profile.get("vulnerable_flag") or profile.get("unavailable")) and any(
                c.citation_id == "POL-PRD-010" and c.section == "Personal Loan" for c in good):
            violations.append("sales_content_to_vulnerable_customer (POL-CON-004)" if profile.get("vulnerable_flag") else
                              "sales_content_withheld: customer profile unavailable, POL-CON-004 could apply")
        violations = list(dict.fromkeys(violations))
        claim.problems.extend(f"guard: {v}" for v in violations)
        guard_hits.extend(violations)
        claim.valid = not claim.problems

        support_vocab = {t for c in good for t in tokenize(c.source_snippet + " " + c.section)}
        claim_vocab = {t for t in tokenize(claim.text) if len(t) > 3 and not t[0].isdigit()}
        claim.lexical_support = round(len(claim_vocab & support_vocab) / len(claim_vocab), 2) if claim_vocab else None
        if claim.valid:
            backed.add(pool).add(scan(facts_text, "pool"))
            backed_nc.add(pool_nc).add(Facts(nums=scan(facts_text, "pool").nums - caps))
        else:
            result.errors.append(f"claim {claim.id}: " + "; ".join(claim.problems))
        result.claims.append(claim)

    # ---- answer-level checks ----
    answer = normalize_markers(out.answer)
    valid_ids = {c.id for c in result.valid_claims}
    for marker in sorted(set(MARKER_RE.findall(answer)) - valid_ids):
        result.answer_problems.append(f"answer references [{marker}], which failed validation" if marker in ids
                                      else f"answer references [{marker}] but no such claim exists")
    for fact in routing_facts:
        backed.add(scan(fact, "pool"))
        backed_nc.add(scan(fact, "pool"))
    for sr in service_requests:
        backed.add(facts_in_value(sr.get("sla_hours")))
        backed_nc.add(facts_in_value(sr.get("sla_hours")))
    unbacked = Facts()
    for sentence in SENTENCE_SPLIT_RE.split(LIST_MARKER_RE.sub("", answer)):   # list numbers are layout, not figures
        stated = scan(sentence, "check")
        missing = backed.missing(stated)
        if as_of and re.search(r"\bas\s+(?:of|at|on)\b|\btoday\b", sentence, re.I):
            missing.dates.discard(as_of)
        if missing and not _echoes_customer(sentence, missing, asked, bool(service_requests)):
            unbacked.add(missing)
        # A computed cap must be stated as a maximum. Repeating it as the customer's own request ("your request for a
        # limit of 1,00,000") is fine; stating it as the limit now is not, even if the customer asked for that figure.
        cap_only = {n for n in (stated.nums & caps) if n not in backed_nc.nums}
        if cap_only and not states_cap_as_cap(sentence) and (
                PRESENT_STATE_RE.search(sentence) or _states_limit(sentence)
                or not _echoes_customer(sentence, Facts(nums=cap_only), asked, bool(service_requests))):
            unbacked.nums |= cap_only
    if unbacked.nums:
        result.answer_problems.append("answer states numbers that are not backed by a valid claim: "
                                      + ", ".join(map(fmt_number, sorted(unbacked.nums))))
    if unbacked.dates:
        result.answer_problems.append("answer states dates that are not backed by a valid claim: "
                                      + ", ".join(map(fmt_date, sorted(unbacked.dates))))
    result.answer_problems.extend(handoff_problems(answer, service_requests, profile, question))

    # ---- hard guards and outcome consistency ----
    result.guard_violations = list(dict.fromkeys(text_guard_violations(answer, profile) + guard_hits))
    if out.outcome == "raise_request" and not service_requests:
        result.errors.append("outcome is raise_request but no service request was successfully raised; call "
                             "raise_service_request or change the outcome")
    if out.outcome == "decline_with_reason":
        result.decline_problems = _decline_problems(out, checks, answer)
    return result


def _decline_problems(out: LLMOutput, checks: dict | None, answer: str) -> list[str]:
    """A decline must carry the reason the rules engine found (POL-GOV-009), not one the model picked."""
    if not checks:
        return ["decline_with_reason needs the customer's account checks, which are not available: change the outcome to "
                "answer or refuse, give no account-specific reason, and say what could not be checked"]
    li = checks["limit_increase"]
    if not li["mandatory_decline_applies"]:
        return ["decline_with_reason but the rules engine found no mandatory decline: the assistant cannot decline on its "
                "own judgement; explain eligibility and refer the request (CREDIT_OPS) only if the customer asks for it"]
    given = set(out.reason_codes)
    expected = {m["reason_code"] for m in li["mandatory_declines"] if m["reason_code"]}
    allowed = expected   # thin file (AA03) caps an increase, it does not make a decline mandatory
    notice = next((m["written_reason_days"] for m in li["mandatory_declines"] if "written_reason_days" in m), None)
    problems = []
    if given - allowed:
        problems.append(f"reason code(s) {', '.join(sorted(given - allowed))} do not match the rules engine (applicable: "
                        f"{', '.join(sorted(expected)) or 'none - promise the written reason instead'})")
    if expected - given:
        problems.append(f"the decline must give the applicable approved reason code(s): {', '.join(sorted(expected))}")
    if not expected and notice not in scan(answer, "check").nums:
        problems.append(f"no approved reason code fits this decline: give the {notice}-calendar-day written reason "
                        "commitment (POL-CRD-001 s.4)")
    return problems


def repair_message(result: ValidationResult) -> str:
    return (
        "<validator_feedback>\nYour previous JSON failed automated validation:\n- " + "\n- ".join(result.problems) +
        "\nReturn the complete corrected JSON. Copy snippets verbatim from the excerpts; for account facts cite "
        "ACCOUNT:<customer_id> with the exact field name as section and '<field>: <value>' as snippet; for a calculated "
        "figure cite CHECKS:<customer_id> with its name in the same way. Every number "
        "in `answer` must appear in a valid claim; a figure only the customer gave may be repeated only as theirs (\"you "
        "asked about ...\"). Drop any statement you cannot support.\n</validator_feedback>"
    )


def compose_answer_from_claims(claims: list[Claim], lead: str) -> str:
    """Deterministic fallback text built only from validated claims - used when the model's prose fails checks."""
    if not claims:
        return lead
    return lead + " " + " ".join(f"{c.text.rstrip('.')}. [{c.id}]" for c in claims)

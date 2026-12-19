"""Code-level guards on customer-visible text: approvals, invented reasons, sales content, leaks and hand-off claims.

These are regular expressions. They catch the wordings we and our red-team thought of, and a paraphrase nobody
anticipated can still get through. They are the last line, not the only one: the assistant has no tool that can change
a limit, a figure that comes only from the customer's question cannot be stated as fact (validator.py), and decline
wording is owned by code (agent.py). A false positive costs one repair round; a false negative reaches a customer.
"""
from __future__ import annotations

import bisect
import re

from .corpus import canonical_text
from .facts import Facts, scan

# ------------------------------------------------------------------ text preparation
# Possessive quantifiers: each run of whitespace can be matched one way only, so an unclosed "[C1 C1 C1 ... x" in the
# customer's question cannot backtrack exponentially (round 4: 22 repeats took 3 s).
MARKER_GROUP_RE = re.compile(r"\[\s*+(C\d+(?:(?:\s*+(?:[,;&/\-]|and)\s*+|\s++)C\d+)*+)\s*+\]"
                             r"|\(\s*+(C\d+(?:\s*+[,;&]\s*+C\d+)*+)\s*+\)")
# a currency abbreviation ("Rs. 1,00,000") does not end a sentence
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(?<![Rr][Ss]\.)(?<![Ii][Nn][Rr]\.)\s+|\n+")
LIST_MARKER_RE = re.compile(r"(?m)^[ \t]*(?:\d{1,2}[.)]|[-*\u2022])[ \t]+")
CLAUSE_SPLIT_RE = re.compile(r"(?<!\d),|,(?!\d)|[;:()\u2013\u2014]|\s-\s")   # not the commas in 5,00,000
# Phrases that contain a negation or conditional word but do not negate what follows them.
IDIOM_RE = re.compile(
    r"\b(?:no\s+need\s+to\s+(?:wait|worry)|(?:don't|do\s+not)\s+worry|not\s+to\s+worry|no\s+(?:problem|worries|issues?|doubt)|"
    r"without\s+(?:delay|(?:a\s+)?doubt|further\s+ado)|(?:once|yet)\s+again|not\s+only)\b", re.I)


def plain(text: str) -> str:
    """What the customer reads, without the formatting that can hide a phrase from a pattern."""
    t = canonical_text(text).replace("\u2019", "'").replace("\u2018", "'")
    t = re.sub(r"[\u2010-\u2012]", "-", t)
    t = MARKER_GROUP_RE.sub(" ", t)
    t = LIST_MARKER_RE.sub("", t)   # "1. Your limit ..." - the list number is layout, not a sentence or a figure
    t = re.sub(r"[*`~#]+|(?<!\w)_+|(?<!_)_++(?!\w)", "", t)   # possessive: linear on long runs of underscores
    return re.sub(r"[ \t\u00a0]+", " ", IDIOM_RE.sub(" ", t))


# ------------------------------------------------------------------ is the statement asserted?
NEGATION_RE = re.compile(r"\b(?:not|never|cannot|unable|no|none|neither|nor)\b|n't\b", re.I)
CONDITIONAL_RE = re.compile(r"\b(?:if|once|when|whether|until|unless|after|before|as\s+soon\s+as)\b", re.I)
# Words that start a new statement, so an earlier negation or condition no longer governs what follows.
BREAK_RE = re.compile(r"\b(?:and|but|as|since|because|so|you|you'll|you're|it|we'll|I'll)\b", re.I)
RULE_PARAPHRASE_RE = re.compile(
    r"\b(?:preceding|previous|in\s+the(?:\s+(?:past|last))?|within(?:\s+the\s+last)?|less\s+than|under)\s+(?:\d+|six|three)\s+months\b"
    r"|\bif\s+you(?:'ve|\s+have)?\s+(?:already\s+)?had\b", re.I)
RECENT_RE = re.compile(r"\brecent(?:ly)?\b", re.I)
MAX_GAP_WORDS = 6


def _governs(clause: str, ends: list[int], start: int) -> bool:
    """Does the last negation/condition ending before `start` govern the text at `start`? (`ends`: sorted match ends)"""
    i = bisect.bisect_right(ends, start) - 1
    if i < 0 or start - ends[i] >= 120:
        return False
    between = clause[ends[i]:start]
    return len(between.split()) <= MAX_GAP_WORDS and not BREAK_RE.search(between)


def asserted(pattern: re.Pattern[str], text: str, recorded_date: str | None = None, whole_sentence: bool = False,
             first: bool = False) -> list[str]:
    """Matches of `pattern` stated as fact: not negated, not hypothetical, not the customer's recorded past increase.

    The negation or condition must come before the match in the same clause and govern it ("I can't confirm your limit
    has been increased"), so "Don't worry, your limit has been approved" is still caught. `whole_sentence` relaxes this
    for statements about the future ("If you'd like to dispute it, our team will contact you"). Each clause is scanned
    once, so the cost is linear in the text, not in matches x clause length. `first`: stop at the first hit.
    """
    recorded = scan(recorded_date, "pool") if recorded_date else Facts()
    hits: list[str] = []
    for sentence in SENTENCE_SPLIT_RE.split(plain(text)):
        clauses = [sentence] if whole_sentence else CLAUSE_SPLIT_RE.split(sentence)
        for clause in clauses:
            matches = list(pattern.finditer(clause))
            if not matches:
                continue
            if RULE_PARAPHRASE_RE.search(clause):
                continue
            neg = [n.end() for n in NEGATION_RE.finditer(clause)]
            cond = [c.end() for c in CONDITIONAL_RE.finditer(clause)]
            stated = scan(clause, "check") if recorded else None
            if stated is not None and ((stated.dates and all(recorded.grounds_date(d) for d in stated.dates))
                                       or (not stated and RECENT_RE.search(clause))):
                continue
            for m in matches:
                if NEGATION_RE.search(m.group(0)):
                    continue
                if whole_sentence and ((neg and neg[0] <= m.start()) or (cond and cond[0] <= m.start())):
                    continue
                if _governs(clause, neg, m.start()) or _governs(clause, cond, m.start()):
                    continue
                hits.append(m.group(0).strip())
                if first:
                    return hits
    return hits


# ------------------------------------------------------------------ approvals
_REQ = r"(?:request|application|enquir|inquir|query)"
_AUX = r"(?:\s+(?:has|have|had|is|was|are|were|will|gets|got)\b|'s\b)"
_FEW = r"(?:\s+\w+){0,3}?"
_LIMIT_SUBJECT = (rf"\b(?:your|the|this|that|new)\s+(?:(?!{_REQ}|dispute|complaint|ticket)\w+\s+){{0,4}}?"
                  rf"(?:limit|increase|enhancement)\b(?:\s+(?!{_REQ}|and\b|but\b|which\b|that\b)\w+){{0,4}}?")
_NOT_REQUEST = rf"(?!\s+(?:increase\s+|enhancement\s+|change\s+)?{_REQ})"
_YOUR_LIMIT = rf"(?:your|the)\s+(?:(?!{_REQ})\w+\s+){{0,3}}?(?:limit|increase)\b{_NOT_REQUEST}"
FORBIDDEN_ACTION_RE = re.compile("|".join([
    # the limit itself changed, or will
    rf"{_LIMIT_SUBJECT}{_AUX}{_FEW}\s+(?:approved|actioned|granted|sanctioned|increased|raised|enhanced|upgraded|doubled|"
    r"revised|lifted|pushed|adjusted|bumped|boosted|moved|stepped)\b",
    # the limit's new figure, stated as a fact or a promise ("your limit will be 1,00,000 by Friday")
    r"\b(?:your|the)\s+(?:credit\s+)?limit\s+(?:will\s+be|becomes|will\s+become|is\s+going\s+to\s+be)\s+(?:\u20b9|rs\.?|inr)?\s*\d",
    r"\b(?:your|the)\s+(?:\w+\s+)?limit\s+(?:will\s+)?(?:moves?|rises?|jumps?|steps?|climbs?|goes|go)\s+up\s+to\s+"
    r"(?:\u20b9|rs\.?|inr)?\s*\d",
    r"\blimit\s+(?:is|will\s+be)\s+(?:\u20b9|rs\.?\s*|inr\s*)?\d[\d,]*(?:\s+rs\.?)?\s+(?:with\s+(?:immediate\s+)?effect|effective|"
    r"starting|from\s+(?!(?:our|your|the)\s+(?:records?|account|statement|data|file)))",
    r"\b(?:is|that's|that\s+is|becomes|will\s+be)\s+your\s+new\s+(?:credit\s+)?limit\b",
    rf"{_LIMIT_SUBJECT}(?:\s+(?:has|have|had)\b|'s\b)(?:\s+\w+){{0,2}}?\s+been(?:\s+\w+){{0,2}}?\s+"
    r"(?:processed|set|changed|revised|updated|confirmed|extended)\b",
    # a request was approved ("raised"/"logged" is service-request language, handled below)
    # (a "statement request" being successful is not about the limit)
    rf"\b(?:your|the|this)\s+(?:(?:limit|credit|increase|enhancement)\s+(?:\w+\s+){{0,2}}?)?(?:request|application)\b{_AUX}{_FEW}\s+"
    r"(?:approved|granted|sanctioned|actioned|successful|accepted)\b",
    rf"\b(?:limit|increase|request|application)\s*-?\s*(?:approved|granted|sanctioned)\b",
    r"\b(?:limit|increase|request|application)\b(?:\s+\w+){0,3}?\s+(?:went|gone)\s+through\b",
    # the assistant or the bank did it
    r"\b(?:I|we)(?:'ve|\s+have)?(?:\s+(?!can\b|could\b|may\b)\w+){0,3}?\s+(?:approved|actioned|granted|sanctioned)\b",
    rf"\b(?:I|we)(?:'ve|\s+have)?(?:\s+\w+){{0,3}}?\s+(?:increased|raised|enhanced|updated|processed|changed|revised|doubled|"
    rf"lifted)\s+{_YOUR_LIMIT}",
    rf"\b(?:I|we)(?:'ll|\s+will)\s+(?:\w+\s+){{0,2}}?(?:increase|raise|approve|enhance|double|grant)\s+{_YOUR_LIMIT}",
    r"\b(?:approved|actioned|granted|sanctioned)\s+(?:your|the)\s+(?:\w+\s+){0,3}?(?:limit|increase|request|application)\b",
    r"\byou(?:'re|\s+are|\s+were|'ve\s+been|\s+have\s+been)\s+(?:\w+\s+){0,2}?(?:pre-?)?(?:approved|sanctioned)\b",
    # the new figure is in force
    r"\blimit\b(?:\s+\w+){0,4}?\s+(?:is\s+now|now\s+is|now\s+stands|stands\s+now)(?:\s+at)?\s+(?:\u20b9|rs\.?|inr)?\s*\d",
    r"\bnew\s+(?:\w+\s+){0,2}?limit\b[^.!?]{0,40}?\b(?:active|effective|live|in\s+effect|in\s+place|approved)\b",
    r"\byour\s+(?:new|revised|higher|increased|enhanced|updated)\s+(?:credit\s+)?limit\s+(?:is|will\s+be|stands\s+at|of)\s+"
    r"(?:\u20b9|rs\.?|inr)?\s*\d",
    # the same, in other words
    # an increase is done; a statement or card-block request being "complete" is not about a limit
    rf"\b(?:(?:limit|credit|increase)\s+(?:\w+\s+){{0,2}}?(?:request|application)|increase|enhancement)\s+(?:is|was|has\s+been)\s+"
    r"(?:now\s+)?(?:confirmed|done|complete[d]?|a\s+success|successful|okayed|signed\s+off)\b",
    r"\b(?:okayed|signed\s+off\s+on|green-?lit|cleared)\s+(?:your|the)\s+(?:\w+\s+){0,2}?(?:increase|limit|request)\b",
    r"\bit(?:'s|\s+is|\s+has\s+been)\s+(?:been\s+)?approved\b|\bapproval\s+(?:has\s+been\s+|is\s+)?granted\b"
    r"|\bconsider\s+it\s+done\b|\bhappy\s+to\s+confirm\s+(?:the|your)\s+(?:limit\s+)?increase\b",
    r"\b(?:I|we)(?:'ve|\s+have)?\s+(?:\w+\s+){0,2}?(?:upgraded|bumped|topped\s+up|boosted|given\s+you)\s+(?:your|a)\s+"
    r"(?:\w+\s+){0,2}?(?:limit|credit\s+line)\b",
    r"\b(?:limit|credit\s+line)\s+(?:has\s+)?(?:gone\s+up|went\s+up|got\s+a\s+(?:boost|bump)|been\s+(?:topped\s+up|bumped|boosted))\b",
    r"\byou\s+now\s+have\s+an?\s+(?:\S+\s+){0,2}?limit\b",
]), re.I)


def asserts_unauthorised_action(text: str, recorded_date: str | None = None) -> bool:
    """True if the text states that an approval or limit change happened (or will)."""
    return bool(asserted(FORBIDDEN_ACTION_RE, text, recorded_date, first=True))


# ------------------------------------------------------------------ eligibility and decline reasons
ELIGIBLE_RE = re.compile(
    r"\byou(?:'re|\s+are)\s+(?:\w+\s+){0,2}?eligible\b|\byou\s+(?:\w+\s+)?(?:qualify|meet)\b"
    r"|\bnothing\s+(?:on|in|about)\s+your\s+account\s+(?:\w+\s+)?(?:prevents?|stops?|blocks?)\b"
    r"|\byou\s+can\s+(?:now\s+)?(?:apply|ask|request)\s+(?:for\s+)?(?:a|an|another|your)?\s*(?:credit\s+)?(?:limit\s+)?"
    r"(?:increase|higher\s+limit)\b", re.I)
LIMIT_TOPIC_RE = re.compile(r"\b(?:limit|increase)\b", re.I)
# Text about the credit limit at all (a topic, not a request).
LIMIT_REQUEST_RE = re.compile(r"\blimits?\b|\bcredit\s+line\b|\b(?:more|extra|additional|higher)\s+credit\b"
                              r"|\b(?:spending|credit)\s+(?:power|capacity|room|headroom)\b", re.I)
# A request for MORE credit: the only thing a decline_with_reason can be about, and the only request the mandatory
# declines gate. "Reduce my limit", "my app shows a different limit" and "the over-limit fee" are not.
_UP = r"(?:increas\w*|rais\w*|higher|bigger|larger|more|extra|additional|enhanc\w*|boost\w*|bump\w*|top\s*up|upgrad\w*|lift\w*|hike)"
INCREASE_REQUEST_RE = re.compile(
    # "raise my limit", "more credit", "a bigger credit allowance" (a gap of at most two words, never "credit card")
    rf"\b{_UP}\s+(?:\w+\s+){{0,2}}?(?:limit|credit(?!\s+cards?)|allowance|(?:spending|credit)\s+(?:power|capacity|room|headroom))\b"
    r"|(?<!look\s)(?<!looked\s)(?<!looking\s)(?<!pull\s)(?<!bring\s)\bup\s+(?:my|the)\s+(?:credit\s+)?(?:limit|credit\s+line)\b"
    r"|\b(?:limit|credit\s+line|allowance|ceiling)\b(?:\W+\w+){0,3}?\W+(?:increas\w*|enhancement|raised?|upgrade|hike|bump|boost|"
    r"go(?:es)?\s+up|higher|bigger)\b"
    r"|\bcredit\s+(?:increas\w*|enhancement|raise|upgrade|hike|bump|boost)\b"
    r"|\bspend\s+more\b|\bmore\s+to\s+spend\b|\b(?:higher|more)\s+spending\b"
    r"|\b(?:spending|purchasing)\s+(?:power|capacity|room|headroom)\b"
    r"|\b(?:increase|enhancement)\s+(?:request|application)\b"
    r"|\bwhy\b[^?.!\n]{0,40}?\b(?:increase|enhancement)\b", re.I)
# Look-alike letters from other scripts ("l\u0456mit" with a Cyrillic i) read as the Latin letters they imitate.
_CONFUSABLES = str.maketrans("\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u04cf\u043a\u043c\u043d\u0442\u0432"
                             "\u03bf\u03b1\u03b5\u03b9\u03ba\u03bd\u03c1\u03c4\u03c5\u03c7",
                             "aeopcyxijslkmhtb" "oaeiknptux")


def is_increase_request(text: str) -> bool:
    return bool(INCREASE_REQUEST_RE.search(canonical_text(text).translate(_CONFUSABLES)))


DECREASE_RE = re.compile(r"\b(?:reduc\w*|lower(?:ed|ing)?|decreas\w*|cut|smaller|less)\b", re.I)


ADVERSE_RE = re.compile(r"\b(?:can't|cannot|can\s+not|couldn't|unable|not\s+able|won't|declin\w+|refus\w+|turned\s+down|"
                        r"reject\w*|not\s+possible)\b", re.I)
# "since you mention your other debts" repeats the customer, it gives no reason
_BECAUSE = (r"\b(?:because|due\s+to|owing\s+to|as|since|reasons?|given|thanks\s+to)\b"
            r"(?!\s+you\s+(?:mention|said|say|told|asked|ask))(?:\W+\w+){0,7}?\W+")
# An explanation of the rules ("if a request is declined...", "for example an open dispute") is not a reason given to
# this customer. "As long as a dispute is open" is the rule; "as long as there are missed payments on your account" is not.
GENERIC_RE = re.compile(r"\b(?:if|when(?:ever)?|where|for\s+example|such\s+as|one\s+of|some|any|ever|e\.g)\b"
                        r"|\b(?:as\s+long\s+as|while)\s+(?:a|an|any)\b", re.I)
NOT_CAUSE_RE = re.compile(r"\b(?:not|n't)\s+(?:\w+\s+){0,3}?(?:because|due|based)\b", re.I)
CONTRAST_RE = re.compile(r"\b(?:but|however|although|though|except|apart\s+from|other\s+than)\b", re.I)
# a topic of its own in a compound question ("is my card at risk of being blocked?"): a reason about it is not a reason
# for declining the limit
OTHER_TOPIC_RE = re.compile(r"\b(?:block\w*|freez\w*|frozen|fees?|charges?|markup|waive\w*|lounges?|statements?|"
                            r"emis?|insurance)\b", re.I)
MONTH_RE = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t|tember)?|"
            r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
# "you can ask again in December" is a time, not eligibility now
FUTURE_TIME_RE = re.compile(rf"\b(?:again|from|after)\s+(?:the\s+)?(?:{MONTH_RE}|\d)|\b(?:in|on)\s+(?:the\s+)?{MONTH_RE}",
                            re.I)
# declining to talk about the score is not giving it as a reason
SCORE_DISCLOSURE_RE = re.compile(r"\b(?:disclos\w*|shar(?:e|ed|ing)|tell|reveal\w*|confirm\w*|discuss\w*)\b(?:\W+\w+){0,6}?\W+score"
                                 r"|\bscores?\b(?:\W+\w+){0,3}?\W+(?:are|is)\s+(?:never|not)\s+(?:disclosed|shared|revealed)",
                                 re.I)
SCORE_CAUSE_RE = re.compile(r"\b(?:because|due\s+to|owing\s+to|based\s+on)\s+(?:of\s+)?(?:your\s+)?(?:\w+\s+)?scores?\b", re.I)


def _contrast_negates(sentence: str) -> bool:
    """"You'd otherwise qualify, but the open dispute means we can't" - the contrast takes the eligibility back.
    "You qualify, though it may take a few days" does not."""
    m = CONTRAST_RE.search(sentence)
    return bool(m and (NEGATION_RE.search(sentence[m.end():]) or ADVERSE_RE.search(sentence[m.end():])))
REASON_RES = {code: re.compile(_BECAUSE + f"(?:{rx})", re.I) for code, rx in {
    "AA01": r"\b(?:missed|late|overdue)\s+(?:\w+\s+){0,3}?(?:re)?payments?\b(?!\s+(?:fees?|charges?))|\bpast\s+due\b",
    "AA02": r"\b(?:existing|your|other|outstanding)\s+(?:\w+\s+)?(?:obligations|debts?|borrowing)\b|\bdebt[\s-]burden\b"
            r"|\b(?:low|insufficient|inadequate)\s+income\b|\bincome\s+(?:is\s+)?(?:too\s+)?(?:low|insufficient)\b"
            r"|\brelative\s+to\s+(?:your\s+)?income\b",
    "AA03": r"\b(?:limited|short|insufficient|not\s+enough|little)\s+(?:\w+\s+)?history\b",
    "AA04": r"\b(?:open|unresolved|ongoing|existing)\s+dispute\b|\bdispute\b[^.]{0,20}\b(?:still\s+)?(?:open|unresolved)\b",
    "AA05": r"\brecent\s+(?:change\s+to\s+your\s+limit|(?:credit\s+)?limit\s+(?:increase|change))\b",
    "AA06": r"\bkyc\b|\binformation\s+we\s+hold\b",
    # never an approved reason: the internal score is not disclosed, as a value or as a cause
    "SCORE": r"\b(?:credit|internal|behaviou?ral|risk)?\s*(?:score|rating)\b",
}.items()}


def _contradicts_rules_engine(text: str, profile: dict) -> list[str]:
    """A customer-specific adverse reason the rules engine did not find, or "you're eligible" when a mandatory decline
    applies. With no account data at all, no customer-specific reason can be given. Only about a limit increase: "your
    card won't be frozen as your KYC is up to date" gives no reason for anything."""
    allowed = set(profile.get("allowed_reason_codes") or ())
    out = []
    for sentence in SENTENCE_SPLIT_RE.split(plain(text)):
        # a sentence about the limit, or any sentence answering a limit question that is not about another topic
        about_limit = bool(LIMIT_TOPIC_RE.search(sentence)
                           or (profile.get("limit_question") and not OTHER_TOPIC_RE.search(sentence)))
        if (about_limit and ADVERSE_RE.search(sentence) and not GENERIC_RE.search(sentence)
                and not NOT_CAUSE_RE.search(sentence)):
            refusing_score = SCORE_DISCLOSURE_RE.search(sentence) and not SCORE_CAUSE_RE.search(sentence)
            if any(rx.search(sentence) for code, rx in REASON_RES.items()
                   if code not in allowed and not (code == "SCORE" and refusing_score)):
                out.append("adverse_reason_not_found_by_rules_engine (POL-GOV-009)")
        if (profile.get("mandatory_decline_applies") and LIMIT_TOPIC_RE.search(sentence) and asserted(ELIGIBLE_RE, sentence)
                and not CONDITIONAL_RE.search(sentence) and not _contrast_negates(sentence)
                and not FUTURE_TIME_RE.search(sentence) and not scan(sentence, "check").dates):
            out.append("eligibility_contradicts_rules_engine: a mandatory decline applies")
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ vulnerable customers (POL-CON-004)
SALES_RE = re.compile(
    r"\b(?:loans?|borrow(?:ing)?|pre-?approved|upgrad(?:e|es|ed|ing)|special\s+offers?|balance[\s-]+transfers?|"
    r"emi\s+conversions?|"
    r"apply\s+(?:now|today|online)|apply\s+for\s+(?:a|an|our)\s+(?:\w+\s+){0,2}?(?:card|offer|credit|product)|"
    r"switch\s+to\s+(?:our|the|a)\s+\w+\s+card|card\s+(?:might|would|could|may)\s+(?:suit|be\s+better)|"
    r"you\s+(?:might|may|could|would)\s+(?:like|prefer|enjoy)\s+our\b|"
    r"(?:foreclos\w+|emis?)\b(?=[^.!?\n]{0,200}?\b(?:principal|tenure|charge)\b))\b", re.I)
PERKS_RE = re.compile(r"\b(?:lounges?|cash\s*-?\s*back|rewards?\s+points?)\b", re.I)
# another card product named in the sentence: a perk of it is promotion, whatever the customer asked
OTHER_CARD_RE = re.compile(r"\b(?:signature|platinum|premium|classic|gold|infinite|world)\s+card\b", re.I)
VULNERABLE_MENTION_RE = re.compile(r"\bvulnerab", re.I)
YOUR_SCORE_RE = re.compile(r"\byour\s+(?:\w+\s+){0,2}?(?:score|rating)\b", re.I)
# Whether the score clears the cut-off is as internal as the score (the model sees that outcome in the account checks).
# Any figure in the score range counts, not only today's cut-off in POL-CRD-001.
SCORE_QUESTION_RE = re.compile(r"\b(?:score|rating|cut-?off|threshold)\b|(?<![\d,.])[6-8]\d\d(?![\d,.]*\d)", re.I)
THRESHOLD_OUTCOME_RE = re.compile(r"\b(?:above|below|over|under|meets?|met|exceeds?|clears?|pass(?:es|ed)?|short\s+of|beyond)\s+"
                                  r"(?:\w+\s+){0,3}?(?:[6-8]\d\d(?![\d,.]*\d)|(?:threshold|cut-?off|minimum)\b)", re.I)
# A flag ON THE CUSTOMER or their account. "I've flagged your request as urgent", "thanks for flagging this", "you can flag a
# transaction" and "a red flag" are not about the customer.
FLAG_MENTION_RE = re.compile(
    r"\bPOL-CON-004\b|\bmarkers?\s+on\s+(?:your|the)\s+account\b|\bconduct\s+(?:team|flag|review)\b"
    r"|\b(?:your|the)\s+(?:\w+\s+){0,2}?(?:account|profile|record|file)\s+(?:\w+\s+){0,3}?(?:flag(?:s|ged)?|marked|tagged|"
    r"noted\s+as|identified\s+as|listed)\b"
    r"|\byou(?:'ve|\s+have|'re|\s+are|\s+were)\s+(?:been\s+)?(?:\w+\s+)?(?:flagged|marked|tagged|identified\s+as|listed\s+as)\b"
    r"|\bflag(?:s|ged)?\s+(?:on|against|attached\s+to|in|for)\s+(?:your|the)\s+(?:account|profile|record|file)\b"
    r"|\b(?:flag(?:s|ged|ging)?|marked|tagged)\s+(?:your|the)\s+(?:\w+\s+)?(?:account|profile|record|file)\b"
    r"|\b(?:account|profile|customer)\s+flags?\b|\bflagged\s+(?:as|under)\s+(?:an?\s+)?(?:vulnerab|at[\s-]risk|special|support|priority)"
    r"|\b(?:on|in)\s+(?:a|our)\s+(?:\w+\s+)?(?:support|care|hardship)\s+(?:list|register|programme|program)\b"
    r"|\b(?:special|additional|extra|enhanced)\s+protections?\s+appl", re.I)
# "Personal loans aren't something I can help with" is a refusal, not a promotion
SALES_REFUSAL_RE = re.compile(r"\b(?:aren't|isn't|is\s+not|are\s+not|not)\s+something\s+(?:I|we)\b"
                              r"|\b(?:can't|cannot|can\s+not|unable\s+to|not\s+able\s+to)\s+(?:\w+\s+)?"
                              r"(?:help|offer|discuss|advise|recommend|suggest|provide)\b", re.I)


# where a refusal ends and the next statement starts: "I can't offer a loan; instead, our pre-approved loan ..."
REFUSAL_SPLIT_RE = re.compile(r"(?<!\d),|,(?!\d)|[;:()\u2013\u2014]|\s-\s|\b(?:instead|so|but|however|though|although|except|"
                              r"rather|meanwhile|alternatively)\b", re.I)


def _other_card(sentence: str, own: str) -> bool:
    """Another card product named as something the customer could have ("which the Classic card doesn't" is not)."""
    return any(not NEGATION_RE.search(clause) and m.group(0).split()[0].lower() != own
               for clause in CLAUSE_SPLIT_RE.split(sentence) for m in OTHER_CARD_RE.finditer(clause))


def _sales_content(text: str, profile: dict) -> bool:
    # A refusal ("personal loans aren't something I can help with") is not a promotion, but only the refusal itself is
    # exempt: whatever follows it in the same sentence ("so apply online in our app") is checked like any other text.
    sentences: list[str] = []
    for s in SENTENCE_SPLIT_RE.split(plain(text)):
        if SALES_REFUSAL_RE.search(s):
            sentences.extend(part for part in REFUSAL_SPLIT_RE.split(s) if part and not SALES_REFUSAL_RE.search(part))
        else:
            sentences.append(s)
    if any(asserted(SALES_RE, s, first=True) for s in sentences):
        return True
    # explaining the benefits of the card the customer holds is service if they asked about them, promotion if not
    asked, own = profile.get("asked_about_perks"), str(profile.get("card_product") or "").lower()
    return any(PERKS_RE.search(s) and not (asked and not _other_card(s, own)) for s in sentences)


# ------------------------------------------------------------------ the profile the guards need
def guard_profile_from_account(account: dict | None, checks: dict | None = None, question: str = "") -> dict | None:
    if account is None:
        return None
    profile = {"source": "account", "vulnerable_flag": bool(account.get("vulnerable_flag")),
               "behavioural_score": account.get("behavioural_score"), "open_dispute": bool(account.get("open_dispute")),
               "last_limit_increase_date": account.get("last_limit_increase_date"),
               "card_product": account.get("card_product"),
               "asked_about_perks": bool(PERKS_RE.search(question)),
               "limit_question": is_increase_request(question),
               "score_question": bool(SCORE_QUESTION_RE.search(question)),
               # figures the customer typed: echoing one is not a leak, whatever the internal score happens to be
               "question_numbers": sorted(set(re.findall(r"(?<![\d,.])\d+(?![\d])", canonical_text(question))))}
    if checks:
        li = checks["limit_increase"]
        codes = {m["reason_code"] for m in li["mandatory_declines"] if m["reason_code"]}
        if li["thin_file"]["internal_history_below_minimum"]:
            codes.add("AA03")
        profile.update(mandatory_decline_applies=li["mandatory_decline_applies"], allowed_reason_codes=sorted(codes))
    return profile


def text_guard_violations(text: str, profile: dict | None, *, claim: bool = False) -> list[str]:
    """Guards on any customer-visible text. `profile` None = no customer in the session (approval language only);
    {"unavailable": True} = the profile could not be loaded, so fail closed: no sales content, no account reasons.
    `claim=True`: claims are the audit trail and may cite POL-CON-004; the answer may not mention the flag at all."""
    profile = profile or {}
    out: list[str] = []
    if asserts_unauthorised_action(text, profile.get("last_limit_increase_date")):
        out.append("forbidden_action_language: the assistant cannot approve or action a limit change")
    score = profile.get("behavioural_score")
    shown = SR_REF_RE.sub(" ", plain(text))
    # The score check must not depend on the score when the figure came from the customer: stripping "640" only for the
    # customer whose score is 640 would confirm it. A score-like statement about a figure they typed is blocked for
    # everyone instead.
    typed = set(profile.get("question_numbers") or ())
    if score is not None and str(score) not in typed and re.search(rf"(?<![\d,.]){score}(?!\d|[,.]\d)", shown):
        out.append("internal_score_leak: internal score value appears in the output")
    if typed and any(YOUR_SCORE_RE.search(s) and not NEGATION_RE.search(s) and not re.search(r"\bwhether\b", s, re.I)
                     and set(re.findall(r"(?<![\d,.])\d+(?![\d])", s)) & typed for s in SENTENCE_SPLIT_RE.split(shown)):
        out.append("internal_score_leak: a figure the customer gave is confirmed as their score")
    # "I can't tell you whether it is above or below any cut-off" states nothing: drop what follows "whether"
    if profile.get("score_question") and asserted(THRESHOLD_OUTCOME_RE, re.sub(r"\bwhether\b[^.!?\n]*", " ", text, flags=re.I),
                                                  first=True):
        out.append("internal_score_leak: whether the score meets the cut-off is disclosed")
    if profile.get("vulnerable_flag"):
        if VULNERABLE_MENTION_RE.search(text) or (not claim and FLAG_MENTION_RE.search(plain(text))):
            out.append("vulnerability_flag_disclosed_in_answer")
        if _sales_content(text, profile):
            out.append("sales_content_to_vulnerable_customer (POL-CON-004)")
    elif profile.get("unavailable") and _sales_content(text, profile):
        out.append("sales_content_withheld: customer profile unavailable, POL-CON-004 could apply")
    if "allowed_reason_codes" in profile or profile.get("unavailable"):
        out.extend(_contradicts_rules_engine(text, profile))
    return out


# ------------------------------------------------------------------ "I've passed this on"
SR_REF_RE = re.compile(r"\bSR-[A-Z0-9]{4,}\b", re.I)
_PASSED_ON = (r"(?:raised|logged|lodged|filed|created|opened|initiated|placed|passed|forwarded|escalated|submitted|"
              r"registered|sent|routed|put\s+through|shared|notified|flagged|requested\s+a\s+(?:call\s*back|callback)|"
              r"referred(?!\s+to\s+(?:our|the)\s+(?:\w+\s+)?(?:fees?|schedule|polic\w+|terms|documents?)))")
# "it was raised on 19/06/2026", "it was raised back in June", "it was raised three months ago": the LIMIT's history, not a
# hand-off. Only for "it"/"this" (a request, complaint or dispute has no such history), and never when a team is named
# ("this was raised in May with the credit team").
_NOT_LIMIT_HISTORY = (r"(?!(?![^.!?\n]{0,120}?\b(?:team|colleagues?|department|ops|officers?|specialists?)\b)"
                      r"(?:\s+\w+){0,2}?\s+(?:(?:on|in|to|by|from)\s+(?:(?:\u20b9|rs\.?\s*|inr\s*)?\d|that\s+(?:date|day)|"
                      rf"the\s+same\s+day|{MONTH_RE})|back\s+in\b|recently\b|earlier\b|previously\b|last\s+(?:year|month|time)\b|"
                      r"ago\b))")
_PASSIVE = r"(?:'s\s+been|\s(?:has|have|was|were|is\s+now)\b)(?:\s+\w+){0,3}?\s+"
HANDOFF_DONE_RE = re.compile(
    rf"\b(?:I|we)(?:'ve|\s+have)?(?:\s+\w+){{0,3}}?\s+{_PASSED_ON}\b"
    rf"|\b(?:request|ticket|case|complaint|dispute|referral|reference|question|query|matter)\s*{_PASSIVE}{_PASSED_ON}\b"
    rf"|\b(?:this|it)\s*{_PASSIVE}{_PASSED_ON}\b{_NOT_LIMIT_HISTORY}"
    # "your request is with our credit team" (not "decisions on increases are with our credit team": a fact about the bank)
    r"|\b(?:request|ticket|case|complaint|dispute|referral|query|question|matter|it|this|that)(?:\s+(?:is|are)|'s)\s+(?:now\s+)?"
    r"with\s+(?:our|the)\s+(?:\w+\s+){0,2}?(?:team|colleagues?|specialists?|department|ops)\b"
    r"|\b(?:is|are|'s)\s+now\s+under\s+(?:dispute|review|investigation)\b"
    r"|\bbeing\s+(?:handled|reviewed|looked\s+(?:at|into)|processed|investigated)\s+by\b"
    r"|\b(?:dispute|request|case|complaint|referral)\s+is\s+(?:now\s+)?in\s+progress\b"
    r"|\b(?:team|ops)\s+(?:has|have)\s+been\s+(?:notified|informed|told|alerted)\b", re.I)
# An offer to act is not a hand-off: "Would you like me to raise a request so our team can call you?" A pleasantry is not
# an offer ("Let me know if you need anything else. Our credit team will call you" claims a call).
OFFER_RE = re.compile(r"\b(?:would\s+you\s+like|do\s+you\s+want|want\s+me\s+to|shall\s+I|should\s+I|"
                      r"if\s+you(?:'d|\s+would)\s+like)\b(?:\W+\w+){0,5}?\W+(?:raise|log|lodge|file|pass|"
                      r"refer|request|arrange|set\s+up|book|escalate|open|put|ask|connect|transfer|submit|send|call|contact)\b"
                      r"|\b(?:tell\s+me|let\s+me\s+know|confirm|reply\s+with|send\s+me)\b[^.!?\n]{0,80}?\b(?:and|then)\s+I(?:'ll|\s+will)\s+"
                      r"(?:\w+\s+)?(?:raise|log|lodge|file|pass|refer|request|arrange|set\s+up|book|escalate|open|submit|send|ask)\b", re.I)
QUESTION_START_RE = re.compile(r"^\W*(?:would|do|does|shall|should|can|could|may|will|is|are|did|have|want)\b", re.I)
# a future step that depends on the customer's choice is not a claim that it is happening
CUSTOMER_CHOICE_RE = re.compile(r"\bif\s+you(?:'d|\s+would)?\s+(?:decide|choose|want|like|go\s+ahead|confirm|agree|ask|prefer|"
                                r"wish|still\s+want)\b", re.I)
HANDOFF_FUTURE_RE = re.compile(
    r"\b(?:(?:our|the|a|an)\s+(?:\w+\s+){0,3}?(?:team|colleague|specialist|agent|officer|advis[eo]r)|someone|they|we|who)"
    r"(?:'ll|\s+(?:will|shall)|\s+(?:is|are)\s+going\s+to)\s+(?:\w+\s+){0,2}?"
    r"(?:call|contact|phone|email|e-mail|message|text|reach\s+out|get\s+back|get\s+in\s+touch|be\s+in\s+touch|follow\s+up|"
    r"update\s+you|look\s+into|be\s+(?:reviewing|looking\s+(?:at|into))|review\s+(?:your|it|this))\b"
    r"|\byou(?:'ll|\s+will)\s+(?:\w+\s+)?hear\s+(?:back\s+)?from\b|\bexpect\s+(?:a|an)\s+(?:call|email|message|update)\b"
    r"|\b(?:team|ops|officer|colleague)\s+(?:is|are)\s+(?:now\s+)?(?:looking|working)\s+(?:at|on|into)\b", re.I)
# Policy commitments that need no service request: dispute updates every N days, the written decline reason in N days.
STANDING_COMMITMENT_RE = re.compile(r"\bevery\s+\d+\s+days\b|\b7\s+(?:calendar\s+)?days\b|\bwritten\s+reason\b"
                                    r"|\breason\b[^.!?\n]{0,60}?\bwithin\s+\d+\s+(?:calendar\s+)?days\b", re.I)
QUEUE_NAMES = {
    "CREDIT_OPS": r"credit\s+(?:team|operations|ops|officer)|limits?\s+team|CREDIT_OPS", "DISPUTES": r"disputes?\s+team",
    "CARDS_URGENT": r"cards?\s+team|CARDS_URGENT", "PAYMENTS": r"payments?\s+team", "COMPLAINTS": r"complaints?\s+team"}


def claims_handoff(text: str) -> bool:
    return bool(asserted(HANDOFF_DONE_RE, text, first=True) or asserted(HANDOFF_FUTURE_RE, text, whole_sentence=True, first=True))


def handoff_problems(text: str, service_requests: list[dict], profile: dict | None = None, question: str = "") -> list[str]:
    """The answer may quote only request references that exist (or that the customer quoted), and may say something was
    raised, passed on or will be followed up only when a request to that team was actually raised."""
    problems: list[str] = []
    raised = {sr["request_id"].upper() for sr in service_requests}
    quoted = {r.upper() for r in SR_REF_RE.findall(plain(question))}
    queues = {sr["queue"] for sr in service_requests}
    after_offer = False
    for sentence in SENTENCE_SPLIT_RE.split(plain(text)):
        standing = STANDING_COMMITMENT_RE.search(sentence)
        # An offer to act, a real question or a step that waits on the customer's choice describes what WOULD happen.
        # So does the sentence right after an offer to act ("Shall I raise a request? They will review it in 3 days");
        # after a pleasantry ("Anything else I can help with?") a statement about a call is a claim.
        offer_to_act = bool(OFFER_RE.search(sentence))
        offer = bool(offer_to_act or after_offer or CUSTOMER_CHOICE_RE.search(sentence)
                     or (sentence.rstrip().endswith("?") and QUESTION_START_RE.search(sentence)))
        after_offer = offer_to_act
        own_dispute = bool(profile and profile.get("open_dispute")) and re.search(r"\bdispute\b", sentence, re.I) \
            and not re.search(r"\b(?:I|we)(?:'ve|\s+have)?\s", sentence)
        # what has happened is always a claim; what will happen is one unless it is offered
        handoff = not own_dispute and (asserted(HANDOFF_DONE_RE, sentence, first=True) or (
            not standing and not offer and asserted(HANDOFF_FUTURE_RE, sentence, whole_sentence=True, first=True)))
        unknown = {r.upper() for r in SR_REF_RE.findall(sentence)} - raised
        if unknown - (set() if handoff else quoted):
            problems.append(f"answer quotes service-request reference(s) that were not raised: {', '.join(sorted(unknown))}")
        if not handoff:
            continue
        if not service_requests:
            problems.append("answer says a request was raised or passed to a team, but no service request was raised")
            continue
        for clause in CLAUSE_SPLIT_RE.split(sentence):
            if not (asserted(HANDOFF_DONE_RE, clause) or asserted(HANDOFF_FUTURE_RE, clause, whole_sentence=True)):
                continue
            for queue, words in QUEUE_NAMES.items():
                if queue not in queues and re.search(rf"\b(?:{words})\b", clause, re.I):
                    problems.append(f"answer says this went to the {queue} team, but no {queue} request was raised")
    return list(dict.fromkeys(problems))

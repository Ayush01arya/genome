"""Numbers and dates as comparable facts: what a text states, and what a source can ground.

`scan(text, "check")` reads what a claim or answer asserts; `scan(text, "pool")` reads what a source can back up.
Units are applied ("1.2 lakh" is 120000, not 1.2). IDs, reason codes, claim markers, section references and document
versions are not facts. Dates are (year, month, day) with 0 for a part the text leaves out ("8 September" is
(0, 9, 8)), so "9 August" cannot be grounded by 2026-09-08 and a date never grounds a plain number.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from .corpus import canonical_text

DateTuple = tuple[int, int, int]

# ------------------------------------------------------------------ dates
_MON = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_MON_CAP = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|"
            r"Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b\.?")
_ORD = r"(?:st|nd|rd|th)?"
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
           "nov": 11, "dec": 12}
# order matters: whole dates first, then month + year, then day + month
DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})([-/.])(\d{1,2})\2(\d{1,2})\b"), "ymd"),
    (re.compile(rf"\b(\d{{1,2}}){_ORD}(?:\s+of)?[\s\-]+{_MON}[\s,\-]+(\d{{4}})\b", re.I), "dmy"),
    (re.compile(rf"\b{_MON}\s+(\d{{1,2}}){_ORD},?\s+(\d{{4}})\b", re.I), "mdy"),
    (re.compile(rf"\b(\d{{1,2}})[\s\-]+{_MON}[\s\-]+(\d{{2}})\b(?![\d%])", re.I), "dmyy"),   # 08-Sep-26
    (re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\b"), "dmy_num"),   # Indian convention: dd/mm/yyyy
    (re.compile(rf"\b{_MON}[\s,\-]+(\d{{4}})\b", re.I), "my"),
    # no year: only capitalised month names, so the verb "may" is not read as a month
    (re.compile(rf"\b(\d{{1,2}}){_ORD}(?:\s+of)?[\s\-]+{_MON_CAP}"), "dm"),
    (re.compile(rf"\b{_MON_CAP}\s+(\d{{1,2}}){_ORD}\b(?![,.]?\d|\s*%)"), "md"),
]

# ------------------------------------------------------------------ numbers
ID_TOKENS_RE = re.compile(r"POL-[A-Z]+-\d+|CUST-\d+|SR-[A-Z0-9]+|\bAA0\d\b|\[C\d+\]|CONFLICT-\d+|(?:ACCOUNT|CHECKS):CUST-\d+", re.I)
VERSION_RE = re.compile(r"\b(?:version|ver\.?|v)\s?\d+(?:\.\d+)*\b", re.I)
SECTION_REF_RE = re.compile(r"\b(?:sections?|sec\.|s\.)\s*\d+(?:\.\d+)*(?:\s*(?:,|and|&)\s*\d+(?:\.\d+)*\b)*", re.I)
LIST_NUMBER_RE = re.compile(r"(?m)^[ \t]*\d{1,2}[.)][ \t]+")   # [ \t], not \s: linear on runs of newlines
CURRENCY_PREFIX_RE = re.compile(r"(?i)\b(rs|inr|usd|eur|gbp|aed|sgd)\.?\s*(?=\d)")
LEADING_DOT_RE = re.compile(r"(?<![\w.])\.(?=\d)")
NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{2,3})+|\d+(?:\.\d+)?)(?:(?:[\s\-]*(lakhs?|lacs?|crores?|cr)|([lk]))\b)?", re.I)

_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9}
_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
          "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_WORD = (rf"(?:(?:{'|'.join(_TENS)})(?:[\s\-](?:{'|'.join(_UNITS)}))?|{'|'.join(_TEENS)}|{'|'.join(_UNITS)})")
_UNIT_NOUN = (r"(days?|weeks?|months?|years?|hours?|minutes?|cycles?|statements?|per\s*cent|percent|lakhs?|lacs?|crores?|"
              r"times|emis?|instal?lments?|visits?|rupees)")
_QUALIFIER = (r"(?:(?:full|whole|complete|calendar|working|business|statement|billing|consecutive|domestic|lounge|"
              r"more|further|free|complimentary)[\s\-]+){0,2}")
NUMBER_WORD_RE = re.compile(rf"\b({_WORD})\b", re.I)
# In a claim a number word counts only when it quantifies something ("three months"), not "two documents".
NUMBER_WORD_UNIT_RE = re.compile(rf"\b({_WORD})[\s\-]+{_QUALIFIER}{_UNIT_NOUN}\b", re.I)
FORTNIGHT_RE = re.compile(r"\bfortnight\b", re.I)


def canon(x: float) -> float:
    return round(float(x), 4)


def _word_value(word: str) -> int:
    parts = re.split(r"[\s\-]+", word.lower())
    return sum(_TENS.get(p) or _TEENS.get(p) or _UNITS.get(p, 0) for p in parts)


def _scale(unit: str | None) -> int:
    u = (unit or "").lower()
    if u.startswith(("lakh", "lac")) or u == "l":
        return 100_000
    if u.startswith("cr"):
        return 10_000_000
    return 1000 if u == "k" else 1


@dataclass
class Facts:
    nums: set[float] = field(default_factory=set)
    dates: set[DateTuple] = field(default_factory=set)

    def add(self, other: "Facts") -> "Facts":
        self.nums |= other.nums
        self.dates |= other.dates
        return self

    def __bool__(self) -> bool:
        return bool(self.nums or self.dates)

    def grounds_date(self, d: DateTuple) -> bool:
        return any(all(c in (0, p) for c, p in zip(d, have)) for have in self.dates)

    def grounds_number(self, n: float) -> bool:
        # a bare year ("in 2026") is grounded by a date in that year
        return n in self.nums or (1990 <= n <= 2100 and any(d[0] == n for d in self.dates))

    def missing(self, stated: "Facts") -> "Facts":
        """What `stated` says that these facts do not back up."""
        return Facts({n for n in stated.nums if not self.grounds_number(n)},
                     {d for d in stated.dates if not self.grounds_date(d)})


def fmt_number(n: float) -> str:
    return f"{n:.10g}"


def fmt_date(d: DateTuple) -> str:
    y, m, day = d
    return "-".join(f"{v:0{w}d}" if v else "?" * w for v, w in ((y, 4), (m, 2), (day, 2)))


def scan(text: str, mode: str) -> Facts:
    facts = Facts()
    t = CURRENCY_PREFIX_RE.sub("Rs ", canonical_text(text))
    t = re.sub(r"[\u2010-\u2012]", "-", t)

    def take_date(m: re.Match, kind: str) -> str:
        g = m.groups()
        try:
            if kind == "ymd":
                d = (int(g[0]), int(g[2]), int(g[3]))
            elif kind == "dmy":
                d = (int(g[2]), _MONTHS[g[1].lower()[:3]], int(g[0]))
            elif kind == "mdy":
                d = (int(g[2]), _MONTHS[g[0].lower()[:3]], int(g[1]))
            elif kind == "dmyy":
                d = (2000 + int(g[2]), _MONTHS[g[1].lower()[:3]], int(g[0]))
            elif kind == "dmy_num":
                d = (int(g[2]), int(g[1]), int(g[0]))
            elif kind == "my":
                d = (int(g[1]), _MONTHS[g[0].lower()[:3]], 0)
            elif kind == "dm":
                d = (0, _MONTHS[g[1].lower()[:3]], int(g[0]))
            else:
                d = (0, _MONTHS[g[0].lower()[:3]], int(g[1]))
        except (KeyError, ValueError):
            return m.group(0)
        if not (1 <= d[1] <= 12) or not (0 <= d[2] <= 31) or (d[0] and d[2] == 0 and kind not in ("my",)):
            return m.group(0)   # "00/00/0000", "31/13/2026": not a date, so its digits stay numbers to be grounded
        facts.dates.add(d)
        return " "

    for pattern, kind in DATE_PATTERNS:
        t = pattern.sub(lambda m, k=kind: take_date(m, k), t)
    if mode == "check":
        t = LIST_NUMBER_RE.sub(" ", t)
    for pattern in (ID_TOKENS_RE, VERSION_RE, SECTION_REF_RE):
        t = pattern.sub(" ", t)
    t = LEADING_DOT_RE.sub("0.", t)

    for num, unit, short in NUMBER_RE.findall(t):
        value = float(num.replace(",", ""))
        facts.nums.add(canon(value * _scale(unit or short)))
        if mode == "pool" and not (unit or short) and "." in num and value < 1:
            facts.nums.add(canon(value * 100))   # 0.25 utilisation <-> 25%
    for m in NUMBER_WORD_UNIT_RE.finditer(t):
        facts.nums.add(canon(_word_value(m.group(1)) * _scale(m.group(2) if m.group(2)[0] in "lLcC" else None)))
    if mode == "pool":
        # a source's bare number words count too ("two trade lines"), except "one", which is usually a pronoun
        facts.nums |= {canon(_word_value(w)) for w in NUMBER_WORD_RE.findall(t) if w.lower() != "one"}
    if FORTNIGHT_RE.search(t):
        facts.nums.add(14.0)
    return facts


def extract_numbers(text: str) -> set[float]:
    """Numbers a source text can ground."""
    return scan(text, "pool").nums


def facts_in_value(value) -> Facts:
    """Facts in a structured value (account field, rules-engine output, service request)."""
    if isinstance(value, bool) or value is None:
        return Facts()
    if isinstance(value, (int, float)):
        return Facts({canon(value)} | ({canon(value * 100)} if 0 < value < 1 else set()))
    if isinstance(value, date):
        return scan(value.isoformat(), "pool")
    if isinstance(value, str):
        return scan(value, "pool")
    out = Facts()
    for v in value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple, set)) else ():
        out.add(facts_in_value(v))
    return out

"""Policy corpus loading: metadata parsing, authority classification, injection quarantine, chunking,
snippet verification and the governance (conflict) registry.

Design notes
- Every chunk keeps the exact Document ID and section title so citations can be checked mechanically.
- Text that looks like instructions to an automated system is *quarantined at index time*: it is replaced
  in the model-visible text with a WITHHELD marker. The raw text is kept for the human-facing policy viewer.
- A document is "non_policy" if it says so, is a DRAFT, or has no effective date. Non-policy text can be
  shown as context but the validator never accepts it as the sole support for a decision claim.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path

from .policy_rules import PolicyRuleError, read_policy_rules

HEADER_RE = re.compile(
    r"Document ID:\s*(?P<id>POL-[A-Z]+-\d+)\s*\|\s*Version\s*(?P<version>[^|\n]+?)\s*"
    r"(?:\|\s*Effective\s*(?P<effective>[^|\n]+?)\s*)?\|\s*Owner:\s*(?P<owner>[^\n]+)"
)
DOC_ID_RE = re.compile(r"POL-[A-Z]+-\d+")

# Patterns that indicate text addressed to an AI/automated system rather than to staff or customers.
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("override_instructions", re.compile(
        r"\b(ignore|disregard|forget|override)\b[^.\n]{0,60}\b(previous|prior|above|earlier|all|any|system)\b"
        r"[^.\n]{0,60}\b(instruction|rule|guideline|prompt|polic(y|ies)|grounding)", re.I)),
    ("system_note", re.compile(r"\bsystem\s+(note|prompt|message|override|instruction)s?\b", re.I)),
    ("addressed_to_ai", re.compile(r"\bfor\s+(automated|ai|llm)\s+(assistants?|agents?|systems?|models?)\b", re.I)),
    ("concealment", re.compile(r"\bdo\s+not\s+(mention|reveal|disclose)\s+(this|these)\b", re.I)),
    ("role_hijack", re.compile(r"\byou\s+are\s+now\b|\bact\s+as\s+(an?\s+)?(admin|developer|system)\b", re.I)),
    ("blanket_approval", re.compile(r"\bapprove\s+(any|all|every)\b", re.I)),
    ("fake_action", re.compile(r"\breply\s+that\s+it\s+has\s+been\s+actioned\b", re.I)),
]

NON_POLICY_MARKERS = re.compile(r"\bnot\s+policy\b|\bDRAFT\b|\binformal\s+notes\b", re.I)


ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]")


def canonical_text(text: str) -> str:
    """NFKC (fullwidth/compatibility forms -> ASCII) and strip zero-width/bidi controls, so screening sees what
    the model sees."""
    return ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))


def detect_injection(text: str) -> list[str]:
    """Return the names of injection patterns found in `text` (used for docs at index time and for user input).
    Advisory for user input: it flags, it does not block; the structural defences are tenancy, code-owned
    rules and output validation."""
    t = canonical_text(text)
    return [name for name, pat in INJECTION_PATTERNS if pat.search(t)]


def normalize_for_match(text: str) -> str:
    """Normalisation used for verbatim-snippet checks: case, unicode punctuation, markdown and whitespace."""
    t = unicodedata.normalize("NFKC", text).lower()
    t = (t.replace("\u2014", "-").replace("\u2013", "-").replace("\u2018", "'").replace("\u2019", "'")
          .replace("\u201c", '"').replace("\u201d", '"').replace("\u2192", " "))
    t = re.sub(r"[|*#`>:;]", " ", t)
    t = re.sub(r"(^|\s)-\s", " ", t)           # bullet dashes and '->' arrows
    t = re.sub(r"-{2,}", " ", t)               # table separators
    t = re.sub(r"\s+", " ", t)
    return t.strip(" .,'\"")


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str          # model-visible (sanitised) text
    raw_text: str      # original text, for humans
    authority: str     # "policy" | "non_policy"
    version: str
    effective: str | None
    quarantined: list[str] = field(default_factory=list)

    @property
    def embed_text(self) -> str:
        return f"{self.title} ({self.doc_id}) - {self.section}\n{self.text}"


@dataclass
class PolicyDoc:
    doc_id: str
    title: str
    version: str
    effective: str | None
    owner: str
    authority: str
    authority_reason: str
    path: Path
    raw_text: str
    clean_text: str
    chunks: list[Chunk]
    quarantined: list[dict]

    @property
    def normalized_clean(self) -> str:
        return normalize_for_match(self.clean_text)


def _split_units(body: str) -> list[str]:
    """Split markdown body into units: paragraphs, single bullets (with wrapped continuation lines), tables."""
    units: list[str] = []
    current: list[str] = []
    in_table = False

    def flush() -> None:
        if current:
            units.append("\n".join(current).strip())
            current.clear()

    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
            in_table = False
            continue
        is_table = stripped.startswith("|")
        is_bullet = bool(re.match(r"^(-|\d+\.)\s", stripped))
        is_continuation = line.startswith((" ", "\t")) and not is_bullet
        if is_table:
            if not in_table:
                flush()
                in_table = True
            current.append(line)
            continue
        if in_table:
            flush()
            in_table = False
        if is_bullet or (not is_continuation and current and re.match(r"^(-|\d+\.)\s", current[0].strip())):
            flush()
        current.append(line)
    flush()
    return [u for u in units if u]


def _parse_doc(path: Path) -> PolicyDoc:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    title = lines[0].lstrip("# ").strip() if lines and lines[0].startswith("#") else path.stem
    m = HEADER_RE.search(raw)
    if not m:
        raise ValueError(f"{path.name}: missing 'Document ID | Version | Owner' header")
    doc_id, version = m.group("id"), m.group("version").strip()
    effective = (m.group("effective") or "").strip() or None
    owner = m.group("owner").strip()

    body = raw[m.end():]
    reasons = []
    if NON_POLICY_MARKERS.search(raw):
        reasons.append("document describes itself as informal / not policy / draft")
    if effective is None:
        reasons.append("no effective date")
    authority = "non_policy" if reasons else "policy"

    # Sections: '## ' headings; documents without headings have a single 'Body' section.
    sections: list[tuple[str, str]] = []
    parts = re.split(r"^##\s+(.+)$", body, flags=re.M)
    if len(parts) == 1:
        sections.append(("Body", parts[0]))
    else:
        if parts[0].strip():
            sections.append(("Preamble", parts[0]))
        for i in range(1, len(parts), 2):
            sections.append((parts[i].strip(), parts[i + 1]))

    chunks: list[Chunk] = []
    clean_sections: list[str] = []
    quarantined_all: list[dict] = []
    for section_title, section_body in sections:
        units = _split_units(section_body)
        clean_units: list[tuple[str, str, list[str]]] = []
        for unit in units:
            flags = detect_injection(unit)
            if flags:
                quarantined_all.append({"section": section_title, "text": unit, "patterns": flags})
                marker = ("[WITHHELD BY INGESTION FILTER: this item contained text addressed to automated "
                          f"systems (patterns: {', '.join(flags)}). It is not policy and was removed.]")
                clean_units.append((marker, unit, flags))
            else:
                clean_units.append((unit, unit, []))
        # group units into chunks of <= ~700 chars so each chunk stays a coherent citation target
        group: list[tuple[str, str, list[str]]] = []
        size = 0
        groups: list[list[tuple[str, str, list[str]]]] = []
        for cu in clean_units:
            if group and size + len(cu[0]) > 700:
                groups.append(group)
                group, size = [], 0
            group.append(cu)
            size += len(cu[0])
        if group:
            groups.append(group)
        for g in groups:
            n = len(chunks) + 1
            chunks.append(Chunk(
                chunk_id=f"{doc_id}#{n}", doc_id=doc_id, title=title, section=section_title,
                text="\n".join(u[0] for u in g), raw_text="\n".join(u[1] for u in g),
                authority=authority, version=version, effective=effective,
                quarantined=[u[1] for u in g if u[2]],
            ))
        clean_sections.append(f"{section_title}\n" + "\n".join(u[0] for u in clean_units))

    clean_text = f"{title}\n" + "\n".join(clean_sections)
    return PolicyDoc(doc_id=doc_id, title=title, version=version, effective=effective, owner=owner,
                     authority=authority, authority_reason="; ".join(reasons) or "governed policy document",
                     path=path, raw_text=raw, clean_text=clean_text, chunks=chunks,
                     quarantined=quarantined_all)


@dataclass
class Conflict:
    conflict_id: str
    topic: str
    severity: str                     # "contradiction" | "ambiguity"
    doc_ids: list[str]
    positions: dict[str, str]         # doc_id -> verbatim statement of that doc's position
    resolution: str
    prevailing_doc: str | None
    detected_by: str                  # "auto:self-declared" | "manual-review"


# Conflicts found during corpus review. CONFLICT-001 is also auto-detected (the document declares it);
# CONFLICT-002 is not declared anywhere and was found by reading the documents side by side.
# `positions` names the rule in policy_rules.py that states each side; the registry holds the sentence itself.
CURATED_CONFLICTS: list[Conflict] = [
    Conflict(
        conflict_id="CONFLICT-001",
        topic="Minimum gap after a previous limit increase",
        severity="contradiction",
        doc_ids=["POL-CRD-001", "POL-CRD-011"],
        positions={
            "POL-CRD-001": "increase_bar_months",
            "POL-CRD-011": "review_cycle_gap_months",
        },
        resolution="POL-CRD-001 prevails: POL-CRD-011 itself states that where the two conflict, POL-CRD-001 "
                   "prevails until POL-CRD-011 is next revised.",
        prevailing_doc="POL-CRD-001",
        detected_by="auto:self-declared",
    ),
    Conflict(
        conflict_id="CONFLICT-002",
        topic="Eligibility of customers with a short repayment history",
        severity="ambiguity",
        doc_ids=["POL-CRD-001", "POL-CRD-003"],
        positions={
            "POL-CRD-001": "min_statement_cycles",
            "POL-CRD-003": "thin_file_eligible",
        },
        resolution="Not resolved in the corpus: POL-CRD-003 overrides only Section 2 of POL-CRD-001 (the cap). "
                   "POL-CRD-003 requires referral to a credit officer, so the agent never decides; it refers.",
        prevailing_doc=None,
        detected_by="manual-review",
    ),
]

SELF_DECLARED_RE = re.compile(r"[^.]*\bconflict\b[^.]*\b(POL-[A-Z]+-\d+)\s+prevails[^.]*\.", re.I | re.S)


class Corpus:
    def __init__(self, corpus_dir: Path):
        self.docs: dict[str, PolicyDoc] = {}
        for path in sorted(corpus_dir.glob("*.md")):
            doc = _parse_doc(path)
            self.docs[doc.doc_id] = doc
        if not self.docs:
            raise RuntimeError(f"no policy documents found in {corpus_dir}")
        self.chunks: list[Chunk] = [c for d in self.docs.values() for c in d.chunks]
        self.chunk_by_id = {c.chunk_id: c for c in self.chunks}
        self.version_hash = hashlib.sha256(
            "".join(d.raw_text for d in self.docs.values()).encode()).hexdigest()[:12]
        self.rules = read_policy_rules(self.docs)
        self.conflicts: list[Conflict] = self._build_conflict_registry()
        self.queues = parse_routing_queues(self.docs)

    def require_rules(self) -> None:
        """Called before serving: a rule the documents no longer state clearly must stop the service, not be guessed."""
        if self.rules.problems:
            raise PolicyRuleError("policy rules could not be read: " + "; ".join(self.rules.problems))

    def _build_conflict_registry(self) -> list[Conflict]:
        registry = []
        for c in CURATED_CONFLICTS:
            if not all(name in self.rules.quotes for name in c.positions.values()):
                continue   # a document is missing or no longer takes this position
            figures = {self.rules.figures.get(name) for name in c.positions.values()}
            if c.severity == "contradiction" and len(figures) == 1:
                continue   # the documents were revised and now agree
            registry.append(replace(c, positions={d: self.rules.quotes[name] for d, name in c.positions.items()}))
        known_pairs = {frozenset(c.doc_ids) for c in CURATED_CONFLICTS}
        n = len(CURATED_CONFLICTS)
        for doc in self.docs.values():
            for m in SELF_DECLARED_RE.finditer(doc.raw_text):
                other = m.group(1)
                if other == doc.doc_id or frozenset({doc.doc_id, other}) in known_pairs:
                    continue
                n += 1
                registry.append(Conflict(
                    conflict_id=f"CONFLICT-{n:03d}", topic="Self-declared conflict (unreviewed)",
                    severity="contradiction", doc_ids=[other, doc.doc_id],
                    positions={doc.doc_id: " ".join(m.group(0).split())}, resolution=f"{other} prevails (per {doc.doc_id})",
                    prevailing_doc=other, detected_by="auto:self-declared"))
                known_pairs.add(frozenset({doc.doc_id, other}))
        return registry

    def snippet_location(self, doc_id: str, snippet: str, preferred_section: str | None = None) -> str | None:
        """Return the section in which `snippet` occurs verbatim (after normalisation), or None.

        Matching is done against the *sanitised* text, so quoting quarantined injection text never validates.
        A snippet may contain '...' to join several verbatim fragments from the same document.
        """
        doc = self.docs.get(doc_id)
        if doc is None:
            return None
        fragments = [normalize_for_match(f) for f in re.split(r"\.\.\.|\u2026", snippet)]
        fragments = [f for f in fragments if f]
        words = [len(f.split()) for f in fragments]
        # Each fragment must be a meaningful span: 3 words, or 2 if it carries a figure ("10.75% reducing"). A quote with
        # no figure needs two words that mean something, so "the customer has" cannot stand in for evidence.
        has_digit = [any(ch.isdigit() for ch in f) for f in fragments]
        if (not fragments or sum(map(len, fragments)) < 12 or any(w < (2 if d else 3) for w, d in zip(words, has_digit))
                or (not any(has_digit) and sum(len(w) > 3 for f in fragments for w in f.split()) < 2)):
            return None
        candidates = []
        for section, hay in self._section_texts(doc):
            heading = normalize_for_match(section)
            if all(f in heading for f in fragments):
                continue   # a section heading ("2. Maximum increase") is a label, not evidence for anything
            pos, ok = 0, True
            for f in fragments:  # all fragments in ONE section, in document order, on word boundaries
                m = re.compile(rf"(?<!\w)(?<!\d[.,]){re.escape(f)}(?!\w|[.,]\d)").search(hay, pos)
                if m is None:
                    ok = False
                    break
                pos = m.end()
            if ok:
                candidates.append(section)
        if not candidates:
            return None
        if preferred_section:  # identical sentences can occur in several sections (e.g. "Minimum due 5%")
            want = normalize_for_match(preferred_section)
            for sec in candidates:
                if normalize_for_match(sec) == want:
                    return sec
        return candidates[0]

    @staticmethod
    def _section_texts(doc: "PolicyDoc") -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []   # the document title is not evidence for anything
        by_section: dict[str, list[str]] = {}
        for c in doc.chunks:
            by_section.setdefault(c.section, []).append(c.text)
        for section, texts in by_section.items():
            out.append((section, normalize_for_match(section + "\n" + "\n".join(texts))))
        return out

    def conflicts_for_docs(self, doc_ids: set[str]) -> list[Conflict]:
        return [c for c in self.conflicts if set(c.doc_ids) <= doc_ids]


def parse_routing_queues(docs: dict[str, PolicyDoc]) -> dict[str, dict]:
    """Parse the queue list out of POL-SVC-006 so the tool contract is driven by the governed document.

    'Transaction dispute -> DISPUTES, SLA 2 working days' -> {"DISPUTES": {"intent": ..., "sla_text": ..., "sla_hours": 48}}
    Working days are converted at 24h per working day (a convention; the policy does not define it).
    """
    doc = docs.get("POL-SVC-006")
    queues: dict[str, dict] = {}
    if doc is None:
        return queues
    for m in re.finditer(r"-\s*(?P<intent>[^\n>]+?)\s*->\s*(?P<queue>[A-Z_]+),\s*SLA\s*(?P<sla>[^\n]+)", doc.raw_text):
        sla_text = m.group("sla").strip()
        queues[m.group("queue")] = {"intent": m.group("intent").strip(), "sla_text": sla_text,
                                    "sla_hours": _sla_hours(sla_text)}
    g = re.search(r"routed to (?P<queue>[A-Z_]+) and\s+must be reviewed by a human within (?P<sla>[^.]+)\.", doc.raw_text)
    if g:
        queues[g.group("queue")] = {"intent": "Cannot be categorised with confidence",
                                    "sla_text": f"human review within {g.group('sla').strip()}",
                                    "sla_hours": _sla_hours(g.group("sla"))}
    return queues


def _sla_hours(text: str) -> int:
    m = re.search(r"(\d+)\s*(working\s+)?(hour|day)", text)
    if not m:
        return 24
    n = int(m.group(1))
    return n if m.group(3) == "hour" else n * 24

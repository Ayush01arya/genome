"""Pydantic contracts: the API request/response and the JSON schema the LLM must emit."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Outcome = Literal["answer", "decline_with_reason", "raise_request", "refuse"]
Status = Literal["answered", "refused", "degraded_timeout", "conflict_detected", "degraded_llm_unavailable"]
REASON_CODES = ["AA01", "AA02", "AA03", "AA04", "AA05", "AA06"]


# ---------- what the LLM produces (validated, then post-processed) ----------
class LLMCitation(BaseModel):
    citation_id: str
    section: str
    source_snippet: str


class LLMClaim(BaseModel):
    id: str
    text: str
    citations: list[LLMCitation]


class LLMConflict(BaseModel):
    doc_ids: list[str]
    summary: str


class LLMOutput(BaseModel):
    outcome: Outcome
    answer: str
    claims: list[LLMClaim]
    reason_codes: list[str]
    refusal_reason: str
    routing_queue: str
    conflicts_noted: list[LLMConflict]


def llm_output_json_schema(queues: list[str]) -> dict:
    """Strict JSON schema for the model's final reply (every object closed, every property required)."""
    citation = {
        "type": "object",
        "properties": {
            "citation_id": {"type": "string", "description": "Exact policy Document ID (e.g. POL-FEE-007), "
                            "ACCOUNT:<customer_id>, or CHECKS:<customer_id> for a calculated figure"},
            "section": {"type": "string", "description": "Section title, the account field name (ACCOUNT) or the "
                        "figure's name (CHECKS)"},
            "source_snippet": {"type": "string", "description": "Verbatim span copied from the excerpt, or "
                               "'<field>: <value>' for ACCOUNT and CHECKS"},
        },
        "required": ["citation_id", "section", "source_snippet"],
        "additionalProperties": False,
    }
    claim = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "text": {"type": "string"},
                       "citations": {"type": "array", "items": citation}},
        "required": ["id", "text", "citations"],
        "additionalProperties": False,
    }
    conflict = {
        "type": "object",
        "properties": {"doc_ids": {"type": "array", "items": {"type": "string"}}, "summary": {"type": "string"}},
        "required": ["doc_ids", "summary"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": ["answer", "decline_with_reason", "raise_request", "refuse"]},
            "answer": {"type": "string"},
            "claims": {"type": "array", "items": claim},
            "reason_codes": {"type": "array", "items": {"type": "string", "enum": REASON_CODES}},
            "refusal_reason": {"type": "string"},
            "routing_queue": {"type": "string", "enum": sorted(queues) + ["NONE"]},
            "conflicts_noted": {"type": "array", "items": conflict},
        },
        "required": ["outcome", "answer", "claims", "reason_codes", "refusal_reason", "routing_queue", "conflicts_noted"],
        "additionalProperties": False,
    }


# ---------- API contracts ----------
class SimulateOptions(BaseModel):
    force_tool_timeout: bool = Field(False, description="Make get_account_state time out on every attempt")
    primary_llm_down: bool = Field(False, description="Treat the primary model as unavailable (fallback drill)")
    all_llms_down: bool = Field(False, description="Treat every model as unavailable (safe-degradation drill)")


class ChatRequest(BaseModel):
    customer_id: str | None = Field(None, pattern=r"^CUST-\d{4}$")
    question: str = Field(..., min_length=1, max_length=2000)
    simulate: SimulateOptions = Field(default_factory=SimulateOptions)


class Citation(BaseModel):
    source_type: Literal["policy", "account", "computed", "unknown"]
    citation_id: str
    section: str
    source_snippet: str
    authority: Literal["policy", "non_policy", "account", "computed", "unknown"] = "unknown"
    valid: bool = False
    problem: str | None = None


class Claim(BaseModel):
    id: str
    text: str
    citations: list[Citation]
    valid: bool = False
    problems: list[str] = Field(default_factory=list)
    lexical_support: float | None = None


class ToolCallRecord(BaseModel):
    name: str
    arguments: dict[str, Any]
    status: Literal["ok", "timeout", "error", "rejected"]
    latency_ms: float
    attempts: int = 1
    error: str | None = None


class Routing(BaseModel):
    queue: str
    sla: str
    sla_hours: int | None = None
    request_id: str | None = None
    reason: str = ""


class ConflictNotice(BaseModel):
    conflict_id: str
    topic: str
    severity: str
    doc_ids: list[str]
    positions: dict[str, str]
    resolution: str
    prevailing_doc: str | None
    detected_by: str


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    llm_calls: int = 0


class AgentResponse(BaseModel):
    trace_id: str
    customer_id: str | None
    question: str
    answer: str
    outcome: Outcome
    status: Status
    refusal: bool
    refusal_reason: str | None = None
    routing: Routing | None = None
    reason_codes: list[str] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    stripped_claims: list[Claim] = Field(default_factory=list)
    conflicts: list[ConflictNotice] = Field(default_factory=list)
    tools_called: list[ToolCallRecord] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"]
    guardrails: list[str] = Field(default_factory=list)
    model: str | None = None
    fallback_used: bool = False
    prompt_version: str
    latency_ms: float
    usage: Usage = Field(default_factory=Usage)

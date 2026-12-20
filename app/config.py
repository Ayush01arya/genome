"""Runtime settings. Everything is read from the environment at call time so tests can override it."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CORPUS_DIR = DATA_DIR / "policy_corpus"
ACCOUNTS_PATH = DATA_DIR / "accounts.json"
TRACE_DIR = ROOT / "traces"
CACHE_DIR = ROOT / ".cache"
STATIC_DIR = ROOT / "static"
DEMO_DIR = ROOT / "docs" / "demo"  # the recorded walkthrough, played on the /demo page
EVAL_DIR = ROOT / "eval"
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

# USD per million tokens, OpenAI API Standard tier, prompts up to 272K tokens (developers.openai.com pricing page,
# read 2026-12-19; verify before quoting). "output" includes reasoning tokens. cache_read = cached input price;
# cache_write = 1.25x input (30-minute cache writes, GPT-5.6 and later).
PRICING_USD_PER_MTOK: dict[str, dict[str, float]] = {
    "gpt-6.3-astra": {"input": 8.00, "output": 40.00, "cache_write": 10.00, "cache_read": 0.40},
    "gpt-6.2-sol": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
    "gpt-6.1-terra": {"input": 1.00, "output": 5.00, "cache_write": 1.25, "cache_read": 0.05},
    "gpt-6-luna": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
}


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # LLM
    primary_model: str
    fallback_models: tuple[str, ...]
    effort: str
    max_tokens: int
    llm_timeout_s: float            # per model and call, SDK retries included; two must fit in request_deadline_s
    llm_max_retries: int
    llm_concurrency: int
    refusal_fallback: bool          # a refused reply is retried once on the next model
    max_agent_turns: int
    max_repair_attempts: int
    request_deadline_s: float       # hard wall-clock budget for one request (all turns, tools, fallbacks)
    max_tool_calls_per_turn: int    # excess calls in one turn get an error result instead of running
    max_tool_calls_per_request: int
    # Retrieval
    retrieval_top_k: int
    search_tool_top_k: int
    rrf_k: int
    embedding_backend: str  # "fastembed" | "hashing"
    embedding_model: str
    # Tools (simulated upstream)
    tool_latency_s: float
    tool_failure_rate: float
    tool_upstream_timeout_s: float
    tool_deadline_s: float
    tool_read_attempts: int
    tool_seed: int | None
    sr_dedup_window_s: float        # the same message from the same customer within this window returns the open request
    # Data snapshot
    as_of_date: date
    trace_path: Path
    sr_log_path: Path


def load_settings() -> Settings:
    seed = os.getenv("TOOL_SEED")
    trace_path = Path(os.getenv("TRACE_PATH", str(TRACE_DIR / "traces.jsonl")))
    return Settings(
        primary_model=os.getenv("PRIMARY_MODEL", "gpt-6.2-sol"),
        fallback_models=tuple(m.strip() for m in os.getenv("FALLBACK_MODELS", "gpt-6.1-terra").split(",") if m.strip()),
        effort=os.getenv("LLM_EFFORT", "medium"),   # OpenAI reasoning effort: low | medium | high | xhigh | max
        max_tokens=int(os.getenv("LLM_MAX_TOKENS", "16000")),
        llm_timeout_s=float(os.getenv("LLM_TIMEOUT_S", "40")),
        llm_max_retries=int(os.getenv("LLM_MAX_RETRIES", "1")),
        llm_concurrency=int(os.getenv("LLM_CONCURRENCY", "8")),
        refusal_fallback=_bool("REFUSAL_FALLBACK", True),
        max_agent_turns=int(os.getenv("MAX_AGENT_TURNS", "7")),
        max_repair_attempts=int(os.getenv("MAX_REPAIR_ATTEMPTS", "1")),
        request_deadline_s=float(os.getenv("REQUEST_DEADLINE_S", "120")),
        max_tool_calls_per_turn=int(os.getenv("MAX_TOOL_CALLS_PER_TURN", "5")),
        max_tool_calls_per_request=int(os.getenv("MAX_TOOL_CALLS_PER_REQUEST", "10")),
        retrieval_top_k=int(os.getenv("RETRIEVAL_TOP_K", "6")),
        search_tool_top_k=int(os.getenv("SEARCH_TOOL_TOP_K", "4")),
        rrf_k=int(os.getenv("RRF_K", "60")),
        embedding_backend=os.getenv("EMBEDDING_BACKEND", "fastembed"),
        embedding_model=os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5"),
        tool_latency_s=float(os.getenv("TOOL_LATENCY_S", "0.4")),
        tool_failure_rate=float(os.getenv("TOOL_FAILURE_RATE", str(1 / 12))),
        tool_upstream_timeout_s=float(os.getenv("TOOL_UPSTREAM_TIMEOUT_S", "1.0")),
        tool_deadline_s=float(os.getenv("TOOL_DEADLINE_S", "2.5")),
        tool_read_attempts=int(os.getenv("TOOL_READ_ATTEMPTS", "2")),
        tool_seed=int(seed) if seed not in (None, "") else None,
        sr_dedup_window_s=float(os.getenv("SR_DEDUP_WINDOW_S", "900")),
        # accounts.json is a frozen snapshot; pinning the as-of date keeps date rules (6-month bar,
        # re-KYC overdue) reproducible. Override with AS_OF_DATE=YYYY-MM-DD.
        as_of_date=date.fromisoformat(os.getenv("AS_OF_DATE", "2026-10-01")),
        trace_path=trace_path,
        sr_log_path=Path(os.getenv("SR_LOG_PATH", str(trace_path.parent / "service_requests.jsonl"))),
    )


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int,
                      cache_write_tokens: int = 0, cache_read_tokens: int = 0) -> float:
    price = PRICING_USD_PER_MTOK.get(model)
    if price is None:  # unknown model id: fall back to the most expensive known price, never under-report
        price = max(PRICING_USD_PER_MTOK.values(), key=lambda p: p["output"])
    return (
        input_tokens * price["input"]
        + output_tokens * price["output"]
        + cache_write_tokens * price["cache_write"]
        + cache_read_tokens * price["cache_read"]
    ) / 1_000_000

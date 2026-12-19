"""TraceStore persistence and metrics, on synthetic trace dicts in a tmp file."""
from __future__ import annotations

import json

import pytest

from app.tracing import Trace, TraceStore


def _trace(i: int, *, status="answered", latency=100.0, cost=0.01, fallback=False, tool_status="ok") -> dict:
    return {"trace_id": f"tr_{i}", "status": status, "total_latency_ms": latency, "cost_usd": cost,
            "fallback_used": fallback, "tool_calls": [{"name": "get_account_state", "status": tool_status}],
            "tokens": {"input": 10, "output": 5, "cache_write": 0, "cache_read": 2},
            "guardrails": ["repair_rounds:1"] if i % 2 else [], "errors": []}


def test_recent_get_and_corrupt_lines(tmp_path):
    store = TraceStore(tmp_path / "nested" / "traces.jsonl")
    for i in range(3):
        store.append(_trace(i))
    with store.path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n\n")
    store.append(_trace(3))
    assert [t["trace_id"] for t in store.recent(2)] == ["tr_3", "tr_2"]
    assert store.get("tr_1")["trace_id"] == "tr_1"
    assert store.get("tr_missing") is None


def test_metrics(tmp_path):
    store = TraceStore(tmp_path / "traces.jsonl")
    assert store.metrics() == {"requests": 0}
    store.append(_trace(0, latency=100, cost=0.01))
    store.append(_trace(1, latency=300, cost=0.03, fallback=True, tool_status="timeout", status="degraded_timeout"))
    m = store.metrics()
    assert m["requests"] == 2
    assert m["status_counts"] == {"answered": 1, "degraded_timeout": 1}
    assert m["latency_ms"]["mean"] == 200.0
    assert m["cost_usd"]["total"] == pytest.approx(0.04)
    assert m["fallback_rate"] == 0.5 and m["tool_timeout_rate"] == 0.5
    assert m["tokens"] == {"input": 20, "output": 10, "cache_write": 0, "cache_read": 4}
    assert m["guardrail_triggers"] == 1


def test_trace_spans_events_and_finish():
    t = Trace(question="q", customer_id="CUST-2000", prompt_version="9.9.9", prompt_hash="h", corpus_hash="c",
              dense_backend="hashing", as_of_date="2026-10-01", simulate={})
    with t.span("llm"):
        pass
    with t.span("llm"):
        pass
    t.event("tool_call", tool="search_policy")
    t.error("parse", "x" * 1000)
    t.data["llm_calls"].append({"input_tokens": 3, "output_tokens": 4, "cache_write_tokens": 1,
                                "cache_read_tokens": 2, "cost_usd": 0.5})
    out = t.finish({"status": "answered", "outcome": "answer", "stripped_claims": [],
                    "claims": [{"id": "C1", "text": "t", "valid": True, "citations": [
                        {"citation_id": "POL-FEE-007", "section": "Body", "source_snippet": "s", "problem": None}]}],
                    "conflicts": [{"conflict_id": "CONFLICT-001"}]})
    assert out["latency_breakdown_ms"]["llm"] >= 0
    assert out["events"][0]["kind"] == "tool_call"
    assert len(out["errors"][0]["message"]) == 500
    assert out["tokens"] == {"input": 3, "output": 4, "cache_write": 1, "cache_read": 2}
    assert out["cost_usd"] == 0.5 and out["conflicts"] == ["CONFLICT-001"] and out["claims_valid"] == 1
    assert out["claims"] == [{"id": "C1", "text": "t", "valid": True, "citations": [
        {"citation_id": "POL-FEE-007", "section": "Body", "source_snippet": "s"}]}], "enough to re-validate it later"
    json.dumps(out)  # must be serialisable as-is

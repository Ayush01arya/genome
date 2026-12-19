"""Per-request traces, persisted as JSON Lines and served by /api/traces.

One line per request: trace_id, prompt version + hash, corpus hash, retrieval hits with BM25/dense/RRF scores,
every tool call (args, status, attempts, latency), every LLM call (model, tokens, cache, cost, latency),
validation outcome, guardrails, latency breakdown, errors. Synthetic data only - a real deployment would
pseudonymise customer_id and drop the free-text question before persisting (see README).
"""
from __future__ import annotations

import json
import statistics
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class Trace:
    def __init__(self, *, question: str, customer_id: str | None, prompt_version: str, prompt_hash: str,
                 corpus_hash: str, dense_backend: str, as_of_date: str, simulate: dict):
        self.trace_id = "tr_" + uuid.uuid4().hex[:16]
        self._t0 = time.perf_counter()
        self.data: dict[str, Any] = {
            "trace_id": self.trace_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "customer_id": customer_id,
            "question": question,
            "prompt_version": prompt_version,
            "prompt_hash": prompt_hash,
            "corpus_hash": corpus_hash,
            "dense_backend": dense_backend,
            "as_of_date": as_of_date,
            "simulate": simulate,
            "input_flags": [],
            "retrieval": [],
            "evidence_docs": [],
            "tool_calls": [],
            "llm_calls": [],
            "validation_rounds": [],
            "guardrails": [],
            "events": [],
            "errors": [],
            "latency_breakdown_ms": {"retrieval": 0.0, "tools": 0.0, "llm": 0.0, "validation": 0.0},
        }

    @contextmanager
    def span(self, name: str):
        t0 = time.perf_counter()
        try:
            yield
        finally:
            bucket = self.data["latency_breakdown_ms"]
            bucket[name] = round(bucket.get(name, 0.0) + (time.perf_counter() - t0) * 1000, 1)

    def event(self, kind: str, **payload: Any) -> None:
        self.data["events"].append({"t_ms": round((time.perf_counter() - self._t0) * 1000, 1), "kind": kind, **payload})

    def error(self, where: str, message: str) -> None:
        self.data["errors"].append({"where": where, "message": message[:500]})

    def finish(self, response: dict) -> dict:
        llm = self.data["llm_calls"]
        self.data.update({
            "total_latency_ms": round((time.perf_counter() - self._t0) * 1000, 1),
            "status": response.get("status"),
            "outcome": response.get("outcome"),
            "confidence": response.get("confidence"),
            "model": response.get("model"),
            "fallback_used": response.get("fallback_used"),
            "refusal": response.get("refusal"),
            "routing": response.get("routing"),
            "answer": response.get("answer"),
            # the claims themselves, so any past answer can be re-validated after a guard or policy change
            "claims": [{"id": c["id"], "text": c["text"], "valid": c["valid"], "citations": [
                {k: cit[k] for k in ("citation_id", "section", "source_snippet")} for cit in c["citations"]]}
                for c in response.get("claims", []) + response.get("stripped_claims", [])],
            "claims_valid": len(response.get("claims", [])),
            "claims_stripped": len(response.get("stripped_claims", [])),
            "conflicts": [c["conflict_id"] for c in response.get("conflicts", [])],
            "tokens": {
                "input": sum(c["input_tokens"] for c in llm),
                "output": sum(c["output_tokens"] for c in llm),
                "cache_write": sum(c["cache_write_tokens"] for c in llm),
                "cache_read": sum(c["cache_read_tokens"] for c in llm),
            },
            "cost_usd": round(sum(c["cost_usd"] for c in llm), 6),
        })
        return self.data

    @property
    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000


class TraceStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, trace: dict) -> None:
        line = json.dumps(trace, default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _read_all(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        with self._lock, self.path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return out

    def recent(self, limit: int = 50) -> list[dict]:
        return list(reversed(self._read_all()[-limit:]))

    def get(self, trace_id: str) -> dict | None:
        for t in reversed(self._read_all()):
            if t.get("trace_id") == trace_id:
                return t
        return None

    def metrics(self, last: int = 500) -> dict:
        traces = self._read_all()[-last:]
        if not traces:
            return {"requests": 0}
        lat = sorted(t.get("total_latency_ms", 0) for t in traces)
        costs = [t.get("cost_usd", 0) for t in traces]

        def pct(p: float) -> float:
            return round(lat[min(len(lat) - 1, int(p * len(lat)))], 1)

        statuses: dict[str, int] = {}
        for t in traces:
            statuses[t.get("status") or "unknown"] = statuses.get(t.get("status") or "unknown", 0) + 1
        tool_calls = [c for t in traces for c in t.get("tool_calls", [])]
        return {
            "requests": len(traces),
            "latency_ms": {"p50": pct(0.5), "p95": pct(0.95), "mean": round(statistics.mean(lat), 1)},
            "cost_usd": {"total": round(sum(costs), 4), "mean_per_request": round(statistics.mean(costs), 5)},
            "tokens": {k: sum(t.get("tokens", {}).get(k, 0) for t in traces) for k in ("input", "output", "cache_write", "cache_read")},
            "status_counts": statuses,
            "fallback_rate": round(sum(1 for t in traces if t.get("fallback_used")) / len(traces), 3),
            "tool_timeout_rate": round(sum(1 for c in tool_calls if c["status"] == "timeout") / len(tool_calls), 3) if tool_calls else 0.0,
            "guardrail_triggers": sum(len(t.get("guardrails", [])) for t in traces),
            "errors": sum(len(t.get("errors", [])) for t in traces),
        }

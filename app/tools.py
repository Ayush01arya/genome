"""The two supplied tools, implemented to the contracts in data/tools.md (contracts unchanged).

get_account_state(customer_id) -> dict
    Returns the accounts.json record. Raises CustomerNotFound. ~400 ms latency. Fails with UpstreamTimeout
    roughly 1 call in 12 (seedable for reproducible evals; `force_timeout` lets tests/demos trigger it).
raise_service_request(customer_id, category, summary) -> {"request_id", "queue", "sla_hours"}
    `category` must be a queue named in POL-SVC-006 (parsed from the document, not hard-coded).
    Raises InvalidCategory for anything else - it does not guess.
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


class ToolError(Exception):
    """Base class for tool-contract errors."""


class CustomerNotFound(ToolError):
    pass


class UpstreamTimeout(ToolError):
    pass


class InvalidCategory(ToolError):
    pass


class AccountService:
    def __init__(self, accounts_path: Path, latency_s: float = 0.4, failure_rate: float = 1 / 12,
                 upstream_timeout_s: float = 1.0, seed: int | None = None):
        self._accounts: dict[str, dict] = json.loads(accounts_path.read_text(encoding="utf-8"))
        self.latency_s = latency_s
        self.failure_rate = failure_rate
        self.upstream_timeout_s = upstream_timeout_s
        self._rng = random.Random(seed)
        self._lock = threading.Lock()

    def customer_ids(self) -> list[str]:
        return sorted(self._accounts)

    def directory(self) -> list[dict]:
        """Minimal customer list for the demo console (no balances or flags)."""
        return [{"customer_id": k, "name": v["name"], "card_product": v["card_product"]}
                for k, v in sorted(self._accounts.items())]

    def _roll_failure(self) -> bool:
        with self._lock:  # random.Random is not safe to share across threads without a lock
            return self._rng.random() < self.failure_rate

    async def get_account_state(self, customer_id: str, *, force_timeout: bool = False) -> dict:
        if force_timeout or self._roll_failure():
            # an upstream timeout costs the caller the upstream's full timeout, not the normal latency
            await asyncio.sleep(self.upstream_timeout_s)
            raise UpstreamTimeout(f"account service did not respond within {self.upstream_timeout_s:.1f}s")
        await asyncio.sleep(self.latency_s)
        record = self._accounts.get(customer_id)
        if record is None:
            raise CustomerNotFound(f"unknown customer_id {customer_id!r}")
        return copy.deepcopy(record)

    def exists(self, customer_id: str) -> bool:
        return customer_id in self._accounts


class ServiceRequestService:
    def __init__(self, queues: dict[str, dict], accounts: AccountService, log_path: Path | None = None,
                 dedup_window_s: float = 0.0, max_in_memory: int = 1000):
        if not queues:
            raise RuntimeError("no queues parsed from POL-SVC-006; refusing to start")
        self.queues = queues
        self.accounts = accounts
        self.log_path = log_path
        self.dedup_window_s = dedup_window_s
        self.max_in_memory = max_in_memory
        self._lock = threading.Lock()
        self.created: list[dict] = []

    async def raise_service_request(self, customer_id: str, category: str, summary: str, *,
                                    dedup_key: str | None = None, fallback_key: str | None = None,
                                    exclude_ids: frozenset[str] = frozenset()) -> dict:
        """`dedup_key` is an idempotency key supplied by our own code, not part of the tool contract the model sees.
        `fallback_key` (the customer's message alone) catches a retry whose summary the model worded differently, but only
        when that message raised exactly one request in this queue and it is not already in use (`exclude_ids`)."""
        if category not in self.queues:
            raise InvalidCategory(f"{category!r} is not a queue named in POL-SVC-006: {sorted(self.queues)}")
        if not self.accounts.exists(customer_id):
            raise CustomerNotFound(f"unknown customer_id {customer_id!r}")
        await asyncio.sleep(0.05)
        now = datetime.now(timezone.utc)
        key = dedup_key if dedup_key is not None else " ".join(summary.lower().split())
        with self._lock:
            # Idempotency: the same matter sent again inside the window returns the open request. Customer and queue are
            # not enough: a second, different dispute must never be swallowed by the first.
            if self.dedup_window_s > 0:
                recent = []
                for e in reversed(self.created):
                    if (now - datetime.fromisoformat(e["created_at"])).total_seconds() > self.dedup_window_s:
                        break
                    if (e["customer_id"], e["queue"]) == (customer_id, category):
                        recent.append(e)
                same = [e for e in recent if e["dedup_key"] == key]
                if not same and fallback_key is not None:
                    by_message = [e for e in recent if e.get("fallback_key") == fallback_key]
                    same = by_message if len(by_message) == 1 and by_message[0]["request_id"] not in exclude_ids else []
                if same:
                    e = same[0]
                    return {"request_id": e["request_id"], "queue": category, "sla_hours": e["sla_hours"],
                            "note": "this request was already raised; not duplicated"}
            result = {"request_id": f"SR-{uuid.uuid4().hex[:8].upper()}", "queue": category,
                      "sla_hours": int(self.queues[category]["sla_hours"])}
            entry = {**result, "customer_id": customer_id, "summary": summary[:500],
                     "created_at": now.isoformat(), "dedup_key": key, "fallback_key": fallback_key}
            self.created.append(entry)
            del self.created[:-self.max_in_memory]
            if self.log_path:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({k: v for k, v in entry.items() if k not in ("dedup_key", "fallback_key")}) + "\n")
        return result

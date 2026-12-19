"""Shared fixtures for the offline test suite.

Nothing in this suite talks to the OpenAI API:
  * agents are built with `app.main.build_agent(settings=..., llm=FakeLLM(...))`;
  * `openai.AsyncOpenAI` is replaced by a class that raises if anything tries to construct a real client;
  * EMBEDDING_BACKEND=hashing (no model download), TOOL_FAILURE_RATE=0 (no random timeouts);
  * traces, service-request logs and embedding caches go to pytest tmp dirs, never to traces/ or .cache/.

Test modules import the helpers directly: `from conftest import FakeLLM, S, cite, claim, llm_output, ask`.
Tests that document a real bug in app/ are marked `xfail(strict=True, raises=AssertionError)` and use `require()`
for their setup, so they fail only on the asserted behaviour and turn red the moment the bug is fixed.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for p in (str(ROOT), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import app.llm as llm_mod  # noqa: E402
import app.main as main_mod  # noqa: E402
from app.config import ACCOUNTS_PATH, CORPUS_DIR, estimate_cost_usd, load_settings  # noqa: E402
from app.corpus import Corpus  # noqa: E402
from app.llm import LLMTurn, LLMUnavailable  # noqa: E402
from app.policy_checks import compute_checks as _compute_checks  # noqa: E402
from app.retrieval import HashingEmbedder, HybridRetriever  # noqa: E402
from app.schemas import AgentResponse, LLMOutput, SimulateOptions  # noqa: E402

FAKE_MODELS = ("fake-primary", "fake-fallback")
SHIPPED_RULES = Corpus(CORPUS_DIR).rules


def compute_checks(acct: dict, as_of) -> dict:
    """The rules engine with the figures of the policy documents in data/ (the app must always pass its corpus's rules)."""
    return _compute_checks(acct, as_of, SHIPPED_RULES)


class ScriptExhausted(RuntimeError):
    """The agent asked FakeLLM for more turns than the test scripted."""


class PreconditionFailed(RuntimeError):
    """A scenario did not reach the state the test needs (a setup problem, not the behaviour under test).

    Kept distinct from AssertionError so `xfail(strict=True, raises=AssertionError)` tests that document a bug
    cannot be satisfied by a broken setup.
    """


def require(condition: object, message: str = "scenario precondition not met") -> None:
    if not condition:
        raise PreconditionFailed(message)


# ----------------------------------------------------------------------------------------------- script builders
class S:
    """Builders for FakeLLM script steps. A step is a dict, or a callable(messages) -> dict."""

    @staticmethod
    def tools(*calls: tuple[str, dict]) -> dict:
        """One assistant turn that requests one or more tool calls (stop_reason='tool_use')."""
        return {"kind": "tool", "calls": [(name, dict(args)) for name, args in calls]}

    @staticmethod
    def final(output: dict | LLMOutput) -> dict:
        """The final assistant turn: JSON text matching app.schemas.LLMOutput, stop_reason='end_turn'."""
        if isinstance(output, LLMOutput):
            output = output.model_dump()
        return {"kind": "text", "text": json.dumps(output), "stop_reason": "end_turn"}

    @staticmethod
    def raw(text: str, stop_reason: str = "end_turn") -> dict:
        return {"kind": "text", "text": text, "stop_reason": stop_reason}

    @staticmethod
    def refusal() -> dict:
        return {"kind": "text", "text": "", "stop_reason": "refusal"}


def cite(citation_id: str, section: str, snippet: str) -> dict:
    return {"citation_id": citation_id, "section": section, "source_snippet": snippet}


def claim(claim_id: str, text: str, *citations: dict) -> dict:
    return {"id": claim_id, "text": text, "citations": list(citations)}


def llm_output(*, outcome: str = "answer", answer: str = "", claims: Iterable[dict] = (),
               reason_codes: Iterable[str] = (), refusal_reason: str = "", routing_queue: str = "NONE",
               conflicts_noted: Iterable[dict] = ()) -> dict:
    out = {"outcome": outcome, "answer": answer, "claims": list(claims), "reason_codes": list(reason_codes),
           "refusal_reason": refusal_reason, "routing_queue": routing_queue,
           "conflicts_noted": list(conflicts_noted)}
    LLMOutput.model_validate(out)  # catch typos in the test itself, not in the agent
    return out


# ----------------------------------------------------------------------------------------------- the fake model
class FakeLLM:
    """Drop-in stand-in for app.llm.LLMClient: same `models` attribute and `create(...)` signature.

    Each call to `create` pops the next scripted step and returns an `app.llm.LLMTurn`. Models listed in
    `down_models` are skipped exactly like LLMClient's chaos drill; if every model is down, `LLMUnavailable`
    is raised. Every call is recorded in `self.calls` (with a snapshot of the messages it was sent).
    """

    def __init__(self, script: Iterable[dict | Callable[[list], dict]] = (), models: Iterable[str] = FAKE_MODELS,
                 *, input_tokens: int = 120, output_tokens: int = 40, cache_write_tokens: int = 0,
                 cache_read_tokens: int = 0):
        self.models = list(models)
        self.script = list(script)
        self.calls: list[dict] = []
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_write_tokens = cache_write_tokens
        self.cache_read_tokens = cache_read_tokens
        self._ids = itertools.count(1)

    async def create(self, *, system: list[dict], messages: list[dict], tools: list[dict], output_schema: dict,
                     down_models: set[str] | None = None) -> LLMTurn:
        down = set(down_models or ())
        self.calls.append({"system": system, "messages": list(messages), "tools": tools,
                           "output_schema": output_schema, "down_models": down})
        attempts: list[dict] = []
        for idx, model in enumerate(self.models):
            if model in down:
                attempts.append({"model": model, "error": f"ModelSkipped: {model} marked down",
                                 "latency_ms": 0.0})
                continue
            if not self.script:
                raise ScriptExhausted(f"FakeLLM script exhausted on call {len(self.calls)}")
            step = self.script.pop(0)
            if callable(step):
                step = step(messages)
            return self._turn(step, model=model, idx=idx, attempts=attempts)
        raise LLMUnavailable(attempts)

    def _turn(self, step: dict, *, model: str, idx: int, attempts: list[dict]) -> LLMTurn:
        if step["kind"] == "tool":
            blocks = [SimpleNamespace(type="tool_use", id=f"toolu_fake_{next(self._ids):03d}", name=name, input=args)
                      for name, args in step["calls"]]
            content, text, tool_uses, stop = list(blocks), "", list(blocks), "tool_use"
        else:
            text, stop = step["text"], step["stop_reason"]
            content = [SimpleNamespace(type="text", text=text)] if text else []
            tool_uses = []
        tin, tout = self.input_tokens, self.output_tokens
        cw, cr = self.cache_write_tokens, self.cache_read_tokens
        return LLMTurn(content=content, text=text, tool_uses=tool_uses, stop_reason=stop, model=model,
                       requested_model=self.models[0], fallback_used=idx > 0, latency_ms=1.0,
                       input_tokens=tin, output_tokens=tout, cache_write_tokens=cw, cache_read_tokens=cr,
                       cost_usd=estimate_cost_usd(model, tin, tout, cw, cr),
                       request_id=f"req_fake_{len(self.calls)}", attempts=list(attempts))

    # ---- inspection helpers
    @property
    def remaining(self) -> int:
        return len(self.script)

    def last_message(self, call_no: int) -> Any:
        """The last message (role/content dict) sent to the model on call `call_no` (1-based)."""
        return self.calls[call_no - 1]["messages"][-1]

    def tool_results(self, call_no: int) -> list[dict]:
        """tool_result blocks the agent sent back to the model at the start of call `call_no` (1-based)."""
        msg = self.last_message(call_no)
        assert msg["role"] == "user" and isinstance(msg["content"], list), msg
        return [b for b in msg["content"] if b.get("type") == "tool_result"]

    def tool_result_text(self, call_no: int) -> str:
        return "\n".join(c["text"] for r in self.tool_results(call_no) for c in r["content"])


# ----------------------------------------------------------------------------------------------- helpers
def ask(agent, question: str, customer_id: str | None = None, emit=None, **simulate: bool) -> AgentResponse:
    """Run one request through the agent synchronously (no pytest-asyncio dependency)."""
    return asyncio.run(agent.answer(question, customer_id, SimulateOptions(**simulate), emit=emit))


def read_traces(agent) -> list[dict]:
    path = agent.traces.path
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class _NetworkBlocked:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("offline test suite: a real OpenAI client must never be constructed")


# ----------------------------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="session")
def corpus() -> Corpus:
    return Corpus(CORPUS_DIR)


@pytest.fixture(scope="session")
def retriever(corpus) -> HybridRetriever:
    return HybridRetriever(corpus.chunks, HashingEmbedder(), rrf_k=60, cache_dir=None)


@pytest.fixture(scope="session")
def accounts_data() -> dict[str, dict]:
    return json.loads(ACCOUNTS_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def emb_cache_dir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("emb_cache")


@pytest.fixture(autouse=True)
def offline_env(monkeypatch, tmp_path, emb_cache_dir) -> Path:
    env = {
        "EMBEDDING_BACKEND": "hashing",
        "TOOL_FAILURE_RATE": "0",
        "TOOL_LATENCY_S": "0",
        "TOOL_UPSTREAM_TIMEOUT_S": "0.01",
        "TOOL_DEADLINE_S": "2.5",
        "TOOL_READ_ATTEMPTS": "2",
        "AS_OF_DATE": "2026-10-01",
        "PRIMARY_MODEL": FAKE_MODELS[0],
        "FALLBACK_MODELS": FAKE_MODELS[1],
        "MAX_AGENT_TURNS": "7",
        "MAX_REPAIR_ATTEMPTS": "1",
        "RETRIEVAL_TOP_K": "6",
        "SEARCH_TOOL_TOP_K": "4",
        "RRF_K": "60",
        "TRACE_PATH": str(tmp_path / "traces.jsonl"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("TOOL_SEED", "OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(llm_mod.openai, "AsyncOpenAI", _NetworkBlocked)
    # build_agent writes service requests to TRACE_DIR/service_requests.jsonl and embeddings to CACHE_DIR
    monkeypatch.setattr(main_mod, "TRACE_DIR", tmp_path)
    monkeypatch.setattr(main_mod, "CACHE_DIR", emb_cache_dir)
    return tmp_path


@pytest.fixture
def settings(offline_env):
    return load_settings()


@pytest.fixture
def make_agent(offline_env, monkeypatch):
    """Factory: make_agent(script, models=..., env={...}) -> Agent wired to a FakeLLM (agent.llm)."""

    def _make(script: Iterable = (), *, models: Iterable[str] = FAKE_MODELS, env: dict | None = None, **fake_kw):
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, str(value))
        return main_mod.build_agent(settings=load_settings(), llm=FakeLLM(script, models=models, **fake_kw))

    return _make

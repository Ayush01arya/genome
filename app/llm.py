"""LLM client wrapper for the OpenAI Responses API: primary -> fallback model chain, usage/cost accounting, bounded
concurrency.

The agent keeps its conversation in one neutral block format (text / tool_use / tool_result dicts). This module is
the only place that knows the provider: it translates that history to Responses API input items, calls
`client.responses.create`, and translates the reply back into an `LLMTurn`.

Fallback layers:
  1. Availability (this module): if a model is unavailable (connection error, timeout, 429 after retries, 5xx,
     model not found or not allowed), the same request is sent to the next model in the chain. One model gets at most
     LLM_TIMEOUT_S per call, SDK retries included, so a hung primary leaves time for the fallback.
  2. Refusal: if a model refuses, the request is tried once on the next model.
Any other 4xx (a rejected key, a malformed request) is our mistake: another model would fail the same way, so none is tried.
If no model answers, LLMUnavailable is raised, with the reason per model, and the agent returns a designed safe response.

OpenAI specifics handled here:
  * The API is asked not to store responses (`store=False`), so the model's reasoning comes back encrypted
    (`include=["reasoning.encrypted_content"]`) and is replayed verbatim with the tool results, as OpenAI asks for
    reasoning models between tool calls. A reply is replayed verbatim only to the model that wrote it; another
    model gets it rebuilt from the agent's blocks, without the reasoning.
  * Structured output (`text.format`, strict JSON Schema) is requested together with the function tools. If a
    model rejects that combination with a 400, the request is retried once without the schema, and the schema is
    put in the instructions.
  * The client is created on first use, so the API starts without a key; a missing key is reported as
    LLMUnavailable (the designed "assistant unavailable" response), and the trace says why.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import openai

from .config import Settings, estimate_cost_usd

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")
# incomplete reasons that mean the reply was cut off
_CUT_OFF = {"max_output_tokens", "reasoning_deadline_exceeded"}


class LLMUnavailable(Exception):
    def __init__(self, attempts: list[dict]):
        super().__init__("all models unavailable: " + "; ".join(f"{a['model']}: {a['error']}" for a in attempts))
        self.attempts = attempts


class ModelSkipped(Exception):
    """Raised instead of calling the API when a model is marked down: by a chaos drill, or after it timed out earlier in
    this request."""


class MissingAPIKey(Exception):
    """No OpenAI credentials are configured."""


class OpenAIContent(list):
    """The blocks of one reply in the agent's format, plus the raw output items (and the model that wrote them) for
    verbatim replay."""

    def __init__(self, blocks: list[Any], raw: list[dict], model: str = ""):
        super().__init__(blocks)
        self.raw = raw
        self.model = model


@dataclass
class LLMTurn:
    content: list[Any]                     # blocks appended verbatim to history (OpenAIContent keeps the raw reply)
    text: str
    tool_uses: list[Any]
    stop_reason: str | None                # "tool_use" | "end_turn" | "max_tokens" | "refusal" | other incomplete reason
    model: str
    requested_model: str
    fallback_used: bool
    latency_ms: float
    input_tokens: int = 0                  # uncached prompt tokens
    output_tokens: int = 0                 # reply + reasoning tokens (both billed as output)
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    request_id: str | None = None
    attempts: list[dict] = field(default_factory=list)

    def to_trace(self) -> dict:
        return {
            "model": self.model, "requested_model": self.requested_model, "fallback_used": self.fallback_used,
            "stop_reason": self.stop_reason, "latency_ms": round(self.latency_ms, 1),
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "cache_write_tokens": self.cache_write_tokens, "cache_read_tokens": self.cache_read_tokens,
            "cost_usd": round(self.cost_usd, 6), "request_id": self.request_id, "failed_attempts": self.attempts,
            "tool_calls": [b.name for b in self.tool_uses],
        }


def _get(block: Any, key: str, default: Any = None) -> Any:
    return block.get(key, default) if isinstance(block, dict) else getattr(block, key, default)


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(_get(c, "text", "") for c in content or [] if _get(c, "type") == "text")


def to_openai_input(messages: list[dict], model: str) -> list[dict]:
    """Translate the agent's history to Responses API input items for `model`. Tool results are matched to their
    call by call id (the agent's tool_use id is the OpenAI call_id)."""
    items: list[dict] = []
    for message in messages:
        content = message["content"]
        if message["role"] == "assistant":
            if isinstance(content, OpenAIContent) and content.model == model:
                items.extend(content.raw)      # verbatim: keeps the encrypted reasoning
                continue
            for b in content:                  # rebuilt: written by another model, or not by this module
                if _get(b, "type") == "text" and _get(b, "text"):
                    items.append({"role": "assistant", "content": _get(b, "text")})
                elif _get(b, "type") == "tool_use":
                    items.append({"type": "function_call", "call_id": _get(b, "id"), "name": _get(b, "name"),
                                  "arguments": json.dumps(_get(b, "input") or {})})
            continue
        if isinstance(content, str):
            items.append({"role": "user", "content": content})
            continue
        texts: list[dict] = []
        for b in content:
            if _get(b, "type") == "tool_result":
                items.append({"type": "function_call_output", "call_id": _get(b, "tool_use_id"),
                              "output": _result_text(_get(b, "content"))})
            elif _get(b, "type") == "text":
                texts.append({"type": "input_text", "text": _get(b, "text", "")})
        if texts:
            items.append({"role": "user", "content": texts})
    return items


def to_openai_tools(tools: list[dict]) -> list[dict]:
    """Tool definitions ({name, description, strict, input_schema}) -> Responses API function tools."""
    return [{"type": "function", "name": t["name"], "description": t.get("description", ""),
             "parameters": t["input_schema"], "strict": bool(t.get("strict", False))} for t in tools]


def _system_text(system: list[dict] | str) -> str:
    if isinstance(system, str):
        return system
    return "\n\n".join(_get(b, "text", "") for b in system if _get(b, "type", "text") == "text")


def _stop_reason(resp: Any, has_calls: bool, refused: bool) -> str:
    if resp.status == "incomplete":     # checked first: a cut-off function call has broken arguments
        reason = resp.incomplete_details.reason if resp.incomplete_details else None
        if reason in _CUT_OFF:
            return "max_tokens"
        return "refusal" if reason == "content_filter" else (reason or "incomplete")
    if has_calls:
        return "tool_use"
    return "refusal" if refused else "end_turn"


class LLMClient:
    def __init__(self, settings: Settings, client: Any | None = None):
        self.settings = settings
        self.models = [settings.primary_model, *settings.fallback_models]
        self._client = client
        self._sem = asyncio.Semaphore(settings.llm_concurrency)
        self._schema_with_tools: dict[str, bool] = {}   # False once a model rejected schema + tools together

    @property
    def client(self) -> Any:
        if self._client is None:   # created on first use: the API must start even without a key
            try:
                self._client = openai.AsyncOpenAI(max_retries=self.settings.llm_max_retries,
                                                  timeout=self.settings.llm_timeout_s)
            except openai.OpenAIError as exc:   # the SDK raises this only when no credentials are configured
                raise MissingAPIKey("no API key: set OPENAI_API_KEY") from exc
        return self._client

    def _request(self, model: str, items: list[dict], instructions: str, tools: list[dict], output_schema: dict,
                 with_schema: bool) -> dict:
        if not with_schema:
            instructions += ("\n\nReturn your final reply as one JSON object, with no other text, that matches this "
                             "JSON Schema:\n" + json.dumps(output_schema))
        kwargs: dict[str, Any] = dict(
            model=model, instructions=instructions, input=items, reasoning={"effort": self.settings.effort},
            max_output_tokens=self.settings.max_tokens, store=False, include=["reasoning.encrypted_content"])
        if tools:
            kwargs["tools"] = to_openai_tools(tools)
        if with_schema:
            kwargs["text"] = {"format": {"type": "json_schema", "name": "agent_output", "schema": output_schema,
                                         "strict": True}}
        return kwargs

    async def _send(self, request: dict) -> Any:
        """One call. The time limit covers the SDK's own retries (it retries timeouts too), but not the wait for a slot."""
        async with self._sem:
            return await asyncio.wait_for(self.client.responses.create(**request), self.settings.llm_timeout_s)

    async def _call(self, model: str, items: list[dict], instructions: str, tools: list[dict],
                    output_schema: dict) -> tuple[Any, bool]:
        with_schema = self._schema_with_tools.get(model, True)
        try:
            return await self._send(self._request(model, items, instructions, tools, output_schema, with_schema)), with_schema
        except openai.BadRequestError:
            if not (with_schema and tools):
                raise
        # the model may reject structured output combined with function tools: ask for JSON in the instructions.
        # Only remembered once that retry succeeds, so a 400 with another cause is not misread.
        resp = await self._send(self._request(model, items, instructions, tools, output_schema, False))
        self._schema_with_tools[model] = False
        return resp, False

    async def create(self, *, system: list[dict], messages: list[dict], tools: list[dict], output_schema: dict,
                     down_models: set[str] | None = None) -> LLMTurn:
        attempts: list[dict] = []
        refused_cost = 0.0   # a refused reply is still billed
        down_models = down_models or set()
        instructions = _system_text(system)
        for idx, model in enumerate(self.models):
            t0 = time.perf_counter()
            last = idx == len(self.models) - 1

            def failed(error: str, **extra: Any) -> None:
                attempts.append({"model": model, "error": error,
                                 "latency_ms": round((time.perf_counter() - t0) * 1000, 1), **extra})

            try:
                if model in down_models:
                    raise ModelSkipped(f"{model} is marked down for this request (chaos drill or an earlier timeout)")
                resp, with_schema = await self._call(model, to_openai_input(messages, model), instructions, tools,
                                                     output_schema)
            except MissingAPIKey as exc:
                failed(str(exc))
                raise LLMUnavailable(attempts) from exc
            except (TimeoutError, openai.APITimeoutError):
                failed(f"timed out after {self.settings.llm_timeout_s:g}s", timed_out=True)
                continue
            except openai.AuthenticationError as exc:
                failed("AuthenticationError: OpenAI rejected the API key")   # its message repeats part of the key
                raise LLMUnavailable(attempts) from exc
            except (ModelSkipped, openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError,
                    openai.NotFoundError, openai.PermissionDeniedError) as exc:
                failed(f"{type(exc).__name__}: {str(exc)[:200]}")
                continue
            except openai.APIStatusError as exc:
                failed(f"{type(exc).__name__}: HTTP {exc.status_code}: {str(exc)[:200]}")
                if exc.status_code < 500:
                    raise LLMUnavailable(attempts) from exc
                continue
            latency = (time.perf_counter() - t0) * 1000
            if resp.status == "failed":   # the model failed while answering: same as unavailable
                failed(f"response failed: {_get(resp.error, 'code')}: {str(_get(resp.error, 'message', ''))[:200]}")
                continue
            turn = self._turn(resp, model, idx, latency, attempts, with_schema)
            if turn.stop_reason == "refusal" and self.settings.refusal_fallback and not last:
                failed("refusal: the model declined to answer", cost_usd=round(turn.cost_usd, 6))
                refused_cost += turn.cost_usd
                continue
            turn.cost_usd += refused_cost
            return turn
        raise LLMUnavailable(attempts)

    def _turn(self, resp: Any, model: str, idx: int, latency: float, attempts: list[dict],
              with_schema: bool) -> LLMTurn:
        blocks: list[Any] = []
        tool_uses: list[Any] = []
        answer: list[str] = []
        refused = False
        for item in resp.output:
            if item.type == "function_call":
                try:
                    args = json.loads(item.arguments or "{}")
                except json.JSONDecodeError:   # strict tools make this unlikely; the tool then reports bad input
                    args = {}
                block = SimpleNamespace(type="tool_use", id=item.call_id, name=item.name,
                                        input=args if isinstance(args, dict) else {})
                blocks.append(block)
                tool_uses.append(block)
            elif item.type == "message":
                for part in item.content:
                    if part.type == "refusal":
                        refused = True
                    elif part.type == "output_text":
                        blocks.append(SimpleNamespace(type="text", text=part.text))
                        if getattr(item, "phase", None) != "commentary":   # progress notes are not the answer
                            answer.append(part.text)
        text = "".join(answer)
        if not with_schema:
            text = _FENCE_RE.sub("", text)
        # dumped the way the SDK itself serialises a model passed back as input
        raw = [item.model_dump(mode="json", by_alias=True, exclude_unset=True) for item in resp.output]
        usage = resp.usage
        details = usage.input_tokens_details if usage else None
        cached = (_get(details, "cached_tokens", 0) or 0) if details else 0
        written = (_get(details, "cache_write_tokens", 0) or 0) if details else 0
        tin = max((usage.input_tokens if usage else 0) - cached - written, 0)
        tout = usage.output_tokens if usage else 0     # includes reasoning tokens
        return LLMTurn(
            content=OpenAIContent(blocks, raw, model), text=text, tool_uses=tool_uses,
            stop_reason=_stop_reason(resp, bool(tool_uses), refused), model=model, requested_model=self.models[0],
            fallback_used=idx > 0, latency_ms=latency,
            input_tokens=tin, output_tokens=tout, cache_write_tokens=written, cache_read_tokens=cached,
            cost_usd=estimate_cost_usd(model, tin, tout, written, cached),
            request_id=getattr(resp, "_request_id", None) or resp.id, attempts=attempts,
        )

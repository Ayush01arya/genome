"""LLMClient (OpenAI Responses API) fallback chain, history translation and cost accounting.

The real openai SDK is used, but its HTTP client is an `httpx2.MockTransport` that plays a scripted Responses
endpoint: every request is really serialised by the SDK and every reply really parsed, with no network.
conftest replaces `openai.AsyncOpenAI` with a class that refuses to be constructed, so the real class is captured
here at import time and only ever pointed at the mock transport.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx2
import openai
import pytest

import app.llm as llm_mod
import app.main as main_mod
from app.config import PRICING_USD_PER_MTOK, estimate_cost_usd, load_settings
from app.llm import LLMClient, LLMUnavailable, to_openai_input
from conftest import ask, cite, claim, llm_output, read_traces

RealClient = openai.AsyncOpenAI     # captured before conftest's autouse fixture blocks it
PRIMARY, FALLBACK = "gpt-6.2-sol", "gpt-6.1-terra"
SCHEMA = {"type": "object", "properties": {"outcome": {"type": "string"}}, "required": ["outcome"],
          "additionalProperties": False}
TOOLS = [{"name": "get_account_state", "description": "Fetch the account.", "strict": True,
          "input_schema": {"type": "object", "properties": {"customer_id": {"type": "string"}},
                           "required": ["customer_id"], "additionalProperties": False}}]
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ENCRYPTED-REASONING-1"}


def reply(output: list[dict], *, status: str = "completed", incomplete: str | None = None, inp: int = 1000,
          cached: int = 600, written: int = 100, out: int = 150, failed: dict | None = None) -> dict:
    return {"id": "resp_test_1", "object": "response", "created_at": 1766100000, "model": "gpt-snapshot-2026-11-01",
            "status": "failed" if failed else status, "error": failed,
            "incomplete_details": {"reason": incomplete} if incomplete else None, "output": output,
            "usage": {"input_tokens": inp, "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
                      "output_tokens": out, "output_tokens_details": {"reasoning_tokens": 50},
                      "total_tokens": inp + out}}


def message(text: str, phase: str | None = None) -> dict:
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}
    return {**item, "phase": phase} if phase else item


def function_call(name: str, args: dict, call_id: str = "call_1") -> dict:
    return {"type": "function_call", "id": "fc_1", "call_id": call_id, "name": name, "arguments": json.dumps(args),
            "status": "completed"}


def error(code: int, message: str = "error", type_: str = "server_error") -> tuple[int, dict]:
    return code, {"error": {"message": message, "type": type_, "code": None, "param": None}}


ANSWER = reply([REASONING, message('{"outcome": "answer"}')])
CALL = reply([REASONING, function_call("get_account_state", {"customer_id": "CUST-2000"})])
REFUSAL = reply([{"type": "message", "id": "msg_r", "role": "assistant", "status": "completed",
                  "content": [{"type": "refusal", "refusal": "I can't help with that."}]}])


class OpenAIServer:
    """Scripted /v1/responses endpoint. behaviour: model -> reply | (status, body) | exception | list of those."""

    def __init__(self, behaviour: dict):
        self.behaviour = behaviour
        self.requests: list[dict] = []

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path.endswith("/responses")
        body = json.loads(request.content)
        self.requests.append({"model": body["model"], "body": body})
        step = self.behaviour[body["model"]]
        if isinstance(step, list):
            step = step.pop(0)
        if isinstance(step, BaseException):
            raise step
        status, payload = step if isinstance(step, tuple) else (200, step)
        return httpx2.Response(status, json=payload, headers={"x-request-id": "req_test_1"})

    def client(self):
        return RealClient(api_key="test-key", base_url="https://api.openai.invalid/v1", max_retries=0,
                          http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle)))

    @property
    def models_called(self) -> list[str]:
        return [r["model"] for r in self.requests]


@pytest.fixture
def llm_settings(monkeypatch):
    monkeypatch.setenv("PRIMARY_MODEL", PRIMARY)
    monkeypatch.setenv("FALLBACK_MODELS", FALLBACK)
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    return load_settings


def call(llm: LLMClient, *, messages=None, tools=(), **kw):
    return asyncio.run(llm.create(system=[{"type": "text", "text": "sys prompt", "cache_control": {"type": "ephemeral"}}],
                                  messages=messages or [{"role": "user", "content": "q"}], tools=list(tools),
                                  output_schema=SCHEMA, **kw))


def _history_after(first, result='{"ok": true}'):
    [use] = first.tool_uses
    return [{"role": "user", "content": "q"}, {"role": "assistant", "content": first.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use.id, "is_error": False,
                                          "content": [{"type": "text", "text": result}]}]}]


# ------------------------------------------------------------------------------------------ request and reply
def test_request_shape_usage_and_cost(llm_settings):
    server = OpenAIServer({PRIMARY: ANSWER})
    turn = call(LLMClient(llm_settings(), client=server.client()), tools=TOOLS)
    body = server.requests[0]["body"]
    assert body["instructions"] == "sys prompt" and body["input"] == [{"role": "user", "content": "q"}]
    # the API is asked not to store the response; reasoning comes back encrypted so it can be replayed
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert body["reasoning"] == {"effort": "medium"} and body["max_output_tokens"] == 16000
    assert body["text"]["format"] == {"type": "json_schema", "name": "agent_output", "schema": SCHEMA, "strict": True}
    assert body["tools"] == [{"type": "function", "name": "get_account_state", "description": "Fetch the account.",
                              "parameters": TOOLS[0]["input_schema"], "strict": True}]
    assert "temperature" not in body and "previous_response_id" not in body
    # cached and cache-write tokens are part of input_tokens; reasoning is part of output_tokens
    assert turn.text == '{"outcome": "answer"}' and turn.stop_reason == "end_turn" and turn.tool_uses == []
    assert (turn.input_tokens, turn.output_tokens, turn.cache_write_tokens, turn.cache_read_tokens) == (300, 150, 100, 600)
    assert turn.cost_usd == pytest.approx(estimate_cost_usd(PRIMARY, 300, 150, 100, 600))
    assert (turn.model, turn.requested_model, turn.fallback_used) == (PRIMARY, PRIMARY, False)
    assert turn.request_id == "req_test_1" and turn.attempts == []


@pytest.mark.parametrize("failure", [
    error(503, "The model is overloaded."), error(500), error(429, "Rate limit reached", "rate_limit_error"),
    error(429, "You exceeded your current quota", "insufficient_quota"),
    error(404, "The model does not exist", "invalid_request_error"),
    httpx2.ConnectError("connection refused"), httpx2.ReadTimeout("timed out"),
], ids=["503", "500", "429", "429_no_credit", "404_model", "connection", "timeout"])
def test_unavailable_primary_falls_back(llm_settings, failure):
    server = OpenAIServer({PRIMARY: failure, FALLBACK: ANSWER})
    turn = call(LLMClient(llm_settings(), client=server.client()))
    assert (turn.model, turn.requested_model, turn.fallback_used) == (FALLBACK, PRIMARY, True)
    assert [a["model"] for a in turn.attempts] == [PRIMARY]
    assert turn.cost_usd == pytest.approx(estimate_cost_usd(FALLBACK, 300, 150, 100, 600))
    assert server.models_called == [PRIMARY, FALLBACK]


def test_a_failed_response_counts_as_unavailable(llm_settings):
    server = OpenAIServer({PRIMARY: reply([], failed={"code": "server_error", "message": "boom"}), FALLBACK: ANSWER})
    turn = call(LLMClient(llm_settings(), client=server.client()))
    assert turn.model == FALLBACK and "response failed: server_error" in turn.attempts[0]["error"]


@pytest.mark.parametrize("failure, reason", [
    (error(400, "bad parameter", "invalid_request_error"), "BadRequestError: HTTP 400"),
    (error(422, "bad field", "invalid_request_error"), "UnprocessableEntityError: HTTP 422"),
    (error(401, "Incorrect API key provided: sk-abc***wxyz", "invalid_request_error"), "OpenAI rejected the API key"),
], ids=["400", "422", "401"])
def test_our_own_mistake_is_reported_as_unavailable_and_not_tried_on_another_model(llm_settings, failure, reason):
    server = OpenAIServer({PRIMARY: failure, FALLBACK: ANSWER})
    with pytest.raises(LLMUnavailable) as info:
        call(LLMClient(llm_settings(), client=server.client()))
    assert server.models_called == [PRIMARY]
    assert reason in str(info.value) and "sk-" not in str(info.value), "the reason is kept, the key is not"


def test_a_model_this_project_may_not_use_falls_back(llm_settings):
    server = OpenAIServer({PRIMARY: error(403, "Project does not have access to model", "invalid_request_error"),
                           FALLBACK: ANSWER})
    assert call(LLMClient(llm_settings(), client=server.client())).model == FALLBACK


@pytest.mark.parametrize("failure", [error(401, "Incorrect API key provided: sk-abc***wxyz"), error(400, "bad parameter")],
                         ids=["401", "400"])
def test_a_rejected_request_reaches_the_customer_as_the_designed_response_and_leaves_a_trace(llm_settings, failure):
    server = OpenAIServer({PRIMARY: failure, FALLBACK: ANSWER})
    agent = main_mod.build_agent(llm_settings(), LLMClient(llm_settings(), client=server.client()))
    resp = ask(agent, "What is the markup abroad?", "CUST-2007")
    assert resp.status == "degraded_llm_unavailable" and resp.routing.queue == "GENERAL"
    [trace] = read_traces(agent)
    assert trace["errors"] and "sk-" not in json.dumps(trace)


class HangingClient:
    """The primary accepts the request and never answers; the fallback works."""

    def __init__(self, server):
        self.called, self.real = [], server.client()
        self.responses = self

    async def create(self, **request):
        self.called.append(request["model"])
        if request["model"] == PRIMARY:
            await asyncio.sleep(60)
        return await self.real.responses.create(**request)


def test_a_hung_primary_falls_back_within_the_request_deadline_and_is_tried_once(monkeypatch, llm_settings):
    monkeypatch.setenv("LLM_TIMEOUT_S", "0.2")
    out = json.dumps(llm_output(answer="The markup is 3.5% [C1].", claims=[claim(
        "C1", "The markup is 3.5%.", cite("POL-FEE-007", "Body", "Foreign currency markup | 3.5%"))]))
    server = OpenAIServer({FALLBACK: [reply([function_call("search_policy", {"query": "markup"}, "call_1")]),
                                      reply([message(out)])]})
    client = HangingClient(server)
    agent = main_mod.build_agent(llm_settings(), LLMClient(llm_settings(), client=client))
    resp = ask(agent, "What is the markup abroad?", "CUST-2007")
    assert (resp.status, resp.model, resp.fallback_used) == ("answered", FALLBACK, True)
    # two turns, but only the first one waits for the primary
    assert client.called == [PRIMARY, FALLBACK, FALLBACK]
    [trace] = read_traces(agent)
    assert "timed out after 0.2s" in trace["llm_calls"][0]["failed_attempts"][0]["error"]


def test_by_default_both_models_can_time_out_before_the_request_deadline(monkeypatch):
    for name in ("LLM_TIMEOUT_S", "REQUEST_DEADLINE_S"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings()
    assert 2 * s.llm_timeout_s < s.request_deadline_s


def test_chaos_drill_skips_down_models_without_calling_them(llm_settings):
    server = OpenAIServer({PRIMARY: ANSWER, FALLBACK: ANSWER})
    turn = call(LLMClient(llm_settings(), client=server.client()), down_models={PRIMARY})
    assert turn.model == FALLBACK and turn.fallback_used is True
    assert server.models_called == [FALLBACK] and "ModelSkipped" in turn.attempts[0]["error"]


def test_all_models_down_raises_llm_unavailable(llm_settings):
    server = OpenAIServer({PRIMARY: ANSWER, FALLBACK: ANSWER})
    with pytest.raises(LLMUnavailable) as info:
        call(LLMClient(llm_settings(), client=server.client()), down_models={PRIMARY, FALLBACK})
    assert [a["model"] for a in info.value.attempts] == [PRIMARY, FALLBACK] and server.models_called == []


# ------------------------------------------------------------------------------------------ refusals and cut-offs
@pytest.mark.parametrize("refused", [REFUSAL, reply([], status="incomplete", incomplete="content_filter")],
                         ids=["refusal_part", "content_filter"])
def test_a_refusal_is_retried_once_on_the_next_model(llm_settings, refused):
    server = OpenAIServer({PRIMARY: refused, FALLBACK: ANSWER})
    turn = call(LLMClient(llm_settings(), client=server.client()))
    assert turn.model == FALLBACK and turn.stop_reason == "end_turn"
    assert "refusal" in turn.attempts[0]["error"]
    # the refused call was billed too, so it is added to the turn's cost
    assert turn.cost_usd == pytest.approx(estimate_cost_usd(PRIMARY, 300, 150, 100, 600)
                                          + estimate_cost_usd(FALLBACK, 300, 150, 100, 600))


def test_a_refusal_with_the_fallback_switched_off_is_returned_as_a_refusal(llm_settings, monkeypatch):
    monkeypatch.setenv("REFUSAL_FALLBACK", "false")
    server = OpenAIServer({PRIMARY: REFUSAL})
    turn = call(LLMClient(llm_settings(), client=server.client()))
    assert turn.stop_reason == "refusal" and server.models_called == [PRIMARY]


@pytest.mark.parametrize("output", [[message('{"outc')], [function_call("get_account_state", {})]],
                         ids=["text", "function_call"])
def test_a_cut_off_reply_is_reported_as_max_tokens(llm_settings, output):
    server = OpenAIServer({PRIMARY: reply(output, status="incomplete", incomplete="max_output_tokens")})
    assert call(LLMClient(llm_settings(), client=server.client())).stop_reason == "max_tokens"


def test_progress_notes_are_not_part_of_the_answer(llm_settings):
    server = OpenAIServer({PRIMARY: reply([message("Checking the fee schedule.", "commentary"),
                                           message('{"outcome": "answer"}', "final_answer")])})
    assert call(LLMClient(llm_settings(), client=server.client())).text == '{"outcome": "answer"}'


# ------------------------------------------------------------------------------------------ tools and history
def test_function_call_round_trip_replays_the_encrypted_reasoning(llm_settings):
    server = OpenAIServer({PRIMARY: [CALL, ANSWER]})
    llm = LLMClient(llm_settings(), client=server.client())
    first = call(llm, tools=TOOLS)
    assert first.stop_reason == "tool_use" and first.text == ""
    [use] = first.tool_uses
    assert (use.id, use.name, use.input) == ("call_1", "get_account_state", {"customer_id": "CUST-2000"})
    assert first.to_trace()["tool_calls"] == ["get_account_state"]
    call(llm, messages=_history_after(first, '{"current_limit": 120000}'), tools=TOOLS)
    sent = server.requests[1]["body"]["input"]
    assert sent[0] == {"role": "user", "content": "q"}
    assert sent[1] == REASONING                        # replayed verbatim, encrypted content included
    assert sent[2]["type"] == "function_call" and sent[2]["call_id"] == "call_1" and sent[2]["id"] == "fc_1"
    assert sent[3] == {"type": "function_call_output", "call_id": "call_1", "output": '{"current_limit": 120000}'}


def test_another_models_reasoning_is_not_replayed_to_a_fallback(llm_settings):
    # turn 1 is written by the primary; in turn 2 the primary is overloaded, so the fallback gets the history
    # rebuilt from the agent's blocks: no reasoning item and no item ids that would point at the primary's reply
    server = OpenAIServer({PRIMARY: [CALL, error(503)], FALLBACK: [ANSWER]})
    llm = LLMClient(llm_settings(), client=server.client())
    first = call(llm, tools=TOOLS)
    assert first.content.model == PRIMARY
    second = call(llm, messages=_history_after(first), tools=TOOLS)
    assert second.model == FALLBACK and server.models_called == [PRIMARY, PRIMARY, FALLBACK]
    assert server.requests[1]["body"]["input"][1]["type"] == "reasoning"       # the primary got its own reasoning
    fallback_input = server.requests[2]["body"]["input"]
    assert [i.get("type", "message") for i in fallback_input] == ["message", "function_call", "function_call_output"]
    assert fallback_input[1] == {"type": "function_call", "call_id": "call_1", "name": "get_account_state",
                                 "arguments": '{"customer_id": "CUST-2000"}'}


def test_history_in_the_agents_block_format_translates_to_input_items():
    tool_use = SimpleNamespace(type="tool_use", id="toolu_1", name="search_policy", input={"query": "fees"})
    items = to_openai_input([
        {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [SimpleNamespace(type="text", text="Let me check."), tool_use]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
                                      "content": [{"type": "text", "text": "Rejected"}]}]},
        {"role": "user", "content": "Your reply was not valid JSON."},
    ], PRIMARY)
    assert items == [
        {"role": "user", "content": [{"type": "input_text", "text": "q"}]},
        {"role": "assistant", "content": "Let me check."},
        {"type": "function_call", "call_id": "toolu_1", "name": "search_policy", "arguments": '{"query": "fees"}'},
        {"type": "function_call_output", "call_id": "toolu_1", "output": "Rejected"},
        {"role": "user", "content": "Your reply was not valid JSON."},
    ]


def test_schema_with_tools_rejected_is_retried_without_the_schema_and_remembered(llm_settings):
    fenced = reply([message('```json\n{"outcome": "answer"}\n```')])
    server = OpenAIServer({PRIMARY: [error(400, "text.format with tools", "invalid_request_error"), fenced, fenced]})
    llm = LLMClient(llm_settings(), client=server.client())
    turn = call(llm, tools=TOOLS)
    assert turn.text == '{"outcome": "answer"}'
    retry = server.requests[1]["body"]
    assert "text" not in retry and "JSON Schema" in retry["instructions"]
    call(llm, tools=TOOLS)
    assert "text" not in server.requests[2]["body"] and len(server.requests) == 3


def test_a_bad_request_that_fails_again_without_the_schema_is_not_blamed_on_the_schema(llm_settings):
    bad = error(400, "bad", "invalid_request_error")
    server = OpenAIServer({PRIMARY: [bad, bad]})
    llm = LLMClient(llm_settings(), client=server.client())
    with pytest.raises(LLMUnavailable, match="BadRequestError"):
        call(llm, tools=TOOLS)
    assert llm._schema_with_tools == {}


# ------------------------------------------------------------------------------------------ setup and cost
def test_a_missing_api_key_is_a_designed_unavailable_response(llm_settings, monkeypatch):
    monkeypatch.setattr(llm_mod.openai, "AsyncOpenAI", RealClient)
    llm = LLMClient(llm_settings())       # no key in the environment: creating the client must not fail here
    with pytest.raises(LLMUnavailable, match="OPENAI_API_KEY"):
        call(llm)


def test_no_real_client_is_created_until_a_request_and_none_in_tests(llm_settings):
    llm = LLMClient(llm_settings())
    with pytest.raises(RuntimeError, match="offline test suite"):
        call(llm)


def test_unknown_model_cost_is_never_under_reported():
    worst = max(estimate_cost_usd(m, 1_000_000, 1_000_000) for m in PRICING_USD_PER_MTOK)
    assert estimate_cost_usd("some-future-model", 1_000_000, 1_000_000) == pytest.approx(worst)


def test_defaults_are_openai_models_with_known_prices(monkeypatch):
    for key in ("PRIMARY_MODEL", "FALLBACK_MODELS"):
        monkeypatch.delenv(key, raising=False)
    s = load_settings()
    assert (s.primary_model, s.fallback_models) == (PRIMARY, (FALLBACK,))
    assert {s.primary_model, *s.fallback_models} <= set(PRICING_USD_PER_MTOK)


# ------------------------------------------------------------------------------------------ the whole agent
def test_the_agent_runs_end_to_end_on_the_real_sdk(llm_settings):
    """Real agent, real LLMClient, real SDK, scripted Responses endpoint: a tool call, then a validated answer."""
    final = llm_output(answer="The foreign currency markup is 3.5% [C1].",
                       claims=[claim("C1", "The foreign currency markup is 3.5%.",
                                     cite("POL-FEE-007", "Body", "Foreign currency markup | 3.5%"))])
    search = reply([REASONING, function_call("search_policy", {"query": "foreign currency markup"})])
    server = OpenAIServer({PRIMARY: [search, reply([REASONING, message(json.dumps(final))])]})
    agent = main_mod.build_agent(settings=llm_settings(), llm=LLMClient(llm_settings(), client=server.client()))
    resp = ask(agent, "What is the foreign currency markup?")
    assert resp.outcome == "answer" and resp.status == "answered", resp.answer
    assert [c.valid for c in resp.claims] == [True] and "3.5%" in resp.answer
    assert [t.name for t in resp.tools_called] == ["search_policy"] and resp.model == PRIMARY
    second = server.requests[1]["body"]["input"]
    assert second[1] == REASONING and second[2]["name"] == "search_policy"
    assert second[3]["type"] == "function_call_output" and second[3]["call_id"] == "call_1"
    assert resp.usage.cost_usd > 0

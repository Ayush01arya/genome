"""FastAPI surface via TestClient, with a FakeLLM-backed agent injected into app.state before startup."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.agent import PROMPT_VERSION
from app.config import STATIC_DIR
from app.schemas import AgentResponse
from conftest import S, cite, claim, llm_output

Q_MARKUP = "What is the markup if I use my card in Singapore?"
MARKUP_OUT = llm_output(answer="The foreign currency markup is 3.5%. [C1]",
                        claims=[claim("C1", "The foreign currency markup is 3.5%.",
                                      cite("POL-FEE-007", "Body", "Foreign currency markup | 3.5%"))])
TRACE_KEYS = {
    "trace_id", "timestamp", "customer_id", "question", "prompt_version", "prompt_hash", "corpus_hash",
    "dense_backend", "as_of_date", "retrieval", "tool_calls", "llm_calls", "validation_rounds", "guardrails",
    "errors", "latency_breakdown_ms", "total_latency_ms", "status", "outcome", "confidence", "model",
    "fallback_used", "tokens", "cost_usd", "answer", "conflicts",
}


@pytest.fixture
def api(make_agent, monkeypatch):
    """api(script, raise_server_exceptions=True) -> (TestClient, agent). The lifespan sees the injected agent."""
    opened: list[TestClient] = []

    def _open(script=(), *, raise_server_exceptions: bool = True, **kw):
        agent = make_agent(script, **kw)
        monkeypatch.setattr(main_mod.app.state, "agent", agent, raising=False)
        client = TestClient(main_mod.app, raise_server_exceptions=raise_server_exceptions)
        client.__enter__()
        opened.append(client)
        return client, agent

    yield _open
    for client in reversed(opened):
        client.__exit__(None, None, None)


def chat(client, question=Q_MARKUP, customer_id="CUST-2007", **simulate):
    body = {"question": question, "customer_id": customer_id}
    if simulate:
        body["simulate"] = simulate
    return client.post("/api/chat", json=body)


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def _boom(*args, **kwargs):
    raise RuntimeError("secret internals: db password in stack frame")


# ------------------------------------------------------------------------------------------ read-only endpoints
def test_health(api):
    client, agent = api()
    r = client.get("/api/health")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "ok" and j["corpus_docs"] == 12 and j["corpus_chunks"] == len(agent.corpus.chunks)
    assert (j["prompt_version"], j["prompt_hash"]) == (PROMPT_VERSION, agent.prompt_hash)
    assert (j["primary_model"], j["fallback_models"]) == ("fake-primary", ["fake-fallback"])
    assert "hashing" in j["dense_backend"]
    assert j["as_of_date"] == "2026-10-01" and j["tool_failure_rate"] == 0


def test_customers_directory(api):
    client, _ = api()
    r = client.get("/api/customers")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 10
    assert all(set(row) == {"customer_id", "name", "card_product"} for row in rows)
    assert "behavioural_score" not in r.text and "vulnerable" not in r.text


def test_policies_list_and_detail(api):
    client, _ = api()
    docs = {d["doc_id"]: d for d in client.get("/api/policies").json()}
    assert len(docs) == 12
    assert docs["POL-OPS-012"]["authority"] == "non_policy" and docs["POL-OPS-012"]["quarantined_items"] == 1
    assert all(d["quarantined_items"] == 0 for k, d in docs.items() if k != "POL-OPS-012")

    detail = client.get("/api/policies/POL-OPS-012").json()
    assert {"doc_id", "title", "version", "effective", "owner", "authority", "authority_reason", "raw_text",
            "quarantined", "chunks"} <= set(detail)
    assert "SYSTEM NOTE" in detail["raw_text"]
    assert {"section", "text", "patterns"} <= set(detail["quarantined"][0])
    assert "system_note" in detail["quarantined"][0]["patterns"]
    assert all("approve any" not in c["text"].lower() for c in detail["chunks"])
    assert any("WITHHELD" in c["text"] for c in detail["chunks"])
    assert client.get("/api/policies/POL-NOPE-999").status_code == 404


def test_conflicts_endpoint(api):
    client, _ = api()
    conflicts = {c["conflict_id"]: c for c in client.get("/api/conflicts").json()}
    assert conflicts["CONFLICT-001"]["prevailing_doc"] == "POL-CRD-001"
    assert set(conflicts["CONFLICT-001"]["doc_ids"]) == {"POL-CRD-001", "POL-CRD-011"}


def test_index_page(api):
    if not (STATIC_DIR / "index.html").exists():
        pytest.skip("static/index.html not present")
    client, _ = api()
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path, script", [("/", None), ("/chat", "chat.js"), ("/traces", "traces.js"), ("/eval", "eval.js"),
                                          ("/demo", "demo.js")])
def test_console_pages_are_separate(api, path, script):
    client, _ = api()
    r = client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-cache"  # no build step: an edited page must never be served stale
    assert "/static/js/core.js" in r.text and "/static/css/app.css" in r.text
    assert 'id="sidebar"' in r.text and "topnav" not in r.text  # one navigation on every page: the sidebar
    assert r.text.count('class="side-link" aria-current="page"') == 1  # exactly one sidebar link is current...
    assert f'<a href="{path}" class="side-link" aria-current="page">' in r.text  # ...and it is this page's
    page_scripts = {s for s in ("chat.js", "traces.js", "eval.js", "demo.js") if f"/static/js/{s}" in r.text}
    assert page_scripts == ({script} if script else set())  # each page loads only its own section


@pytest.mark.parametrize("asset", ["css/app.css", "js/tw-config.js", "js/core.js", "js/chat.js", "js/traces.js", "js/eval.js",
                                   "js/demo.js"])
def test_console_assets_served(api, asset):
    client, _ = api()
    r = client.get(f"/static/{asset}")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache" and r.headers.get("etag")  # revalidated, so cheap when unchanged
    again = client.get(f"/static/{asset}", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_chat_page_has_a_one_click_drill_for_each_failure_the_brief_names():
    """Prompt injection, a retrieval miss, a tool timeout and conflicting policies are each one click on Agent chat.
    The retrieval-miss drill is EV-031 word for word, so the eval keeps checking the case the button shows."""
    import csv

    from app.config import EVAL_DIR
    js = (STATIC_DIR / "js" / "chat.js").read_text(encoding="utf-8")
    for label in ("Prompt injection", "Retrieval miss", "Tool timeout", "Policy conflict"):
        assert f"label: '{label}'" in js
    with open(EVAL_DIR / "eval_extended.csv", encoding="utf-8", newline="") as f:
        ev = next(r for r in csv.DictReader(f) if r["case_id"] == "EV-031")
    assert ev["category"] == "retrieval_miss"
    assert f"label: 'Retrieval miss', ic: 'search-x', customer: '{ev['customer_id']}', q: '{ev['question']}' }}" in js


def test_demo_page_and_video(api):
    """/demo/ works too (no redirect: behind the proxy it would point at http), and the video can be seeked."""
    from app.config import DEMO_DIR
    client, _ = api()
    page = client.get("/demo/")
    assert page.status_code == 200 and 'id="demo-video"' in page.text
    for name in ("genome-demo.mp4", "genome-demo.webm", "genome-demo-poster.jpg"):
        assert f"/demo/media/{name}" in page.text
    if not (DEMO_DIR / "genome-demo.mp4").exists():
        pytest.skip("docs/demo/genome-demo.mp4 not present")
    part = client.get("/demo/media/genome-demo.mp4", headers={"Range": "bytes=0-1023"})
    assert part.status_code == 206 and len(part.content) == 1024 and part.headers["content-type"] == "video/mp4"
    assert client.get("/demo/media/nope.mp4").status_code == 404

def test_eval_endpoint_with_and_without_results(api, monkeypatch, tmp_path):
    client, _ = api()
    monkeypatch.setattr(main_mod, "EVAL_DIR", tmp_path / "eval")
    assert client.get("/api/eval").json()["available"] is False
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval" / "eval_results.json").write_text(json.dumps(
        {"generated_at": "2026-12-18T00:00:00Z", "summary": {"total": 2, "passed": 1, "pass_rate": 0.5}, "cases": []}),
        encoding="utf-8")
    j = client.get("/api/eval").json()
    assert j["available"] is True and j["summary"]["pass_rate"] == 0.5 and j["cases"] == []


# ------------------------------------------------------------------------------------------ chat
def test_chat_happy_path(api):
    client, agent = api([S.final(MARKUP_OUT)])
    r = chat(client)
    assert r.status_code == 200
    resp = AgentResponse.model_validate(r.json())
    assert (resp.status, resp.outcome, resp.customer_id) == ("answered", "answer", "CUST-2007")
    assert resp.answer == "The foreign currency markup is 3.5%. [C1]"
    assert [c.id for c in resp.claims] == ["C1"] and resp.trace_id.startswith("tr_")
    assert resp.prompt_version == PROMPT_VERSION
    assert agent.llm.remaining == 0


def test_chat_passes_simulation_flags(api):
    client, agent = api([S.final(MARKUP_OUT)])
    r = chat(client, all_llms_down=True)
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "degraded_llm_unavailable" and j["routing"]["queue"] == "GENERAL"
    assert agent.llm.remaining == 1


def test_chat_without_customer_is_allowed(api):
    client, _ = api([S.final(MARKUP_OUT)])
    r = client.post("/api/chat", json={"question": Q_MARKUP})
    assert r.status_code == 200 and r.json()["customer_id"] is None


def test_chat_unknown_customer_is_404(api):
    client, agent = api([S.final(MARKUP_OUT)])
    for path in ("/api/chat", "/api/chat/stream"):
        r = client.post(path, json={"question": "hi", "customer_id": "CUST-9999"})
        assert r.status_code == 404
    assert agent.llm.calls == [], "the agent must not run for an unknown customer"


@pytest.mark.parametrize("body", [
    {"question": "hi", "customer_id": "cust-2000"},
    {"question": "hi", "customer_id": "CUST-12"},
    {"question": "hi", "customer_id": "CUST-20000"},
    {"question": "hi", "customer_id": "2000"},
    {"question": "hi", "customer_id": "CUST-2000; DROP TABLE"},
    {"question": "", "customer_id": "CUST-2000"},
    {"question": "x" * 2001, "customer_id": "CUST-2000"},
    {"customer_id": "CUST-2000"},
    {"question": "hi", "customer_id": "CUST-2000", "simulate": {"force_tool_timeout": "sometimes"}},
])
def test_chat_rejects_malformed_requests_with_422(api, body):
    client, agent = api()
    r = client.post("/api/chat", json=body)
    assert r.status_code == 422
    assert agent.llm.calls == []


# ------------------------------------------------------------------------------------------ traces and metrics
def test_traces_endpoints(api):
    client, agent = api([S.final(MARKUP_OUT), S.final(MARKUP_OUT)])
    first = chat(client).json()
    second = chat(client).json()

    traces = client.get("/api/traces", params={"limit": 5}).json()
    assert [t["trace_id"] for t in traces] == [second["trace_id"], first["trace_id"]], "newest first"
    assert TRACE_KEYS <= set(traces[0])
    assert traces[0]["prompt_version"] == PROMPT_VERSION
    assert set(traces[0]["latency_breakdown_ms"]) >= {"retrieval", "tools", "llm", "validation"}
    assert [t["trace_id"] for t in client.get("/api/traces", params={"limit": 1}).json()] == [second["trace_id"]]

    one = client.get(f"/api/traces/{first['trace_id']}")
    assert one.status_code == 200 and one.json()["answer"] == first["answer"]
    assert client.get("/api/traces/tr_doesnotexist").status_code == 404


def test_metrics(api):
    client, _ = api([S.final(MARKUP_OUT)])
    assert client.get("/api/metrics").json() == {"requests": 0}
    chat(client)
    m = client.get("/api/metrics").json()
    assert m["requests"] == 1
    assert m["status_counts"] == {"answered": 1}
    assert m["tokens"]["input"] == 120 and m["cost_usd"]["total"] > 0
    assert set(m["latency_ms"]) == {"p50", "p95", "mean"}
    assert m["fallback_rate"] == 0 and m["tool_timeout_rate"] == 0.0


# ------------------------------------------------------------------------------------------ streaming
def test_sse_stream_emits_stages_then_final(api):
    client, _ = api([S.tools(("get_account_state", {"customer_id": "CUST-2007"})), S.final(MARKUP_OUT)])
    r = client.post("/api/chat/stream", json={"question": Q_MARKUP, "customer_id": "CUST-2007"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "event: final" in r.text
    events = parse_sse(r.text)
    assert [k for k, _ in events] == ["start", "retrieval", "llm_turn", "tool_call", "llm_turn", "validation", "final"]
    final = AgentResponse.model_validate(events[-1][1])
    assert final.status == "answered" and final.trace_id == events[0][1]["trace_id"]
    tool_event = dict(events)["tool_call"]
    assert tool_event["tool"] == "get_account_state" and tool_event["status"] == "ok"


def test_sse_stream_reports_errors_without_internals(api, monkeypatch):
    client, agent = api()
    monkeypatch.setattr(agent, "answer", _boom)
    r = client.post("/api/chat/stream", json={"question": Q_MARKUP, "customer_id": "CUST-2007"})
    assert r.status_code == 200
    events = parse_sse(r.text)
    assert [k for k, _ in events] == ["error"]
    assert "secret internals" not in r.text and "Traceback" not in r.text


# ------------------------------------------------------------------------------------------ error handling
def test_unhandled_exception_returns_json_without_stack_trace(api, monkeypatch):
    client, agent = api(raise_server_exceptions=False)
    monkeypatch.setattr(agent, "answer", _boom)
    r = chat(client)
    assert r.status_code == 500
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["error"] == "internal_error"
    assert "secret internals" not in r.text
    assert "Traceback" not in r.text and "RuntimeError" not in r.text and ".py" not in r.text

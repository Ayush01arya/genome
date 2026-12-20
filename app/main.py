"""FastAPI service: agent API, SSE stage streaming, traces/metrics, policy viewer, eval results, dashboard."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from .agent import PROMPT_VERSION, Agent  # noqa: E402
from .config import (ACCOUNTS_PATH, CACHE_DIR, CORPUS_DIR, DEMO_DIR, EVAL_DIR, STATIC_DIR, TRACE_DIR, Settings,  # noqa: E402
                     load_settings)
from .corpus import Corpus  # noqa: E402
from .llm import LLMClient  # noqa: E402
from .retrieval import HybridRetriever, build_embedder  # noqa: E402
from .schemas import AgentResponse, ChatRequest  # noqa: E402
from .tools import AccountService, ServiceRequestService  # noqa: E402
from .tracing import TraceStore  # noqa: E402

log = logging.getLogger("genome.api")


def build_agent(settings: Settings | None = None, llm: LLMClient | None = None) -> Agent:
    settings = settings or load_settings()
    corpus = Corpus(CORPUS_DIR)
    corpus.require_rules()
    retriever = HybridRetriever(corpus.chunks, build_embedder(settings.embedding_backend, settings.embedding_model, CACHE_DIR),
                                rrf_k=settings.rrf_k, cache_dir=CACHE_DIR)
    accounts = AccountService(ACCOUNTS_PATH, latency_s=settings.tool_latency_s, failure_rate=settings.tool_failure_rate,
                              upstream_timeout_s=settings.tool_upstream_timeout_s, seed=settings.tool_seed)
    requests = ServiceRequestService(corpus.queues, accounts, log_path=settings.sr_log_path,
                                    dedup_window_s=settings.sr_dedup_window_s)
    return Agent(settings, corpus, retriever, accounts, requests, llm or LLMClient(settings),
                 TraceStore(settings.trace_path))


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not hasattr(app.state, "agent"):  # tests may inject a pre-built agent
        app.state.agent = build_agent()
    yield


app = FastAPI(title="GENOME grounded service agent", version=PROMPT_VERSION, lifespan=lifespan)


def _agent(request: Request) -> Agent:
    return request.app.state.agent


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):  # never leak stack traces to clients
    log.exception("unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"error": "internal_error",
                                                  "message": "Something went wrong on our side. Nothing was changed."})


# Console pages: one HTML file per page, sharing /static/css/app.css and /static/js/core.js.
CONSOLE_PAGES = {"/": "index.html", "/chat": "chat.html", "/traces": "traces.html", "/eval": "eval.html",
                 "/demo": "demo.html", "/demo/": "demo.html"}  # both: a redirect behind the proxy would drop https


# The console is edited in place (no build step, so no hashed file names): browsers must revalidate pages and assets
# on every load, or an update is hidden behind a stale cache. Unchanged files still cost only a 304 (ETag).
NO_CACHE = {"Cache-Control": "no-cache"}


def _console_page(filename: str):
    async def page():
        return FileResponse(STATIC_DIR / filename, headers=NO_CACHE)
    return page


class RevalidatedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE)
        return response


for _path, _file in CONSOLE_PAGES.items():
    app.add_api_route(_path, _console_page(_file), methods=["GET"], include_in_schema=False)

app.mount("/static", RevalidatedStaticFiles(directory=STATIC_DIR), name="static")
# The demo video and its poster. Served with range requests, so the player can seek; missing files are a 404, not a crash.
app.mount("/demo/media", StaticFiles(directory=DEMO_DIR, check_dir=False), name="demo-media")


@app.get("/api/health")
async def health(request: Request):
    a = _agent(request)
    return {
        "status": "ok", "prompt_version": PROMPT_VERSION, "prompt_hash": a.prompt_hash,
        "primary_model": a.settings.primary_model, "fallback_models": list(a.settings.fallback_models),
        "effort": a.settings.effort, "dense_backend": a.retriever.dense_backend,
        "corpus_docs": len(a.corpus.docs), "corpus_chunks": len(a.corpus.chunks), "corpus_hash": a.corpus.version_hash,
        "as_of_date": a.settings.as_of_date.isoformat(), "tool_failure_rate": a.settings.tool_failure_rate,
    }


@app.get("/api/customers")
async def customers(request: Request):
    return _agent(request).accounts.directory()


@app.get("/api/policies")
async def policies(request: Request):
    return [{"doc_id": d.doc_id, "title": d.title, "version": d.version, "effective": d.effective, "owner": d.owner,
             "authority": d.authority, "authority_reason": d.authority_reason, "quarantined_items": len(d.quarantined)}
            for d in _agent(request).corpus.docs.values()]


@app.get("/api/policies/{doc_id}")
async def policy(doc_id: str, request: Request):
    d = _agent(request).corpus.docs.get(doc_id)
    if d is None:
        raise HTTPException(404, f"unknown document {doc_id}")
    return {"doc_id": d.doc_id, "title": d.title, "version": d.version, "effective": d.effective, "owner": d.owner,
            "authority": d.authority, "authority_reason": d.authority_reason, "raw_text": d.raw_text,
            "quarantined": d.quarantined,
            "chunks": [{"chunk_id": c.chunk_id, "section": c.section, "text": c.text} for c in d.chunks]}


@app.get("/api/conflicts")
async def conflicts(request: Request):
    return [c.__dict__ for c in _agent(request).corpus.conflicts]


def _check_customer(agent: Agent, req: ChatRequest) -> None:
    if req.customer_id and not agent.accounts.exists(req.customer_id):
        raise HTTPException(404, f"unknown customer {req.customer_id}")


@app.post("/api/chat", response_model=AgentResponse)
async def chat(req: ChatRequest, request: Request):
    agent = _agent(request)
    _check_customer(agent, req)
    return await agent.answer(req.question, req.customer_id, req.simulate)


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    """Server-sent events of pipeline *stages* (retrieval, tool calls, LLM turns, validation), then the final answer.

    Answer tokens are deliberately not streamed: the answer is only shown after citation validation, because
    streaming unvalidated text would show the customer claims that may then be stripped.
    """
    agent = _agent(request)
    _check_customer(agent, req)
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(kind: str, data: dict) -> None:
        await queue.put((kind, data))

    async def run() -> None:
        try:
            resp = await agent.answer(req.question, req.customer_id, req.simulate, emit=emit)
            await queue.put(("final", resp.model_dump()))
        except Exception:
            log.exception("stream run failed")
            await queue.put(("error", {"message": "Something went wrong on our side. Nothing was changed."}))
        finally:
            await queue.put(None)

    task = asyncio.create_task(run())

    async def events():
        while True:
            item = await queue.get()
            if item is None:
                break
            kind, data = item
            yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"
        await task

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/traces")
async def traces(request: Request, limit: int = 50):
    return _agent(request).traces.recent(max(1, min(limit, 500)))


@app.get("/api/traces/{trace_id}")
async def trace(trace_id: str, request: Request):
    t = _agent(request).traces.get(trace_id)
    if t is None:
        raise HTTPException(404, "trace not found")
    return t


@app.get("/api/metrics")
async def metrics(request: Request):
    return _agent(request).traces.metrics()


@app.get("/api/eval")
async def eval_results():
    path = EVAL_DIR / "eval_results.json"
    if not path.exists():
        return {"available": False, "message": "Run `python run_eval.py` to produce eval/eval_results.json"}
    return {"available": True, **json.loads(path.read_text(encoding="utf-8"))}

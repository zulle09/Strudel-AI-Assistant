"""
FastAPI server for the Strudel Documentation Assistant.

Serves a single static page (app/web) and one JSON endpoint that wraps the
existing RAG pipeline in backend.core:

    GET  /            -> the app shell
    POST /api/chat    -> {answer_html, answer_md, sources}
    POST /api/hum     -> {transcription, pattern, answer_html, answer_md, sources}
    GET  /healthz     -> liveness: the process is up
    GET  /readyz      -> readiness: backend.core has loaded (503 until then)

Run it with:

    python app/server.py

Launching by file path matters: Python puts this file's directory (app/) on
sys.path[0], which is how `backend.core` and its own `from logger import ...`
resolve. The APP_DIR insert below makes that hold for `uvicorn server:app` too.
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from fastapi import FastAPI, File, Form, Request, UploadFile  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from markdown_it import MarkdownIt  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from backend.models import DEFAULT_MODEL, MODELS, public_list, resolve  # noqa: E402
from backend.sandbox import sandbox_problem  # noqa: E402

WEB_DIR = APP_DIR / "web"

# STRUDEL_DEBUG=1 also sends the traceback to the browser, where the failed
# message renders it in a collapsible block. The terminal always gets it.
DEBUG = os.environ.get("STRUDEL_DEBUG", "").lower() in ("1", "true", "yes")

# html=False: the answer is model output, so raw HTML in it is escaped rather
# than rendered. Tables stay enabled because API reference answers use them.
_md = MarkdownIt("commonmark", {"html": False, "breaks": False}).enable(
    ["table", "strikethrough"]
)

# backend.core does real work at import time (builds the BM25 index from
# data/chunks.json and opens the Pinecone handle), so it is loaded lazily and
# only once. The server can then boot instantly and surface a configuration
# problem as a readable message in the UI instead of a stack trace at startup.
_run_llm: Optional[Callable[..., Dict[str, Any]]] = None
_load_lock = threading.Lock()
# Set when the startup prewarm fails, so /readyz can tell "still loading" from
# "failed". The details stay in the log.
_load_failed = False

# A 30-second mono 16 kHz WAV is about 1 MB. The cap is generous enough for a
# long take and small enough that a malformed client cannot fill memory.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

# Everything in a chat request goes into the model's prompt, and is billed. The
# client sends its last 20 turns; the server enforces that rather than trusting it.
MAX_MESSAGE_CHARS = 4000
MAX_HISTORY_TURNS = 20
MAX_TURN_CHARS = 8000

# A request body bigger than this is refused from its Content-Length before it
# is read. Chunked uploads without one get past this check, so a public
# deployment should also cap body size at its proxy.
MAX_JSON_BODY_BYTES = 1024 * 1024

# pYIN is CPU-bound; past this many at once they only slow each other down.
_transcribe_slots = threading.BoundedSemaphore(2)


def _get_run_llm() -> Callable[..., Dict[str, Any]]:
    global _run_llm
    if _run_llm is None:
        with _load_lock:
            if _run_llm is None:
                from backend.core import run_llm

                _run_llm = run_llm
    return _run_llm


def _prewarm() -> None:
    """Build the retriever in the background so the first question isn't slow."""
    global _load_failed
    try:
        _get_run_llm()
    except Exception as exc:  # surfaced properly on the first real request
        _load_failed = True
        print(f"[server] retriever not ready: {type(exc).__name__}: {exc}")
        traceback.print_exc()


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=_prewarm, daemon=True).start()
    yield


app = FastAPI(title="Strudel Documentation Assistant", lifespan=lifespan)


# --------------------------------------------------------------- rate limit


class RateLimiter:
    """At most `limit` requests per `window_sec` per client, as a sliding window.

    It lives in this process: several uvicorn workers each keep their own
    count, and behind a proxy every request looks like the proxy's address
    unless uvicorn runs with --proxy-headers (see docs/runbook.md).
    """

    MAX_TRACKED_CLIENTS = 10_000

    def __init__(self, limit: int, window_sec: float) -> None:
        self.limit = limit
        self.window_sec = window_sec
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, client: str, now: Optional[float] = None) -> float:
        """0 if this request may go ahead, recording it; else seconds to wait."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.setdefault(client, deque())
            while hits and now - hits[0] >= self.window_sec:
                hits.popleft()
            if len(hits) >= self.limit:
                return self.window_sec - (now - hits[0])
            hits.append(now)
            if len(self._hits) > self.MAX_TRACKED_CLIENTS:
                self._forget_idle(now)
            return 0.0

    def _forget_idle(self, now: float) -> None:
        idle = [key for key, hits in self._hits.items() if not hits or now - hits[-1] >= self.window_sec]
        for key in idle:
            del self._hits[key]


def _parse_rate_limit(spec: str) -> Optional[Tuple[int, float]]:
    """"30/600" -> (30, 600.0): 30 requests per 600 seconds. "0" or "" -> no limit."""
    spec = spec.strip()
    if spec in ("", "0"):
        return None
    count, _, window = spec.partition("/")
    limit, window_sec = int(count), float(window or "60")
    if limit < 1 or window_sec <= 0:
        raise ValueError(f"STRUDEL_RATE_LIMIT must look like 30/600, got {spec!r}")
    return limit, window_sec


# Counts /api/chat and /api/hum together, per client IP. Read from the shell
# environment like STRUDEL_DEBUG: .env is only loaded later, by backend.core.
_rate = _parse_rate_limit(os.environ.get("STRUDEL_RATE_LIMIT", "30/600"))
_limiter: Optional[RateLimiter] = RateLimiter(*_rate) if _rate else None


def _rate_limited(request: Request) -> Optional[JSONResponse]:
    """A 429 response when this client is over the limit, else None."""
    if _limiter is None:
        return None
    client = request.client.host if request.client else "unknown"
    wait = _limiter.check(client)
    if wait <= 0:
        return None
    seconds = max(1, math.ceil(wait))
    return JSONResponse(
        {"error": f"Too many requests. Try again in {seconds} seconds."},
        status_code=429,
        headers={"Retry-After": str(seconds)},
    )


# --------------------------------------------------------- response headers

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    # The Hum button needs the microphone on this origin; nothing needs the rest.
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
}


@app.middleware("http")
async def guard_requests(request: Request, call_next):
    # async because it only awaits the next handler; nothing here blocks.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit():
        cap = MAX_UPLOAD_BYTES + 64 * 1024 if request.url.path == "/api/hum" else MAX_JSON_BODY_BYTES
        if int(declared) > cap:
            response = JSONResponse({"error": "That request is too large."}, status_code=413)
            response.headers.update(SECURITY_HEADERS)
            return response
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


def _log_request(route: str, model: Optional[str], status: int, started: float, **fields: Any) -> None:
    """One line per model request: enough to see load, latency and cost, never the text."""
    extra = " ".join(f"{key}={value}" for key, value in fields.items())
    elapsed_ms = round((time.monotonic() - started) * 1000)
    print(f"[request] {route} status={status} model={resolve(model)} ms={elapsed_ms} {extra}".rstrip(), flush=True)


def _tool_summary(result: Dict[str, Any]) -> str:
    calls = result.get("tool_calls") or {}
    return ",".join(f"{name}:{count}" for name, count in sorted(calls.items())) or "none"


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str
    # Prior turns, oldest first, NOT including `message` itself - this is what
    # lets the agent resolve follow-ups like "now add reverb to that".
    history: List[ChatTurn] = Field(default_factory=list)
    # An id from GET /api/models; the default when omitted.
    model: Optional[str] = None


def _format_sources(context_docs: List[Any]) -> List[str]:
    """Document -> source URL, de-duplicated, first-seen order preserved.

    The retriever returns one document per chunk, so a single page routinely
    shows up several times; the UI only wants the distinct pages.
    """
    seen: set[str] = set()
    ordered: List[str] = []
    for doc in context_docs or []:
        meta = getattr(doc, "metadata", None) or {}
        source = str(meta.get("source", "")).strip()
        if source and source not in seen:
            seen.add(source)
            ordered.append(source)
    return ordered


def _explain(exc: Exception) -> str:
    """Turn an exception into something the reader can act on.

    Unrecognised errors get a generic sentence unless STRUDEL_DEBUG is set: their
    text can carry internal details (URLs, paths, request ids) that a public
    visitor should not see. The log always has the full traceback.
    """
    text = f"{exc}".lower()
    name = type(exc).__name__
    if name == "GraphRecursionError":
        return (
            "The assistant took too many steps on that one and was stopped. "
            "Try a narrower question."
        )
    if name == "APITimeoutError" or "timed out" in text:
        return "The model took too long to answer. Try again in a moment."
    if "openai_api_key" in text or "api key" in text:
        return "No valid OpenAI API key. Add OPENAI_API_KEY to .env and restart the server."
    if "pinecone" in text:
        return (
            "Couldn't reach the Pinecone index. Check PINECONE_API_KEY in .env, and run "
            "`python app/ingestion.py` if the index is empty."
        )
    if "insufficient_quota" in text or "credit" in text:
        return "The OpenAI account is out of credits. Add credits at platform.openai.com, then ask again."
    if "rate limit" in text or "429" in text:
        return "The model API is rate limiting these requests. Wait a moment, then ask again."
    if DEBUG:
        return f"{name}: {exc}"
    return "Something went wrong on the server. Try again; if it keeps happening, check the server log."


@app.get("/api/models")
def models() -> Any:
    return {"default": DEFAULT_MODEL, "models": public_list()}


def _bad_model(model_id: Optional[str]) -> Optional[JSONResponse]:
    """A 400 response when the id is not on the allowlist, else None."""
    try:
        resolve(model_id)
    except ValueError:
        return JSONResponse(
            {"error": f"Unknown model. Pick one of: {', '.join(MODELS)}."}, status_code=400
        )
    return None


@app.get("/healthz")
def healthz() -> Any:
    """Liveness: the process is up and serving. Never touches backend.core."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> Any:
    """Readiness: backend.core has loaded, so questions can be answered.

    Reports the state without triggering the import, so a probe never pays for it
    or kicks off a load. The reason for a failure is in the log, not here.
    """
    if _run_llm is None:
        reason = "failed to load; see the server log" if _load_failed else "loading"
        return JSONResponse({"ready": False, "reason": reason}, status_code=503)
    return {"ready": True, "validator": sandbox_problem() is None}


def _trim_history(turns: List[ChatTurn]) -> List[Dict[str, str]]:
    """The last MAX_HISTORY_TURNS user/assistant turns, each cut to MAX_TURN_CHARS."""
    kept = [
        {"role": turn.role, "content": turn.content[:MAX_TURN_CHARS]}
        for turn in turns
        if turn.role in ("user", "assistant")
    ]
    return kept[-MAX_HISTORY_TURNS:]


@app.post("/api/chat")
def chat(body: ChatRequest, request: Request) -> Any:
    # Defined with `def`, not `async def`: run_llm blocks on retrieval and the
    # model call, so FastAPI runs it in a worker thread and the event loop stays
    # free to serve everything else.
    question = body.message.strip()
    if not question:
        return JSONResponse({"error": "Type a question first."}, status_code=400)
    if len(question) > MAX_MESSAGE_CHARS:
        return JSONResponse(
            {"error": f"That message is too long. Keep it under {MAX_MESSAGE_CHARS:,} characters."},
            status_code=400,
        )
    if (rejected := _bad_model(body.model)) is not None:
        return rejected
    if (limited := _rate_limited(request)) is not None:
        return limited

    started = time.monotonic()
    try:
        run_llm = _get_run_llm()
        history = _trim_history(body.history)
        result: Dict[str, Any] = run_llm(question, chat_history=history, model_id=body.model)
    except Exception as exc:
        # print_exc rather than logging: it lands on stderr regardless of how
        # uvicorn's log config is set up, so the trace is never silently lost.
        traceback.print_exc()
        _log_request("/api/chat", body.model, 500, started, error=type(exc).__name__)
        payload: Dict[str, Any] = {"error": _explain(exc)}
        if DEBUG:
            payload["trace"] = traceback.format_exc()
        return JSONResponse(payload, status_code=500)

    _log_request(
        "/api/chat",
        body.model,
        200,
        started,
        chars=len(question),
        history=len(history),
        tools=_tool_summary(result),
    )
    answer = str(result.get("answer", "")).strip() or "No answer came back."
    return {
        "answer_html": _md.render(answer),
        "answer_md": answer,
        "sources": _format_sources(result.get("context", [])),
    }


@app.post("/api/hum")
def hum(request: Request, audio: UploadFile = File(...), model: Optional[str] = Form(None)) -> Any:
    """Recorded audio -> a transcribed melody -> a Strudel pattern.

    Two stages, and the response carries both. `pattern` is the literal
    transcription, which plays back exactly what was hummed and is what the
    user should hear first if the agent's version disappoints. `answer_html`
    is the agent's elaboration on top of it, grounded in the docs by the same
    retrieval path as every other answer.

    Defined with `def` for the same reason as /api/chat: transcription is
    CPU-bound numpy work and the model call blocks, so both belong on a worker
    thread rather than the event loop.
    """
    from backend.melody import (
        TranscriptionError,
        build_prompt,
        repair_answer,
        to_pattern,
        transcribe,
    )

    if (rejected := _bad_model(model)) is not None:
        return rejected

    data = audio.file.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        return JSONResponse({"error": "The recording was empty."}, status_code=400)
    if len(data) > MAX_UPLOAD_BYTES:
        return JSONResponse(
            {"error": "That recording is too long. Keep it under about a minute."},
            status_code=413,
        )
    if (limited := _rate_limited(request)) is not None:
        return limited

    started = time.monotonic()
    try:
        with _transcribe_slots:
            summary = transcribe(data)
    except TranscriptionError as exc:
        # Expected, and already phrased for the person holding the microphone.
        return JSONResponse({"error": str(exc)}, status_code=422)
    except Exception as exc:
        traceback.print_exc()
        payload: Dict[str, Any] = {"error": f"Couldn't analyse that audio. {_explain(exc)}"}
        if DEBUG:
            payload["trace"] = traceback.format_exc()
        return JSONResponse(payload, status_code=500)

    literal = to_pattern(summary)

    # The transcription is worth returning even if the model leg fails: a
    # playable literal pattern is a real result, and a dead API key should not
    # throw away work the user cannot easily redo.
    try:
        run_llm = _get_run_llm()
        result: Dict[str, Any] = run_llm(build_prompt(summary), model_id=model)
    except Exception as exc:
        traceback.print_exc()
        _log_request("/api/hum", model, 200, started, notes=summary["note_count"], error=type(exc).__name__)
        return {
            "transcription": summary,
            "pattern": literal,
            "answer_html": "",
            "answer_md": "",
            "sources": [],
            "warning": _explain(exc),
        }

    answer = str(result.get("answer", "")).strip()

    # The agent drops the `.slow(n)` a multi-bar melody needs often enough to
    # matter, and the right value is known here, so it goes back in. The flag
    # rides along because silently editing the model's answer and presenting
    # it as the model's answer is not something to do quietly.
    answer, repaired = repair_answer(answer, summary)
    _log_request(
        "/api/hum",
        model,
        200,
        started,
        notes=summary["note_count"],
        repaired=repaired,
        tools=_tool_summary(result),
    )

    return {
        "transcription": summary,
        "pattern": literal,
        "answer_html": _md.render(answer) if answer else "",
        "answer_md": answer,
        "repaired": repaired,
        "sources": _format_sources(result.get("context", [])),
    }


@app.get("/")
def index() -> FileResponse:
    # no-store: this is a dev server, and a cached shell means edits to the
    # page silently don't show up on reload.
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )

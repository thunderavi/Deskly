import asyncio
import base64
import json
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent import _get_candidate_models, ask_agent, get_rag, stream_agent_sentences
from app.auth import (
    SESSION_COOKIE_NAME,
    create_demo_session,
    delete_session,
    ensure_auth_and_seed_tables,
    get_session_user,
    list_demo_users,
    list_employee_directory_names,
)
from app.conversations import (
    append_message as db_append_message,
    delete_conversation as db_delete_conversation,
    ensure_conversation_tables,
    get_conversation as db_get_conversation,
    list_conversations as db_list_conversations,
    patch_conversation as db_patch_conversation,
    upsert_conversation as db_upsert_conversation,
)
from app.flowchart_routes import router as flowchart_router
from app.flowchart_tools import ensure_flowchart_tables, mark_charts_needs_review_on_reindex
from app.guardrails import sanitize_user_name
from app.mcp_client import call_mcp_tool
from app.voice import (
    AVAILABLE_VOICES,
    WELCOME_GREETING_TEXT,
    is_meaningful_transcript,
    synthesize_speech_with_timings,
    transcribe_audio,
    transcribe_audio_with_meta,
)

load_dotenv()

@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        ensure_conversation_tables()
        ensure_auth_and_seed_tables()
        ensure_flowchart_tables()
    except Exception:
        pass

    async def _prewarm():
        # Warm up ChromaDB ONNX embedding model so the first user query never pays a cold-start hit
        try:
            await asyncio.to_thread(lambda: get_rag().search("leave policy", top_k=1))
        except Exception:
            pass
        default_voice = "en-US-AriaNeural"
        cache_key = f"{default_voice}::{WELCOME_GREETING_TEXT}"
        if cache_key not in GREETING_AUDIO_CACHE:
            try:
                tts_bytes, timings = await synthesize_speech_with_timings(
                    WELCOME_GREETING_TEXT, voice=default_voice
                )
                GREETING_AUDIO_CACHE[cache_key] = {
                    "audio_base64": base64.b64encode(tts_bytes).decode("utf-8"),
                    "word_timings": timings,
                }
            except Exception:
                pass

    task = asyncio.create_task(_prewarm())
    yield
    task.cancel()


app = FastAPI(
    title="Deskly Enterprise HR/IT Helpdesk Agent",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(flowchart_router)

_static_dir = Path(__file__).parent / "static"
if _static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

_studio_dir = _static_dir / "studio"


@app.get("/studio", response_class=HTMLResponse)
@app.get("/studio/", response_class=HTMLResponse)
def studio_index():
    idx = _studio_dir / "index.html"
    if not idx.exists():
        return HTMLResponse(
            "<h2>Flowchart Studio build not found. Run docker compose up --build.</h2>",
            status_code=503,
        )
    return FileResponse(str(idx))


@app.get("/studio/{subpath:path}")
def studio_assets(subpath: str):
    if not _studio_dir.exists():
        raise HTTPException(status_code=503, detail="Flowchart Studio is not built yet.")
    base = _studio_dir.resolve()
    target = (base / subpath).resolve()
    if str(target).startswith(str(base)) and target.is_file():
        return FileResponse(str(target))
    idx = base / "index.html"
    if idx.is_file():
        return FileResponse(str(idx))
    raise HTTPException(status_code=404, detail="Studio asset not found.")


def _get_opt_session_user(request: Request) -> dict[str, Any] | None:
    return get_session_user(request.cookies.get(SESSION_COOKIE_NAME))


def _require_session_user(request: Request) -> dict[str, Any]:
    user = _get_opt_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    return user


def _safe_employee_names() -> list[dict[str, str]]:
    try:
        return list_employee_directory_names()
    except Exception:
        return []


class DemoLoginRequest(BaseModel):
    employee_id: str = Field(..., min_length=2, max_length=16)


@app.get("/api/demo-users")
def api_demo_users():
    try:
        ensure_auth_and_seed_tables()
        return {
            "users": list_demo_users(),
            "demo_notice": "Demo login — no password required, not real authentication.",
        }
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")


@app.post("/api/auth/demo-login")
def api_demo_login(req: DemoLoginRequest, response: Response):
    try:
        ensure_auth_and_seed_tables()
        res = create_demo_session(req.employee_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")
    if not res:
        raise HTTPException(status_code=400, detail="Only demo accounts E101 and E102 are allowed.")
    token, user = res
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=30 * 24 * 3600,
    )
    return {"authenticated": True, "user": user}


@app.get("/api/auth/me")
def api_auth_me(request: Request):
    try:
        user = _get_opt_session_user(request)
    except Exception:
        user = None
    return {"authenticated": bool(user), "user": user}


@app.post("/api/auth/logout")
def api_auth_logout(request: Request, response: Response):
    try:
        delete_session(request.cookies.get(SESSION_COOKIE_NAME))
    except Exception:
        pass
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}

AUDIT_LOG: deque[dict[str, Any]] = deque(maxlen=100)
METRICS = {
    "total_queries": 0,
    "voice_queries": 0,
    "rag_queries": 0,
    "mcp_queries": 0,
    "tickets_created": 0,
    "injections_blocked": 0,
    "out_of_scope_refused": 0,
    "pii_redactions": 0,
    "latency_samples": deque(maxlen=100),
}


def _record_audit(channel: str, query: str, result: dict[str, Any]) -> None:
    METRICS["total_queries"] += 1
    if channel == "voice":
        METRICS["voice_queries"] += 1
    METRICS["latency_samples"].append(result.get("latency_ms", 0))

    if result.get("blocked"):
        reason = result.get("block_reason", "")
        if reason == "prompt_injection":
            METRICS["injections_blocked"] += 1
        elif reason == "out_of_scope":
            METRICS["out_of_scope_refused"] += 1
    else:
        route = result.get("route", "")
        if route == "rag":
            METRICS["rag_queries"] += 1
        elif route in ("mcp", "mcp_tickets"):
            METRICS["mcp_queries"] += 1
        elif route == "ticket":
            METRICS["tickets_created"] += 1

    if result.get("pii_redacted"):
        METRICS["pii_redactions"] += len(result["pii_redacted"])

    AUDIT_LOG.appendleft(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "channel": channel,
            "query_preview": query[:140],
            "route": result.get("route", ""),
            "blocked": result.get("blocked", False),
            "block_reason": result.get("block_reason", ""),
            "pii_redacted": result.get("pii_redacted", []),
            "sources": result.get("sources", []),
            "latency_ms": result.get("latency_ms", 0),
        }
    )


class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    history: list[dict[str, str]] = Field(default_factory=list)
    offered_options: list[str] = Field(default_factory=list)
    active_topic: str = Field(default="", max_length=160)
    active_section: str = Field(default="", max_length=160)
    user_name: str = Field(default="", max_length=32)
    awaiting_name: bool = Field(default=False)
    pending_action: str = Field(default="", max_length=32)
    pending_value: str = Field(default="", max_length=64)


class TicketCreateRequest(BaseModel):
    employee_id: str = Field(default="E101", max_length=16)
    category: str = Field(default="IT")
    subject: str = Field(..., min_length=3, max_length=200)
    description: str = Field(..., min_length=5, max_length=2000)
    priority: str = Field(default="medium")


class TicketStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(open|in_progress|resolved)$")


class TicketCommentRequest(BaseModel):
    author: str = Field(default="Employee", max_length=80)
    body: str = Field(..., min_length=1, max_length=1000)


TICKET_COMMENTS: dict[str, list[dict[str, str]]] = {}


@app.get("/health")
async def health():
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    groq_configured = bool(groq_key and groq_key != "your_groq_api_key_here")

    chroma_ok = False
    chroma_chunks = 0
    try:
        rag = get_rag()
        chroma_chunks = rag.collection.count()
        chroma_ok = True
    except Exception:
        chroma_ok = False

    db_res = await call_mcp_tool("list_tickets", {})
    postgres_ok = "error" not in db_res

    return {
        "status": "ok" if (chroma_ok and postgres_ok and groq_configured) else "degraded",
        "services": {
            "groq_llm": {"ok": groq_configured, "model": _get_candidate_models(fast=True)[0]},
            "chromadb_rag": {"ok": chroma_ok, "chunks": chroma_chunks},
            "postgres_mcp": {"ok": postgres_ok},
            "voice_tts": {"ok": True, "engine": "edge-tts"},
        },
        "timestamp": time.time(),
    }


@app.get("/", response_class=HTMLResponse)
def index():
    html_path = Path(__file__).parent / "static" / "index.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


GREETING_AUDIO_CACHE: dict[str, dict[str, Any]] = {}


@app.get("/api/voices")
def get_voices():
    return {"voices": [{"id": k, "label": v} for k, v in AVAILABLE_VOICES.items()]}


@app.get("/api/voice/greeting")
async def get_voice_greeting(
    request: Request,
    voice: str = "en-US-AriaNeural",
    period: str = "day",
):
    chosen = voice if voice in AVAILABLE_VOICES else "en-US-AriaNeural"
    user = _get_opt_session_user(request)
    safe_name = sanitize_user_name(user["first_name"]) if user else ""
    safe_period = period if period in ("morning", "afternoon", "evening") else "day"
    if safe_name:
        greeting_text = f"Good {safe_period}, {safe_name}. How can I help you?"
    else:
        greeting_text = f"Good {safe_period}. How can I help you?"

    cache_key = f"{chosen}::{greeting_text}"
    cached = GREETING_AUDIO_CACHE.get(cache_key)
    if not cached:
        try:
            tts_bytes, timings = await synthesize_speech_with_timings(greeting_text, voice=chosen)
            cached = {
                "audio_base64": base64.b64encode(tts_bytes).decode("utf-8"),
                "word_timings": timings,
            }
            GREETING_AUDIO_CACHE[cache_key] = cached
        except Exception as exc:
            return {
                "text": greeting_text,
                "audio_base64": "",
                "word_timings": [],
                "tts_error": str(exc),
            }
    return {
        "text": greeting_text,
        "audio_base64": cached["audio_base64"],
        "word_timings": cached["word_timings"],
        "tts_error": "",
    }


@app.post("/chat")
async def chat(req: ChatRequest, request: Request):
    user = _require_session_user(request)
    try:
        result = await ask_agent(
            req.query,
            channel="text",
            history=req.history,
            offered_options=req.offered_options,
            active_topic=req.active_topic,
            active_section=req.active_section,
            user_name=user["first_name"],
            awaiting_name=False,
            pending_action=req.pending_action,
            pending_value=req.pending_value,
            session_employee_id=user["employee_id"],
            other_employees=_safe_employee_names(),
        )
        _record_audit("text", req.query, result)
        return result
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}")


@app.post("/api/voice/ask")
async def voice_ask_text(req: ChatRequest, request: Request, voice: str = "en-US-AriaNeural"):
    """Voice-channel text endpoint (for follow-up & policy chips) returning TTS audio + WordBoundary timings."""
    user = _require_session_user(request)
    try:
        result = await ask_agent(
            req.query,
            channel="voice",
            history=req.history,
            offered_options=req.offered_options,
            active_topic=req.active_topic,
            active_section=req.active_section,
            user_name=user["first_name"],
            awaiting_name=False,
            pending_action=req.pending_action,
            pending_value=req.pending_value,
            session_employee_id=user["employee_id"],
            other_employees=_safe_employee_names(),
        )
        _record_audit("voice", req.query, result)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}")

    audio_b64 = ""
    word_timings: list[dict[str, Any]] = []
    if not result.get("blocked"):
        try:
            tts_bytes, word_timings = await synthesize_speech_with_timings(
                result["answer"], voice=voice
            )
            audio_b64 = base64.b64encode(tts_bytes).decode("utf-8")
        except Exception:
            pass
    return {
        "transcript": req.query,
        **result,
        "audio_base64": audio_b64,
        "word_timings": word_timings,
    }


@app.post("/voice")
async def voice_chat(
    request: Request,
    audio: UploadFile = File(...),
    voice: str = Form(default="en-US-AriaNeural"),
    context: str = Form(default=""),
):
    user = _require_session_user(request)
    ctx: dict[str, Any] = {}
    if context:
        try:
            parsed = json.loads(context)
            if isinstance(parsed, dict):
                ctx = parsed
        except Exception:
            ctx = {}

    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio recording.")

    try:
        transcript = transcribe_audio(audio_bytes, filename=audio.filename or "audio.webm")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Speech transcription failed: {exc}")

    if not is_meaningful_transcript(transcript):
        return {
            "ignored": True,
            "transcript": "",
            "answer": "",
            "sources": [],
            "source_excerpts": [],
            "blocked": False,
            "block_reason": "",
            "pii_redacted": [],
            "audio_base64": "",
            "tts_error": "",
        }

    try:
        result = await ask_agent(
            transcript,
            channel="voice",
            history=ctx.get("history") or [],
            offered_options=ctx.get("offered_options") or [],
            active_topic=str(ctx.get("active_topic") or ""),
            active_section=str(ctx.get("active_section") or ""),
            user_name=user["first_name"],
            awaiting_name=False,
            session_employee_id=user["employee_id"],
            other_employees=_safe_employee_names(),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Agent execution failed: {exc}")

    _record_audit("voice", transcript, result)

    audio_b64 = ""
    word_timings: list[dict[str, Any]] = []
    tts_error = ""
    try:
        tts_bytes, word_timings = await synthesize_speech_with_timings(
            result["answer"], voice=voice
        )
        audio_b64 = base64.b64encode(tts_bytes).decode("utf-8")
    except Exception as exc:
        tts_error = str(exc)

    return {
        "transcript": transcript,
        **result,
        "audio_base64": audio_b64,
        "word_timings": word_timings,
        "tts_error": tts_error,
    }


def _sse_event(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"


@app.post("/api/voice/stream")
async def voice_stream(
    request: Request,
    audio: UploadFile = File(...),
    voice: str = Form(default="en-US-AriaNeural"),
    context: str = Form(default=""),
):
    """Streaming SSE voice endpoint: STT -> session-scoped guardrails/RAG -> streamed sentence TTS."""
    user = _require_session_user(request)
    t_req0 = time.perf_counter()
    ctx: dict[str, Any] = {}
    if context:
        try:
            parsed = json.loads(context)
            if isinstance(parsed, dict):
                ctx = parsed
        except Exception:
            ctx = {}

    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio recording.")

    t_stt0 = time.perf_counter()
    try:
        stt_meta = await asyncio.to_thread(
            transcribe_audio_with_meta, audio_bytes, audio.filename or "audio.wav"
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Speech transcription failed: {exc}")
    stt_ms = int((time.perf_counter() - t_stt0) * 1000)
    transcript = stt_meta.get("text", "")

    if not transcript or stt_meta.get("confidence") == "none":
        async def _ignored_gen():
            yield _sse_event("ignored", {"ignored": True, "stt_meta": stt_meta, "timings": {"stt_ms": stt_ms}})
        return StreamingResponse(_ignored_gen(), media_type="text/event-stream")

    async def _gen():
        chunk_idx = 0
        meta_payload: dict[str, Any] = {}
        first_tts_ms = None
        all_pii: list[str] = []
        sent_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def _producer():
            try:
                async for ev in stream_agent_sentences(
                    query=transcript,
                    history=ctx.get("history") or [],
                    offered_options=ctx.get("offered_options") or [],
                    active_topic=str(ctx.get("active_topic") or ""),
                    active_section=str(ctx.get("active_section") or ""),
                    user_name=user["first_name"],
                    awaiting_name=False,
                    pending_action=str(ctx.get("pending_action") or ""),
                    pending_value=str(ctx.get("pending_value") or ""),
                    stt_confidence=str(stt_meta.get("confidence") or "high"),
                    session_employee_id=user["employee_id"],
                    other_employees=_safe_employee_names(),
                ):
                    await sent_q.put(ev)
            except Exception as exc:
                await sent_q.put({"type": "error", "error": str(exc)})
            finally:
                await sent_q.put(None)

        producer_task = asyncio.create_task(_producer())
        try:
            while True:
                ev = await sent_q.get()
                if ev is None:
                    break
                etype = ev["type"]
                if etype == "error":
                    fallback = "Sorry, I'm temporarily rate-limited. Please try again in a few seconds."
                    if not meta_payload:
                        meta_payload = {
                            "type": "meta",
                            "transcript": transcript,
                            "route": "error",
                            "blocked": False,
                            "block_reason": "",
                            "timings": {"stt_ms": stt_ms},
                            "sources": [],
                            "source_excerpts": [],
                            "follow_ups": [],
                            "ticket": None,
                        }
                        yield _sse_event("meta", meta_payload)
                    yield _sse_event("chunk", {"index": chunk_idx, "text": fallback, "audio_base64": "", "word_timings": [], "pii_redacted": [], "tts_ms": 0})
                    yield _sse_event("done", {"full_answer": fallback, "timings": {"stt_ms": stt_ms, "stream_total_ms": int((time.perf_counter() - t_req0) * 1000)}, "pii_redacted": []})
                    break
                if etype == "meta":
                    ev["timings"]["stt_ms"] = stt_ms
                    meta_payload = {**ev, "transcript": transcript, "stt_meta": stt_meta}
                    yield _sse_event("meta", meta_payload)
                elif etype == "sentence":
                    # Do NOT speak blocked refusal disclaimers aloud
                    if meta_payload.get("blocked"):
                        continue
                    sent_text = ev["text"]
                    if ev.get("pii_redacted"):
                        all_pii.extend(ev["pii_redacted"])
                    t_tts0 = time.perf_counter()
                    audio_b64 = ""
                    word_timings: list[dict[str, Any]] = []
                    try:
                        tts_bytes, word_timings = await synthesize_speech_with_timings(
                            sent_text, voice=voice
                        )
                        audio_b64 = base64.b64encode(tts_bytes).decode("utf-8")
                    except Exception:
                        pass
                    tts_ms = int((time.perf_counter() - t_tts0) * 1000)
                    if first_tts_ms is None:
                        first_tts_ms = tts_ms
                        first_audio_total = int((time.perf_counter() - t_req0) * 1000)
                        print(
                            f"[VOICE STREAM TIMINGS] stt={stt_ms}ms "
                            f"guardrails={meta_payload.get('timings',{}).get('guardrails_ms',0)}ms "
                            f"rewrite={meta_payload.get('timings',{}).get('rewrite_ms',0)}ms "
                            f"rag={meta_payload.get('timings',{}).get('rag_ms',0)}ms "
                            f"tts_chunk0={tts_ms}ms | FIRST_AUDIO_TOTAL={first_audio_total}ms",
                            flush=True,
                        )
                    yield _sse_event(
                        "chunk",
                        {
                            "index": chunk_idx,
                            "text": sent_text,
                            "audio_base64": audio_b64,
                            "word_timings": word_timings,
                            "pii_redacted": ev.get("pii_redacted", []),
                            "tts_ms": tts_ms,
                        },
                    )
                    chunk_idx += 1
                elif etype == "done":
                    timings = {
                        **ev.get("timings", {}),
                        "stt_ms": stt_ms,
                        "tts_first_ms": first_tts_ms or 0,
                        "stream_total_ms": int((time.perf_counter() - t_req0) * 1000),
                    }
                    _record_audit(
                        "voice",
                        transcript,
                        {
                            "route": meta_payload.get("route", "rag"),
                            "blocked": meta_payload.get("blocked", False),
                            "block_reason": meta_payload.get("block_reason", ""),
                            "pii_redacted": list(dict.fromkeys(all_pii)),
                            "sources": meta_payload.get("sources", []),
                            "latency_ms": timings["stream_total_ms"],
                        },
                    )
                    yield _sse_event(
                        "done",
                        {
                            "full_answer": ev["full_answer"],
                            "pending_action": ev.get("pending_action", ""),
                            "pending_value": ev.get("pending_value", ""),
                            "timings": timings,
                            "pii_redacted": list(dict.fromkeys(all_pii)),
                            "stt_meta": stt_meta,
                        },
                    )
        finally:
            if not producer_task.done():
                producer_task.cancel()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.websocket("/ws/voice")
async def voice_websocket(ws: WebSocket):
    """Persistent full-duplex voice WebSocket scoped strictly to the authenticated demo session cookie."""
    ws_user = get_session_user(ws.cookies.get(SESSION_COOKIE_NAME))
    if not ws_user:
        await ws.close(code=4401)
        return
    await ws.accept()
    active_task: asyncio.Task | None = None
    active_turn_id = 0

    async def _safe_send(payload: dict[str, Any]) -> None:
        try:
            await ws.send_json(payload)
        except Exception:
            pass

    async def _cancel_active() -> None:
        nonlocal active_task
        if active_task and not active_task.done():
            active_task.cancel()
            try:
                await active_task
            except (asyncio.CancelledError, Exception):
                pass
        active_task = None

    async def _handle_turn(
        turn_id: int,
        voice: str,
        ctx: dict[str, Any],
        audio_bytes: bytes | None = None,
        filename: str = "turn.wav",
        direct_text: str | None = None,
        vad_ms: int = 0,
    ) -> None:
        t_req0 = time.perf_counter()
        stt_ms = 0
        stt_meta: dict[str, Any] = {"text": direct_text or "", "confidence": "high", "avg_logprob": 0.0, "no_speech_prob": 0.0}
        try:
            if direct_text is None:
                await _safe_send({"type": "state", "state": "transcribing", "turn_id": turn_id})
                t_stt0 = time.perf_counter()
                stt_meta = await asyncio.to_thread(
                    transcribe_audio_with_meta, audio_bytes or b"", filename
                )
                stt_ms = int((time.perf_counter() - t_stt0) * 1000)
                transcript = stt_meta.get("text", "")
                if not transcript or stt_meta.get("confidence") == "none":
                    await _safe_send({
                        "type": "ignored",
                        "turn_id": turn_id,
                        "reason": stt_meta.get("filtered_reason", "empty"),
                        "stt_meta": stt_meta,
                        "timings": {"stt_ms": stt_ms, "vad_ms": vad_ms},
                    })
                    return
            else:
                transcript = direct_text.strip()
                if not transcript:
                    await _safe_send({"type": "ignored", "turn_id": turn_id, "reason": "empty", "stt_meta": stt_meta, "timings": {"stt_ms": 0}})
                    return

            await _safe_send({
                "type": "confirmed_transcript",
                "turn_id": turn_id,
                "text": transcript,
                "stt_meta": stt_meta,
            })

            sent_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

            async def _producer():
                try:
                    async for ev in stream_agent_sentences(
                        query=transcript,
                        history=ctx.get("history") or [],
                        offered_options=ctx.get("offered_options") or [],
                        active_topic=str(ctx.get("active_topic") or ""),
                        active_section=str(ctx.get("active_section") or ""),
                        user_name=ws_user["first_name"],
                        awaiting_name=False,
                        pending_action=str(ctx.get("pending_action") or ""),
                        pending_value=str(ctx.get("pending_value") or ""),
                        stt_confidence=str(stt_meta.get("confidence") or "high"),
                        session_employee_id=ws_user["employee_id"],
                        other_employees=_safe_employee_names(),
                    ):
                        await sent_q.put(ev)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await sent_q.put({"type": "error", "error": str(exc)})
                finally:
                    await sent_q.put(None)

            producer_task = asyncio.create_task(_producer())
            chunk_idx = 0
            first_tts_ms = None
            meta_payload: dict[str, Any] = {}
            all_pii: list[str] = []

            try:
                while True:
                    ev = await sent_q.get()
                    if ev is None:
                        break
                    etype = ev["type"]
                    if etype == "error":
                        fallback = "Sorry, I'm temporarily rate-limited. Please try again in a few seconds."
                        await _safe_send({
                            "type": "error",
                            "turn_id": turn_id,
                            "message": fallback,
                            "detail": ev.get("error", ""),
                        })
                        break
                    if etype == "meta":
                        ev["timings"]["stt_ms"] = stt_ms
                        ev["timings"]["vad_ms"] = vad_ms
                        meta_payload = {**ev, "type": "meta", "turn_id": turn_id, "transcript": transcript, "stt_meta": stt_meta}
                        await _safe_send(meta_payload)
                    elif etype == "sentence":
                        if meta_payload.get("blocked"):
                            continue
                        sent_text = ev["text"]
                        if ev.get("pii_redacted"):
                            all_pii.extend(ev["pii_redacted"])
                        t_tts0 = time.perf_counter()
                        audio_b64 = ""
                        word_timings: list[dict[str, Any]] = []
                        try:
                            tts_bytes, word_timings = await synthesize_speech_with_timings(
                                sent_text, voice=voice
                            )
                            audio_b64 = base64.b64encode(tts_bytes).decode("utf-8")
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                        tts_ms = int((time.perf_counter() - t_tts0) * 1000)
                        if first_tts_ms is None:
                            first_tts_ms = tts_ms
                            first_audio_total = int((time.perf_counter() - t_req0) * 1000)
                            print(
                                f"[VOICE WS TIMINGS] turn={turn_id} vad={vad_ms}ms stt={stt_ms}ms "
                                f"guardrails={meta_payload.get('timings',{}).get('guardrails_ms',0)}ms "
                                f"rag={meta_payload.get('timings',{}).get('rag_ms',0)}ms "
                                f"tts_chunk0={tts_ms}ms conf={stt_meta.get('confidence')} | "
                                f"FIRST_AUDIO_TOTAL={first_audio_total}ms",
                                flush=True,
                            )
                        await _safe_send({
                            "type": "chunk",
                            "turn_id": turn_id,
                            "index": chunk_idx,
                            "text": sent_text,
                            "audio_base64": audio_b64,
                            "word_timings": word_timings,
                            "pii_redacted": ev.get("pii_redacted", []),
                            "tts_ms": tts_ms,
                        })
                        chunk_idx += 1
                    elif etype == "done":
                        timings = {
                            **ev.get("timings", {}),
                            "vad_ms": vad_ms,
                            "stt_ms": stt_ms,
                            "tts_first_ms": first_tts_ms or 0,
                            "stream_total_ms": int((time.perf_counter() - t_req0) * 1000),
                        }
                        _record_audit(
                            "voice",
                            transcript,
                            {
                                "route": meta_payload.get("route", "rag"),
                                "blocked": meta_payload.get("blocked", False),
                                "block_reason": meta_payload.get("block_reason", ""),
                                "pii_redacted": list(dict.fromkeys(all_pii)),
                                "sources": meta_payload.get("sources", []),
                                "latency_ms": timings["stream_total_ms"],
                            },
                        )
                        await _safe_send({
                            "type": "done",
                            "turn_id": turn_id,
                            "full_answer": ev["full_answer"],
                            "pending_action": ev.get("pending_action", ""),
                            "pending_value": ev.get("pending_value", ""),
                            "timings": timings,
                            "pii_redacted": list(dict.fromkeys(all_pii)),
                            "stt_meta": stt_meta,
                        })
            finally:
                if not producer_task.done():
                    producer_task.cancel()
        except asyncio.CancelledError:
            await _safe_send({"type": "cancelled", "turn_id": turn_id})
            raise
        except Exception as exc:
            await _safe_send({"type": "error", "turn_id": turn_id, "message": "Sorry, voice processing hit an error. Please try again.", "detail": str(exc)})

    try:
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            if mtype == "ping":
                await _safe_send({"type": "pong"})
                continue
            if mtype == "cancel":
                await _cancel_active()
                continue
            if mtype == "audio":
                await _cancel_active()
                active_turn_id = int(msg.get("turn_id") or (active_turn_id + 1))
                audio_b64 = msg.get("audio_b64") or ""
                try:
                    raw_bytes = base64.b64decode(audio_b64)
                except Exception:
                    await _safe_send({"type": "ignored", "turn_id": active_turn_id, "reason": "bad_base64"})
                    continue
                voice_id = str(msg.get("voice") or "en-US-AriaNeural")
                ctx_obj = msg.get("context") if isinstance(msg.get("context"), dict) else {}
                fname = str(msg.get("filename") or "turn.wav")
                vad_ms = int(msg.get("vad_ms") or 0)
                active_task = asyncio.create_task(
                    _handle_turn(active_turn_id, voice_id, ctx_obj, audio_bytes=raw_bytes, filename=fname, vad_ms=vad_ms)
                )
            elif mtype == "text_turn":
                await _cancel_active()
                active_turn_id = int(msg.get("turn_id") or (active_turn_id + 1))
                voice_id = str(msg.get("voice") or "en-US-AriaNeural")
                ctx_obj = msg.get("context") if isinstance(msg.get("context"), dict) else {}
                query_text = str(msg.get("query") or "")
                active_task = asyncio.create_task(
                    _handle_turn(active_turn_id, voice_id, ctx_obj, direct_text=query_text)
                )
    except WebSocketDisconnect:
        await _cancel_active()
    except Exception:
        await _cancel_active()


class ConversationUpsertRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(default="New conversation", max_length=120)
    isVoice: bool = Field(default=False)
    active_topic: str = Field(default="", max_length=160)
    active_section: str = Field(default="", max_length=160)
    offered_options: list[str] = Field(default_factory=list)


class ConversationPatchRequest(BaseModel):
    title: str | None = Field(default=None, max_length=120)
    isVoice: bool | None = Field(default=None)
    active_topic: str | None = Field(default=None, max_length=160)
    active_section: str | None = Field(default=None, max_length=160)
    offered_options: list[str] | None = Field(default=None)


class ConversationMessageRequest(BaseModel):
    role: str = Field(..., pattern="^(user|ai)$")
    text: str = Field(..., max_length=10000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    title: str | None = Field(default=None, max_length=120)
    isVoice: bool | None = Field(default=None)
    active_topic: str | None = Field(default=None, max_length=160)
    active_section: str | None = Field(default=None, max_length=160)
    offered_options: list[str] | None = Field(default=None)


@app.get("/api/conversations")
def api_list_conversations(request: Request):
    user = _require_session_user(request)
    try:
        ensure_conversation_tables()
        return {"conversations": db_list_conversations(employee_id=user["employee_id"])}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")


@app.get("/api/conversations/{conversation_id}")
def api_get_conversation(conversation_id: str, request: Request):
    user = _require_session_user(request)
    try:
        conv = db_get_conversation(conversation_id, employee_id=user["employee_id"])
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conv


@app.post("/api/conversations")
def api_upsert_conversation(req: ConversationUpsertRequest, request: Request):
    user = _require_session_user(request)
    try:
        ensure_conversation_tables()
        return db_upsert_conversation(
            conversation_id=req.id,
            employee_id=user["employee_id"],
            title=req.title,
            is_voice=req.isVoice,
            active_topic=req.active_topic,
            active_section=req.active_section,
            offered_options=req.offered_options,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")


@app.patch("/api/conversations/{conversation_id}")
def api_patch_conversation(conversation_id: str, req: ConversationPatchRequest, request: Request):
    user = _require_session_user(request)
    try:
        conv = db_patch_conversation(
            conversation_id=conversation_id,
            employee_id=user["employee_id"],
            title=req.title,
            is_voice=req.isVoice,
            active_topic=req.active_topic,
            active_section=req.active_section,
            offered_options=req.offered_options,
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conv


@app.delete("/api/conversations/{conversation_id}")
def api_delete_conversation(conversation_id: str, request: Request):
    user = _require_session_user(request)
    try:
        ok = db_delete_conversation(conversation_id, employee_id=user["employee_id"])
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")
    return {"deleted": ok, "id": conversation_id}


@app.post("/api/conversations/{conversation_id}/messages")
def api_append_message(conversation_id: str, req: ConversationMessageRequest, request: Request):
    user = _require_session_user(request)
    try:
        ensure_conversation_tables()
        msg = db_append_message(
            conversation_id=conversation_id,
            employee_id=user["employee_id"],
            role=req.role,
            text=req.text,
            metadata=req.metadata,
            title=req.title,
            is_voice=req.isVoice,
            active_topic=req.active_topic,
            active_section=req.active_section,
            offered_options=req.offered_options,
        )
        return {"message": msg}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database error: {exc}")


# ===== ADMIN ENDPOINTS (full visibility across all employees & tickets) =====
@app.get("/api/employees")
@app.get("/api/admin/employees")
async def api_employees():
    res = await call_mcp_tool("list_employees", {})
    if "error" in res:
        raise HTTPException(status_code=503, detail=res["error"])
    return res


@app.get("/api/admin/tickets")
async def api_admin_tickets():
    res = await call_mcp_tool("list_tickets", {})
    if "error" in res:
        raise HTTPException(status_code=503, detail=res["error"])
    return res


@app.patch("/api/admin/tickets/{ticket_id}")
async def api_admin_update_ticket_status(ticket_id: str, req: TicketStatusRequest):
    res = await call_mcp_tool("update_ticket_status", {"ticket_id": ticket_id, "status": req.status})
    if "error" in res:
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.get("/api/admin/tickets/{ticket_id}/comments")
def api_admin_get_ticket_comments(ticket_id: str):
    return {"comments": TICKET_COMMENTS.get(ticket_id.upper(), [])}


@app.post("/api/admin/tickets/{ticket_id}/comments")
def api_admin_add_ticket_comment(ticket_id: str, req: TicketCommentRequest):
    tid = ticket_id.upper()
    entry = {
        "author": req.author,
        "body": req.body,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    TICKET_COMMENTS.setdefault(tid, []).append(entry)
    return {"comment": entry, "comments": TICKET_COMMENTS[tid]}


# ===== USER-SCOPED TICKET ENDPOINTS (session employee_id enforced unconditionally) =====
@app.get("/api/tickets")
async def api_tickets(request: Request):
    user = _require_session_user(request)
    res = await call_mcp_tool("list_tickets", {"employee_id": user["employee_id"]})
    if "error" in res:
        raise HTTPException(status_code=503, detail=res["error"])
    return res


@app.post("/api/tickets")
async def api_create_ticket(req: TicketCreateRequest, request: Request):
    user = _require_session_user(request)
    payload = req.model_dump()
    payload["employee_id"] = user["employee_id"]  # Never trust client-supplied employee_id!
    res = await call_mcp_tool("create_ticket", payload)
    if "error" in res:
        raise HTTPException(status_code=503, detail=res["error"])
    METRICS["tickets_created"] += 1
    return res


@app.patch("/api/tickets/{ticket_id}")
async def api_update_ticket_status(ticket_id: str, req: TicketStatusRequest, request: Request):
    user = _require_session_user(request)
    own = await call_mcp_tool("list_tickets", {"employee_id": user["employee_id"]})
    own_ids = {t.get("ticket_id", "").upper() for t in (own.get("tickets") or [])}
    if ticket_id.upper() not in own_ids:
        raise HTTPException(status_code=403, detail="You can only update your own tickets.")
    res = await call_mcp_tool("update_ticket_status", {"ticket_id": ticket_id, "status": req.status})
    if "error" in res:
        raise HTTPException(status_code=400, detail=res["error"])
    return res


@app.get("/api/tickets/{ticket_id}/comments")
async def api_get_ticket_comments(ticket_id: str, request: Request):
    user = _require_session_user(request)
    own = await call_mcp_tool("list_tickets", {"employee_id": user["employee_id"]})
    own_ids = {t.get("ticket_id", "").upper() for t in (own.get("tickets") or [])}
    if ticket_id.upper() not in own_ids:
        raise HTTPException(status_code=403, detail="You can only view comments on your own tickets.")
    return {"comments": TICKET_COMMENTS.get(ticket_id.upper(), [])}


@app.post("/api/tickets/{ticket_id}/comments")
async def api_add_ticket_comment(ticket_id: str, req: TicketCommentRequest, request: Request):
    user = _require_session_user(request)
    own = await call_mcp_tool("list_tickets", {"employee_id": user["employee_id"]})
    own_ids = {t.get("ticket_id", "").upper() for t in (own.get("tickets") or [])}
    if ticket_id.upper() not in own_ids:
        raise HTTPException(status_code=403, detail="You can only comment on your own tickets.")
    tid = ticket_id.upper()
    entry = {
        "author": user["full_name"],
        "body": req.body,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    TICKET_COMMENTS.setdefault(tid, []).append(entry)
    return {"comment": entry, "comments": TICKET_COMMENTS[tid]}


@app.get("/api/policies")
def api_policies():
    rag = get_rag()
    docs = rag.list_documents()
    return {
        "documents": docs,
        "total_documents": len(docs),
        "total_chunks": rag.collection.count(),
    }


@app.post("/api/policies/reindex")
def api_reindex_policies():
    rag = get_rag()
    stats = rag.index_policies(reset=True)
    flagged = []
    try:
        flagged = mark_charts_needs_review_on_reindex()
    except Exception:
        flagged = []
    return {"status": "reindexed", "charts_marked_needs_review": flagged, **stats}


@app.get("/api/audit")
def api_audit():
    return {"events": list(AUDIT_LOG), "count": len(AUDIT_LOG)}


@app.get("/api/metrics")
def api_metrics():
    samples = list(METRICS["latency_samples"])
    avg_latency = int(sum(samples) / len(samples)) if samples else 0
    return {
        "total_queries": METRICS["total_queries"],
        "voice_queries": METRICS["voice_queries"],
        "rag_queries": METRICS["rag_queries"],
        "mcp_queries": METRICS["mcp_queries"],
        "tickets_created": METRICS["tickets_created"],
        "injections_blocked": METRICS["injections_blocked"],
        "out_of_scope_refused": METRICS["out_of_scope_refused"],
        "pii_redactions": METRICS["pii_redactions"],
        "avg_latency_ms": avg_latency,
    }

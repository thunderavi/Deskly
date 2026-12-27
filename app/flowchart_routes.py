"""FastAPI routes for Deskly Flowchart Studio (Phase 1).

Enforces server-side RBAC using the authenticated session cookie and DEMO_ADMIN_IDS.
Under Demo Login, this is demo protection only (not production authentication).
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth import SESSION_COOKIE_NAME, get_session_user
from app.voice import AVAILABLE_VOICES, synthesize_speech_with_timings
import base64
from app.flowchart_tools import (
    FlowchartValidationError,
    GuardrailBlockedError,
    VersionConflictError,
    add_test,
    ai_answer_narration_qa,
    ai_create_flowchart_from_policy,
    ai_generate_flowchart,
    ai_generate_narration,
    ai_patch_flowchart,
    ai_plan_flowchart,
    apply_patch_batch,
    create_flowchart,
    delete_flowchart,
    ensure_flowchart_tables,
    find_matching_flowchart,
    get_flowchart,
    list_flowcharts,
    list_versions,
    restore_version,
    run_test,
    save_full_flowchart,
    set_flowchart_status,
)

router = APIRouter(prefix="/api/flowcharts", tags=["flowchart-studio"])


def _demo_admin_ids() -> set[str]:
    raw = os.getenv("DEMO_ADMIN_IDS", "E102")
    return {x.strip().upper() for x in raw.split(",") if x.strip()}


def _is_flowchart_admin(user: dict[str, Any]) -> bool:
    return str(user.get("employee_id") or "").upper() in _demo_admin_ids()


def _require_user(request: Request) -> tuple[dict[str, Any], bool]:
    user = get_session_user(request.cookies.get(SESSION_COOKIE_NAME))
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to access Flowchart Studio.")
    return user, _is_flowchart_admin(user)


def _require_admin(request: Request) -> dict[str, Any]:
    user, is_admin = _require_user(request)
    if not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Only Flowchart Admins can create, edit, delete, or publish flowcharts. Employees can view published charts.",
        )
    return user


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class PlanRequest(BaseModel):
    description: str = Field(..., min_length=4, max_length=2000)
    clarifications: str = Field(default="", max_length=1500)


class ConfirmCreateRequest(BaseModel):
    description: str = Field(..., min_length=4, max_length=2000)
    title: str = Field(default="", max_length=160)
    category: str = Field(default="Process", max_length=32)
    clarifications: str = Field(default="", max_length=1500)
    conversation_id: str = Field(default="", max_length=64)
    plan: dict[str, Any] = Field(default_factory=dict)


class DirectCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=160)
    description: str = Field(default="", max_length=500)
    category: str = Field(default="Process", max_length=32)
    graph: dict[str, Any]
    tests: list[dict[str, Any]] = Field(default_factory=list)
    plan: dict[str, Any] = Field(default_factory=dict)
    source_policy: str = Field(default="", max_length=160)
    conversation_id: str = Field(default="", max_length=64)


class SaveCanvasRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    title: str | None = None
    description: str | None = None
    category: str | None = None
    graph: dict[str, Any] | None = None
    tests: list[dict[str, Any]] | None = None
    summary: str = Field(default="Saved edits", max_length=240)


class PatchRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    instruction: str | None = Field(default=None, max_length=1200)
    ops: list[dict[str, Any]] | None = None
    summary: str = Field(default="", max_length=240)


class PublishRequest(BaseModel):
    status: Literal["draft", "published", "needs_review"]


class FromPolicyRequest(BaseModel):
    topic_or_file: str = Field(..., min_length=2, max_length=300)
    title: str = Field(default="", max_length=160)
    category: str = Field(default="IT", max_length=32)
    conversation_id: str = Field(default="", max_length=64)


class AddTestRequest(BaseModel):
    expected_version: int = Field(..., ge=1)
    test: dict[str, Any]


class RunTestRequest(BaseModel):
    test_id: str | None = None


class RestoreRequest(BaseModel):
    expected_version: int = Field(..., ge=1)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/permissions")
def api_permissions(request: Request):
    user, is_admin = _require_user(request)
    return {
        "employee_id": user["employee_id"],
        "full_name": user["full_name"],
        "is_admin": is_admin,
        "can_edit": is_admin,
        "demo_admin_ids": sorted(_demo_admin_ids()),
        "notice": "Demo login RBAC is enforced on the server for evaluation only — not production authentication.",
    }


@router.get("")
def api_list_flowcharts(request: Request):
    _, is_admin = _require_user(request)
    ensure_flowchart_tables()
    return {"flowcharts": list_flowcharts(is_admin=is_admin), "is_admin": is_admin}


@router.get("/match")
def api_match_flowchart(q: str, request: Request):
    """Find best matching flowchart for chat/voice ('Show the lost laptop process')."""
    _, is_admin = _require_user(request)
    ensure_flowchart_tables()
    fc = find_matching_flowchart(q, is_admin=is_admin)
    return {"found": bool(fc), "flowchart": fc, "is_admin": is_admin}


@router.get("/{flowchart_id}")
def api_get_flowchart(flowchart_id: str, request: Request):
    _, is_admin = _require_user(request)
    fc = get_flowchart(flowchart_id, is_admin=is_admin)
    if not fc:
        raise HTTPException(status_code=404, detail="Flowchart not found or not published.")
    return {"flowchart": fc}


@router.get("/{flowchart_id}/versions")
def api_list_versions(flowchart_id: str, request: Request):
    _, is_admin = _require_user(request)
    if not get_flowchart(flowchart_id, is_admin=is_admin):
        raise HTTPException(status_code=404, detail="Flowchart not found.")
    return {"versions": list_versions(flowchart_id)}


@router.get("/{flowchart_id}/tokens")
def api_token_summary(flowchart_id: str, request: Request):
    _, is_admin = _require_user(request)
    if not get_flowchart(flowchart_id, is_admin=is_admin):
        raise HTTPException(status_code=404, detail="Flowchart not found.")
    vers = list_versions(flowchart_id)
    create_calls = [v["token_usage"] for v in vers if (v.get("token_usage") or {}).get("operation") == "create"]
    patch_calls = [v["token_usage"] for v in vers if (v.get("token_usage") or {}).get("operation") == "patch"]
    return {
        "flowchart_id": flowchart_id,
        "create_calls": create_calls,
        "patch_calls": patch_calls,
        "avg_create_tokens": round(sum(c.get("total_tokens", 0) for c in create_calls) / len(create_calls), 1) if create_calls else 0,
        "avg_patch_tokens": round(sum(c.get("total_tokens", 0) for c in patch_calls) / len(patch_calls), 1) if patch_calls else 0,
    }


@router.post("/plan")
async def api_plan(req: PlanRequest, request: Request):
    """Phase 1 step 1: Plan & clarify — does NOT create the chart yet."""
    _require_admin(request)
    try:
        plan = await asyncio.to_thread(ai_plan_flowchart, req.description, req.clarifications)
        return {"plan": plan}
    except GuardrailBlockedError as exc:
        raise HTTPException(status_code=400, detail={"blocked": True, "reason": exc.reason, "message": exc.message})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Planning service error: {exc}")


@router.post("/from-policy")
async def api_create_from_policy(req: FromPolicyRequest, request: Request):
    """Build a draft flowchart strictly from the FULL matching policy file with Python quote verification."""
    user = _require_admin(request)
    ensure_flowchart_tables()
    try:
        graph, tests, usage, src_file, hashes, qstats = await asyncio.to_thread(
            ai_create_flowchart_from_policy,
            req.topic_or_file,
            req.title,
            req.category,
        )
        fc = create_flowchart(
            owner_id=user["employee_id"],
            title=req.title or f"{req.topic_or_file.strip()[:60]} Process",
            description=f"Generated strictly from policy file: {src_file}",
            category=req.category or "IT",
            graph=graph,
            tests=tests,
            plan={
                "source_file": src_file,
                "quote_verification": qstats,
                "token_usage": usage,
            },
            source_policy=src_file,
            source_hashes=hashes,
            conversation_id=req.conversation_id,
            actor="ai",
            token_usage=usage,
            auto_layout=False,
        )
        return {"flowchart": fc, "quote_verification": qstats, "token_usage": usage}
    except GuardrailBlockedError as exc:
        raise HTTPException(status_code=400, detail={"blocked": True, "reason": exc.reason, "message": exc.message})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Policy flowchart generation error: {exc}")


@router.post("/confirm")
async def api_confirm_create(req: ConfirmCreateRequest, request: Request):
    """Phase 1 step 2: Build and persist flowchart ONLY after user confirms."""
    user = _require_admin(request)
    ensure_flowchart_tables()
    try:
        graph, tests, usage, src_summary = await asyncio.to_thread(
            ai_generate_flowchart,
            req.description,
            req.title,
            req.category,
            req.clarifications,
            req.plan.get("sources") if isinstance(req.plan, dict) else None,
        )
        fc = create_flowchart(
            owner_id=user["employee_id"],
            title=req.title or req.plan.get("suggested_title") or "Workflow Flowchart",
            description=req.description[:500],
            category=req.category or req.plan.get("category") or "Process",
            graph=graph,
            tests=tests,
            plan={**req.plan, "clarifications": req.clarifications, "token_usage": usage},
            source_policy=src_summary,
            conversation_id=req.conversation_id,
            actor="ai",
            token_usage=usage,
            auto_layout=False,
        )
        return {"flowchart": fc, "token_usage": usage}
    except GuardrailBlockedError as exc:
        raise HTTPException(status_code=400, detail={"blocked": True, "reason": exc.reason, "message": exc.message})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Flowchart generation error: {exc}")


@router.post("")
def api_direct_create(req: DirectCreateRequest, request: Request):
    """Validated create_flowchart tool endpoint (Admin only)."""
    user = _require_admin(request)
    ensure_flowchart_tables()
    try:
        fc = create_flowchart(
            owner_id=user["employee_id"],
            title=req.title,
            description=req.description,
            category=req.category,
            graph=req.graph,
            tests=req.tests,
            plan=req.plan,
            source_policy=req.source_policy,
            conversation_id=req.conversation_id,
            actor="user",
            auto_layout=True,
        )
        return {"flowchart": fc}
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.patch("/{flowchart_id}")
def api_save_canvas(flowchart_id: str, req: SaveCanvasRequest, request: Request):
    _require_admin(request)
    try:
        fc = save_full_flowchart(
            flowchart_id=flowchart_id,
            expected_version=req.expected_version,
            graph=req.graph,
            tests=req.tests,
            title=req.title,
            description=req.description,
            category=req.category,
            summary=req.summary,
            actor="user",
        )
        return {"flowchart": fc}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except VersionConflictError as exc:
        raise HTTPException(status_code=409, detail={"error": "version_conflict", "expected": exc.expected, "actual": exc.actual, "message": str(exc)})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/{flowchart_id}/patch")
async def api_patch(flowchart_id: str, req: PatchRequest, request: Request):
    """Apply validated minimal patch ops (structured `ops` OR natural-language `instruction`)."""
    _require_admin(request)
    fc = get_flowchart(flowchart_id, is_admin=True)
    if not fc:
        raise HTTPException(status_code=404, detail="Flowchart not found.")
    if int(req.expected_version) != int(fc["version"]):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "version_conflict",
                "expected": req.expected_version,
                "actual": fc["version"],
                "message": f"Version conflict: expected v{req.expected_version}, but chart is now at v{fc['version']}.",
            },
        )

    usage: dict[str, Any] = {}
    actor = "user"
    summary = req.summary
    try:
        if req.ops:
            ops = req.ops
        elif req.instruction and req.instruction.strip():
            actor = "ai"
            ops, ai_summary, usage = await asyncio.to_thread(ai_patch_flowchart, fc, req.instruction)
            summary = summary or ai_summary
        else:
            raise HTTPException(status_code=400, detail="Provide either 'ops' or 'instruction'.")

        updated = apply_patch_batch(
            flowchart_id=flowchart_id,
            expected_version=req.expected_version,
            ops=ops,
            actor=actor,
            summary=summary,
            token_usage=usage,
        )
        return {
            "flowchart": updated,
            "applied_ops": updated.get("applied_ops", []),
            "token_usage": usage,
        }
    except GuardrailBlockedError as exc:
        raise HTTPException(status_code=400, detail={"blocked": True, "reason": exc.reason, "message": exc.message})
    except VersionConflictError as exc:
        raise HTTPException(status_code=409, detail={"error": "version_conflict", "expected": exc.expected, "actual": exc.actual, "message": str(exc)})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{flowchart_id}/publish")
def api_publish(flowchart_id: str, req: PublishRequest, request: Request):
    _require_admin(request)
    try:
        fc = set_flowchart_status(flowchart_id, req.status)
        return {"flowchart": fc}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{flowchart_id}/tests")
def api_add_test(flowchart_id: str, req: AddTestRequest, request: Request):
    _require_admin(request)
    try:
        updated = add_test(flowchart_id, req.expected_version, req.test, actor="user")
        return {"flowchart": updated}
    except VersionConflictError as exc:
        raise HTTPException(status_code=409, detail={"error": "version_conflict", "expected": exc.expected, "actual": exc.actual, "message": str(exc)})
    except FlowchartValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{flowchart_id}/tests/run")
def api_run_tests(flowchart_id: str, req: RunTestRequest, request: Request):
    _, is_admin = _require_user(request)
    try:
        return run_test(flowchart_id, test_id=req.test_id, is_admin=is_admin)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{flowchart_id}/restore/{target_version}")
def api_restore(flowchart_id: str, target_version: int, req: RestoreRequest, request: Request):
    _require_admin(request)
    try:
        fc = restore_version(flowchart_id, target_version, req.expected_version)
        return {"flowchart": fc}
    except VersionConflictError as exc:
        raise HTTPException(status_code=409, detail={"error": "version_conflict", "expected": exc.expected, "actual": exc.actual, "message": str(exc)})
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class NarrationRequest(BaseModel):
    force: bool = False


class NarrationAudioRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    voice: str = Field(default="en-US-AriaNeural", max_length=64)


class NarrationQARequest(BaseModel):
    current_node_id: str = Field(default="", max_length=32)
    question: str = Field(..., min_length=1, max_length=600)


@router.post("/{flowchart_id}/narration")
async def api_flowchart_narration(flowchart_id: str, req: NarrationRequest, request: Request):
    """Read-only per-node narration script (cached, batched 1 Groq call, available to everyone for published charts)."""
    _, is_admin = _require_user(request)
    fc = get_flowchart(flowchart_id, is_admin=is_admin)
    if not fc:
        raise HTTPException(status_code=404, detail="Flowchart not found or not published.")
    try:
        narr = await asyncio.to_thread(ai_generate_narration, fc, req.force)
        return {"flowchart_id": flowchart_id, "narration": narr}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Narration error: {exc}")


@router.post("/{flowchart_id}/narration/audio")
async def api_flowchart_narration_audio(flowchart_id: str, req: NarrationAudioRequest, request: Request):
    """Synthesize edge-tts audio with exact WordBoundary timings for one node caption."""
    _, is_admin = _require_user(request)
    if not get_flowchart(flowchart_id, is_admin=is_admin):
        raise HTTPException(status_code=404, detail="Flowchart not found or not published.")
    chosen_voice = req.voice if req.voice in AVAILABLE_VOICES else "en-US-AriaNeural"
    try:
        audio_bytes, timings = await synthesize_speech_with_timings(req.text, voice=chosen_voice)
        return {
            "audio_base64": base64.b64encode(audio_bytes).decode("utf-8"),
            "word_timings": timings,
            "voice": chosen_voice,
        }
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TTS error: {exc}")


@router.post("/{flowchart_id}/narration/qa")
async def api_flowchart_narration_qa(flowchart_id: str, req: NarrationQARequest, request: Request):
    """Guarded brief answer when user interrupts Voice Explanation mode."""
    _, is_admin = _require_user(request)
    fc = get_flowchart(flowchart_id, is_admin=is_admin)
    if not fc:
        raise HTTPException(status_code=404, detail="Flowchart not found or not published.")
    try:
        return await asyncio.to_thread(ai_answer_narration_qa, fc, req.current_node_id, req.question)
    except GuardrailBlockedError as exc:
        raise HTTPException(status_code=400, detail={"blocked": True, "reason": exc.reason, "message": exc.message})
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Q&A error: {exc}")


@router.delete("/{flowchart_id}")
def api_delete(flowchart_id: str, request: Request):
    _require_admin(request)
    if not delete_flowchart(flowchart_id):
        raise HTTPException(status_code=404, detail="Flowchart not found.")
    return {"deleted": True}

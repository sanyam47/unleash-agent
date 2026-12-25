"""
Unleash Mobile PWA Backend Router (Milestone B).

Provides secure, token-authenticated remote control of your full Unleash-Agent desktop:
  - Designed to be reached over a private Tailscale mesh (never public port forwarding).
  - Fails closed (HTTP 401) on all /api/mobile/* endpoints unless a valid pairing token
    is supplied via `X-Unleash-Token`, `Authorization: Bearer <token>`, or `?token=`.
  - `/api/mobile/pair-info` is strictly localhost-only (`127.0.0.1` / `::1`) so your
    desktop can reveal/rotate the token without exposing it over the network.
  - Endpoints cover Text Chat, Live Voice Call Turns, Lab Approvals/Sim Lab/Patches,
    Active Task Control, Quick OS Actions, and On-Demand Laptop Screen Snapshots.
"""

from __future__ import annotations

import hmac
import io
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/mobile", tags=["Unleash Mobile PWA"])

MOBILE_AUTH_PATH = Path(__file__).resolve().parent.parent / "data" / "mobile_auth.json"
_AUTH_LOCK = threading.RLock()


def _load_or_create_token(rotate: bool = False) -> Dict[str, Any]:
    with _AUTH_LOCK:
        MOBILE_AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        if not rotate and MOBILE_AUTH_PATH.exists():
            try:
                data = json.loads(MOBILE_AUTH_PATH.read_text(encoding="utf-8"))
                tok = str(data.get("token") or "").strip()
                if len(tok) >= 16:
                    return data
            except Exception:
                pass
        data = {
            "token": secrets.token_urlsafe(24),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        MOBILE_AUTH_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data


def get_mobile_token() -> str:
    return str(_load_or_create_token(rotate=False)["token"])


def _extract_request_token(request: Request, token_q: Optional[str]) -> str:
    hdr = (request.headers.get("X-Unleash-Token") or "").strip()
    if hdr:
        return hdr
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (token_q or "").strip()


def require_mobile_auth(request: Request, token: Optional[str] = Query(default=None)) -> str:
    expected = get_mobile_token()
    provided = _extract_request_token(request, token)
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing pairing token.")
    return provided


def _require_localhost(request: Request) -> None:
    host = (request.client.host if request.client else "").strip().lower()
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Pairing info is strictly localhost-only.")


@router.get("/pair-info")
def get_pair_info_endpoint(request: Request) -> Dict[str, Any]:
    """Localhost-only endpoint returning the mobile pairing token & URL hint."""
    _require_localhost(request)
    info = _load_or_create_token(rotate=False)
    return {
        "status": "success",
        "token": info["token"],
        "created_at": info.get("created_at"),
        "mobile_path": "/mobile",
        "note": "Access remotely over Tailscale using http://<tailscale-ip>:8001/mobile",
    }


@router.post("/pair-rotate")
def rotate_pair_token_endpoint(request: Request) -> Dict[str, Any]:
    """Localhost-only endpoint rotating the mobile pairing token (revokes old phones)."""
    _require_localhost(request)
    info = _load_or_create_token(rotate=True)
    return {"status": "success", "token": info["token"], "created_at": info.get("created_at")}


@router.get("/overview", dependencies=[Depends(require_mobile_auth)])
def mobile_overview_endpoint() -> Dict[str, Any]:
    """Compact live status snapshot for the mobile home & Laptop tabs."""
    telemetry: Dict[str, Any] = {}
    try:
        from backend.core.workstation_sensors import get_full_workstation_telemetry
        telemetry = get_full_workstation_telemetry(skip_idle_gpu_poll=True) or {}
    except Exception:
        pass

    active_model = ""
    try:
        from backend.core.wake_word_listener import _get_active_voice_model
        active_model = _get_active_voice_model()
    except Exception:
        pass

    pending_count = 0
    try:
        from backend.core.cognitive_loop import list_proposals
        pending_count = len(list_proposals(status="pending", limit=20))
    except Exception:
        pass

    active_tasks_count = 0
    try:
        from backend.core.task_daemon import list_active_tasks
        active_tasks_count = len(list_active_tasks())
    except Exception:
        pass

    return {
        "status": "success",
        "active_model": active_model,
        "pending_suggestions": pending_count,
        "active_tasks_count": active_tasks_count,
        "ram": telemetry.get("ram") or {},
        "battery": telemetry.get("battery") or {},
        "gpu": telemetry.get("gpu") or {},
        "active_window": telemetry.get("active_window") or {},
    }


class MobileChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    speak: bool = Field(default=False)


@router.post("/chat", dependencies=[Depends(require_mobile_auth)])
def mobile_chat_endpoint(req: MobileChatRequest) -> Dict[str, Any]:
    """Routes a mobile text message through your active Chat Arena model & executive pilot."""
    from backend.core.unleash_executive import dispatch_unleash_executive_action
    from backend.core.wake_word_listener import _get_active_voice_model

    model = _get_active_voice_model()
    res = dispatch_unleash_executive_action(req.message.strip(), model=model)
    if isinstance(res, dict):
        return {
            "status": res.get("status", "success"),
            "action": res.get("action", "conversational"),
            "reply": str(res.get("reply") or ""),
            "model": model,
            "url": res.get("url"),
        }
    return {
        "status": "error",
        "action": "none",
        "reply": "Could not reach your local model. Make sure Ollama is running on your PC.",
        "model": model,
    }


@router.post("/voice-turn", dependencies=[Depends(require_mobile_auth)])
def mobile_voice_turn_endpoint(req: MobileChatRequest) -> Dict[str, Any]:
    """
    Live Call Mode turn handler: executes the spoken command/message on your laptop
    and returns the text reply cleanly so the phone speaks it back immediately.
    """
    out = mobile_chat_endpoint(req)
    out["call_mode"] = True
    return out


@router.get("/lab", dependencies=[Depends(require_mobile_auth)])
def mobile_lab_endpoint() -> Dict[str, Any]:
    """Returns pending suggestions, recent Sim Lab runs, and self-patch runs for the mobile Lab tab."""
    proposals: List[Dict[str, Any]] = []
    sim_runs: List[Dict[str, Any]] = []
    patches: List[Dict[str, Any]] = []
    try:
        from backend.core.cognitive_loop import list_proposals
        proposals = list_proposals(status="pending", limit=20)
    except Exception:
        pass
    try:
        from backend.core.sim_lab import list_sim_runs
        sim_runs = list_sim_runs(limit=10)
    except Exception:
        pass
    try:
        from backend.core.self_patcher import list_self_patches
        patches = list_self_patches(limit=10)
    except Exception:
        pass
    return {
        "status": "success",
        "proposals": proposals,
        "sim_runs": sim_runs,
        "patches": patches,
    }


class MobileResolveRequest(BaseModel):
    action: str = Field(..., description="'approve' or 'dismiss'")


@router.post("/lab/proposals/{proposal_id}/resolve", dependencies=[Depends(require_mobile_auth)])
def mobile_resolve_proposal_endpoint(proposal_id: str, req: MobileResolveRequest) -> Dict[str, Any]:
    from backend.core.cognitive_loop import resolve_proposal
    res = resolve_proposal(proposal_id=proposal_id, action=req.action)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error", "Could not resolve proposal."))
    return res


@router.post("/lab/patches/{patch_id}/apply", dependencies=[Depends(require_mobile_auth)])
def mobile_apply_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    from backend.core.self_patcher import apply_verified_patch
    res = apply_verified_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Patch could not be applied."))
    return res


@router.post("/lab/patches/{patch_id}/rollback", dependencies=[Depends(require_mobile_auth)])
def mobile_rollback_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    from backend.core.self_patcher import rollback_patch
    res = rollback_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Rollback failed."))
    return res


@router.get("/tasks", dependencies=[Depends(require_mobile_auth)])
def mobile_tasks_endpoint() -> Dict[str, Any]:
    from backend.core.task_daemon import list_active_tasks
    tasks = list_active_tasks()
    return {"status": "success", "count": len(tasks), "tasks": tasks}


class MobileTaskControlRequest(BaseModel):
    action: str = Field(..., description="'pause', 'resume', or 'cancel'")


@router.post("/tasks/{task_id}/control", dependencies=[Depends(require_mobile_auth)])
def mobile_task_control_endpoint(task_id: str, req: MobileTaskControlRequest) -> Dict[str, Any]:
    from backend.core.task_daemon import pause_task, resume_task, cancel_task
    act = req.action.strip().lower()
    if act == "pause":
        return pause_task(task_id)
    if act == "resume":
        return resume_task(task_id)
    if act == "cancel":
        return cancel_task(task_id)
    raise HTTPException(status_code=400, detail="action must be 'pause', 'resume', or 'cancel'.")


class MobileQuickActionRequest(BaseModel):
    action: str = Field(..., description="volume_up|volume_down|volume_mute|lock_workstation|open_app|pointer_dismiss")
    target: Optional[str] = Field(default=None)


@router.post("/quick-action", dependencies=[Depends(require_mobile_auth)])
def mobile_quick_action_endpoint(req: MobileQuickActionRequest) -> Dict[str, Any]:
    act = req.action.strip().lower()
    if act in ("volume_up", "volume_down", "volume_mute", "lock_workstation"):
        from backend.core.unleash_executive import system_control
        res = system_control(act)
        return {"status": "success", "action": act, "result": res}
    if act == "open_app":
        app_name = (req.target or "").strip()
        if not app_name:
            raise HTTPException(status_code=400, detail="target app name required for open_app.")
        from backend.core.unleash_executive import launch_app
        res = launch_app(app_name)
        return {"status": res.get("status", "success"), "action": act, "target": app_name, "result": res}
    if act == "pointer_dismiss":
        from backend.core.pointer_overlay import dismiss_screen_pointer
        return dismiss_screen_pointer()
    raise HTTPException(status_code=400, detail=f"Unsupported quick action: {act}")


@router.get("/screen", dependencies=[Depends(require_mobile_auth)])
def mobile_screen_snapshot_endpoint() -> Response:
    """Returns a compressed on-demand JPEG snapshot of your laptop screen."""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        # Resize cleanly for mobile bandwidth (max 1280px wide)
        if img.width > 1280:
            ratio = 1280.0 / float(img.width)
            img = img.resize((1280, int(round(img.height * ratio))))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=68)
        return Response(content=buf.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Screen capture unavailable: {exc}")

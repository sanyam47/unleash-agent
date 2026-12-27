"""
Async Subagent Orchestrator for Unleash-Agent.

Uses the practical 2-axis guardrail policy from `adaptive_tier.resolve_subagent_policy`:
  - Axis 1 (Model Tier): enables spawning on `balanced` & `frontier` (blocked on `compact`).
  - Axis 2 (Hardware Tier): runs `1` at a time (sequential relay) on CPU / edge GPUs
    so Ollama never OOMs, `3` on 20GB+ pro GPUs, and `5` truly parallel on Cloud APIs.
  - Max depth is strictly `1` (no infinite recursive spawning).
  - Completion events broadcast over the existing SSE stream (`background_jobs.publish_background_event`).
"""

from __future__ import annotations

import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional

_MAX_RETAINED_SUBAGENTS = 40
_LOCK = threading.RLock()
_SUBAGENTS: Dict[str, Dict[str, Any]] = {}
_SUBAGENT_ORDER: List[str] = []
_SLOTS_LOCK = threading.Lock()
_SLOTS: Dict[int, threading.Semaphore] = {}


def _get_concurrency_semaphore(max_concurrent: int) -> threading.Semaphore:
    cap = max(1, int(max_concurrent))
    with _SLOTS_LOCK:
        sem = _SLOTS.get(cap)
        if sem is None:
            sem = threading.Semaphore(cap)
            _SLOTS[cap] = sem
        return sem


def _snapshot(rec: Dict[str, Any]) -> Dict[str, Any]:
    now = rec.get("finished_ts") if rec.get("finished_ts") is not None else time.time()
    return {
        "event_type": "subagent",
        "subagent_id": rec["subagent_id"],
        "role": rec["role"],
        "model": rec["model"],
        "model_tier": rec["model_tier"],
        "hw_tier": rec["hw_tier"],
        "status": rec["status"],  # queued | running | completed | failed | killed
        "summary": str(rec.get("summary") or "")[:1200],
        "created_files": list(rec.get("created_files") or []),
        "steps_taken": int(rec.get("steps_taken") or 0),
        "duration_sec": round(max(0.0, now - rec["started_ts"]), 2),
        "error": rec.get("error"),
    }


def _prune_old_unlocked() -> None:
    if len(_SUBAGENT_ORDER) <= _MAX_RETAINED_SUBAGENTS:
        return
    idx = 0
    while len(_SUBAGENT_ORDER) > _MAX_RETAINED_SUBAGENTS and idx < len(_SUBAGENT_ORDER):
        sid = _SUBAGENT_ORDER[idx]
        rec = _SUBAGENTS.get(sid)
        if rec and rec.get("status") in ("queued", "running"):
            idx += 1
            continue
        _SUBAGENT_ORDER.pop(idx)
        _SUBAGENTS.pop(sid, None)


def _default_child_runner(
    model: str,
    prompt: str,
    project_name: str,
    role: str,
    max_steps: int,
    model_tier: str,
) -> Dict[str, Any]:
    scoped_prompt = f"[Subagent Role: {role}]\n{prompt}\n\nReturn a crisp summary of findings/changes and verified file paths."
    if model_tier == "frontier":
        from backend.core.frontier_harness import run_frontier_harness
        return run_frontier_harness(
            model=model,
            user_prompt=scoped_prompt,
            project_name=project_name,
            max_steps=max_steps,
            depth=1,
        )
    from backend.core.balanced_harness import run_balanced_harness
    return run_balanced_harness(
        model=model,
        user_prompt=scoped_prompt,
        project_name=project_name,
        max_steps=max_steps,
        depth=1,
    )


def spawn_subagent(
    role: str,
    prompt: str,
    model: str,
    project_name: str = "default_project",
    depth: int = 0,
    policy_override: Optional[Dict[str, Any]] = None,
    runner_fn: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Spawns a guarded background subagent honoring the 2-axis policy."""
    clean_role = (role or "Helper Agent").strip()[:60]
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"status": "error", "error": "Subagent prompt is required."}

    if int(depth or 0) >= 1:
        return {
            "status": "error",
            "error": "Subagent depth limit reached (max_depth=1). Child subagents cannot spawn grandchildren.",
        }

    if policy_override is not None:
        policy = policy_override
    else:
        from backend.core.adaptive_tier import resolve_subagent_policy
        policy = resolve_subagent_policy(model_name=model)

    if not policy.get("can_spawn", False):
        return {
            "status": "error",
            "error": f"Subagents disabled for tier '{policy.get('model_tier')}' ({policy.get('reason')}). Execute directly instead.",
            "policy": policy,
        }

    sid = f"sub_{int(time.time())}_{secrets.token_hex(3)}"
    max_concurrent = int(policy.get("max_concurrent") or 1)
    model_tier = str(policy.get("model_tier") or "balanced")
    hw_tier = str(policy.get("hw_tier") or "edge_gpu")
    child_steps = int(policy.get("child_max_steps") or 12)
    cancel_ev = threading.Event()

    rec: Dict[str, Any] = {
        "subagent_id": sid,
        "role": clean_role,
        "prompt": clean_prompt,
        "model": model,
        "model_tier": model_tier,
        "hw_tier": hw_tier,
        "status": "queued",
        "started_ts": time.time(),
        "finished_ts": None,
        "summary": "",
        "created_files": [],
        "steps_taken": 0,
        "error": None,
        "cancel_ev": cancel_ev,
    }
    with _LOCK:
        _SUBAGENTS[sid] = rec
        _SUBAGENT_ORDER.append(sid)
        _prune_old_unlocked()

    sem = _get_concurrency_semaphore(max_concurrent)

    def _worker() -> None:
        acquired = False
        try:
            while not cancel_ev.is_set():
                if sem.acquire(timeout=0.25):
                    acquired = True
                    break
            if cancel_ev.is_set():
                with _LOCK:
                    rec["status"] = "killed"
                    rec["finished_ts"] = time.time()
                return

            with _LOCK:
                if rec["status"] == "killed":
                    return
                rec["status"] = "running"

            if runner_fn is not None:
                res = runner_fn() or {}
            else:
                res = _default_child_runner(
                    model=model,
                    prompt=clean_prompt,
                    project_name=project_name,
                    role=clean_role,
                    max_steps=child_steps,
                    model_tier=model_tier,
                ) or {}

            with _LOCK:
                rec["finished_ts"] = time.time()
                if cancel_ev.is_set() or rec["status"] == "killed":
                    rec["status"] = "killed"
                elif res.get("status") == "error":
                    rec["status"] = "failed"
                    rec["error"] = str(res.get("error") or res.get("reply") or "Subagent failed")
                    rec["summary"] = rec["error"]
                else:
                    rec["status"] = "completed"
                    rec["summary"] = str(res.get("reply") or res.get("summary") or "Completed.")
                    rec["created_files"] = list(res.get("created_files") or [])
                    rec["steps_taken"] = len(res.get("steps") or [])
        except Exception as exc:
            with _LOCK:
                rec["status"] = "failed"
                rec["error"] = str(exc)
                rec["summary"] = str(exc)
                rec["finished_ts"] = time.time()
        finally:
            if acquired:
                sem.release()
            with _LOCK:
                snap = _snapshot(rec)
            try:
                from backend.core.background_jobs import publish_background_event
                publish_background_event(snap)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True, name=f"Subagent-{sid}").start()
    return {"ok": True, **_snapshot(rec), "policy": policy}


def list_subagents() -> Dict[str, Any]:
    with _LOCK:
        items = [_snapshot(_SUBAGENTS[sid]) for sid in reversed(_SUBAGENT_ORDER) if sid in _SUBAGENTS]
    return {"status": "success", "subagents": items}


def get_subagent_status(subagent_id: str) -> Dict[str, Any]:
    with _LOCK:
        rec = _SUBAGENTS.get((subagent_id or "").strip())
        if rec is None:
            return {"status": "error", "error": f"Unknown subagent_id: {subagent_id}"}
        return _snapshot(rec)


def kill_subagent(subagent_id: str) -> Dict[str, Any]:
    with _LOCK:
        rec = _SUBAGENTS.get((subagent_id or "").strip())
        if rec is None:
            return {"status": "error", "error": f"Unknown subagent_id: {subagent_id}"}
        rec["cancel_ev"].set()
        if rec["status"] in ("queued", "running"):
            rec["status"] = "killed"
            rec["finished_ts"] = time.time()
        return {"ok": True, **_snapshot(rec)}

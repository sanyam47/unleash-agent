"""
Cognitive Reflection Daemon - Non-Hardcoded Event/Idle-Triggered Awareness.

Unlike rule-based alerts (`if ram > 90`), this module builds a compact live perception
snapshot of the workstation and asks the local LLM to decide whether to:
  - NO_ACTION        : stay completely silent (default when nothing warrants attention)
  - PREPARE_SILENTLY : log a quiet note/insight without interrupting the user
  - PROPOSE_VIA_HUD  : queue a non-intrusive Dynamic Island / Studio proposal for 1-click approval

Thermal & Noise Discipline:
  - Never polls the LLM on a tight busy loop.
  - Skips reflection when GPU thermals >= gpu_temp_ceiling_c or RAM >= ram_ceiling_pct.
  - Skips reflection when the perception fingerprint has not meaningfully changed
    (unless `force=True` or idle consolidation window elapsed).
  - Never executes destructive OS/code mutations autonomously; high-impact suggestions
    always land as pending proposals awaiting explicit user approval.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

from backend.core.paths import BASE_DIR, get_ollama_base_url

COGNITIVE_DIR = Path(__file__).resolve().parent.parent / "data" / "cognitive"
COGNITIVE_DIR.mkdir(parents=True, exist_ok=True)
COGNITIVE_DB_PATH = COGNITIVE_DIR / "unleash_cognitive.db"

_COG_LOCK = threading.RLock()
_EVENT_WATCHER_STARTED = False
_EVENT_WATCHER_STOP = threading.Event()
_VALID_DECISIONS = {"NO_ACTION", "PREPARE_SILENTLY", "PROPOSE_VIA_HUD"}
_VALID_ACTION_KINDS = {"none", "memory_note", "self_patch_proposal", "sim_lab_prep", "os_suggestion"}

_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "min_interval_sec": 180.0,
    "idle_trigger_sec": 60.0,
    "gpu_temp_ceiling_c": 78.0,
    "ram_ceiling_pct": 94.0,
    "min_confidence": 0.55,
    "model": "unleash-qlora:latest",
    "include_uia": True,
}

_STATE: Dict[str, Any] = {
    "last_fingerprint": "",
    "last_reflect_epoch": 0.0,
    "last_trigger_reason": "",
    "total_reflections": 0,
    "silent_actions_executed": 0,
    "skipped_thermal": 0,
    "skipped_unchanged": 0,
    "skipped_cooldown": 0,
    "event_watcher_active": False,
}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _get_conn() -> Generator[sqlite3.Connection, None, None]:
    COGNITIVE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(COGNITIVE_DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    try:
        yield conn
    finally:
        conn.close()


def init_cognitive_db() -> None:
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cognitive_reflections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reflection_id TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                decision TEXT NOT NULL,
                action_kind TEXT NOT NULL DEFAULT 'none',
                title TEXT DEFAULT '',
                message TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                confidence REAL DEFAULT 0.0,
                payload_json TEXT DEFAULT '{}',
                snapshot_json TEXT DEFAULT '{}',
                model_used TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cognitive_proposals (
                proposal_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                action_kind TEXT NOT NULL DEFAULT 'os_suggestion',
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                reason TEXT DEFAULT '',
                confidence REAL DEFAULT 0.0,
                payload_json TEXT DEFAULT '{}',
                resolution_note TEXT DEFAULT ''
            )
            """
        )
        conn.commit()


init_cognitive_db()


def get_cognitive_config() -> Dict[str, Any]:
    with _COG_LOCK:
        return {
            "config": dict(_CONFIG),
            "state": dict(_STATE),
        }


def configure_cognitive_loop(updates: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {
        "enabled", "min_interval_sec", "idle_trigger_sec",
        "gpu_temp_ceiling_c", "ram_ceiling_pct", "min_confidence",
        "model", "include_uia",
    }
    with _COG_LOCK:
        for k, v in (updates or {}).items():
            if k not in allowed:
                continue
            if k in ("enabled", "include_uia"):
                _CONFIG[k] = bool(v)
            elif k == "model":
                _CONFIG[k] = str(v).strip() or _CONFIG[k]
            else:
                try:
                    _CONFIG[k] = float(v)
                except (TypeError, ValueError):
                    continue
        return dict(_CONFIG)


def _get_recent_workspace_files(max_files: int = 5, max_age_sec: float = 1800.0) -> List[str]:
    """Returns recently modified source files inside BASE_DIR (fast bounded scan)."""
    now = time.time()
    recent: List[Tuple[float, str]] = []
    repo_root = Path(BASE_DIR)
    for sub in ("backend/core", "backend/api", "frontend/js"):
        d = repo_root / sub
        if not d.exists():
            continue
        try:
            for p in d.iterdir():
                if p.is_file() and p.suffix.lower() in (".py", ".js"):
                    mt = p.stat().st_mtime
                    if now - mt <= max_age_sec:
                        recent.append((mt, p.relative_to(repo_root).as_posix()))
        except Exception:
            continue
    recent.sort(reverse=True)
    return [rel for _, rel in recent[:max_files]]


def get_system_idle_seconds() -> float:
    """Reads OS user-input idle duration on Windows via GetLastInputInfo (0ms overhead)."""
    if os.name != "nt":
        return 0.0
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            millis = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
            return max(0.0, millis / 1000.0)
    except Exception:
        pass
    return 0.0


def build_perception_snapshot() -> Dict[str, Any]:
    """Assembles a lightweight live workstation context snapshot for LLM reflection."""
    snapshot: Dict[str, Any] = {
        "timestamp": _utc_iso(),
        "active_window": "",
        "uia_elements": [],
        "dev_stack": [],
        "recent_files": [],
        "open_goals": [],
        "relevant_memories": [],
        "strategy_lessons": [],
        "ram_used_pct": None,
        "gpu_temp_c": None,
        "battery_pct": None,
        "battery_ac": True,
        "active_tasks": [],
        "recent_alerts": [],
        "recent_failures": [],
    }

    try:
        from backend.core.workstation_sensors import get_full_workstation_telemetry
        tel = get_full_workstation_telemetry(skip_idle_gpu_poll=True) or {}
        aw = tel.get("active_window") or {}
        snapshot["active_window"] = str(aw.get("title") or aw.get("process") or "")[:140]
        ram = tel.get("ram") or {}
        snapshot["ram_used_pct"] = ram.get("used_percent")
        gpu = tel.get("gpu") or {}
        snapshot["gpu_temp_c"] = gpu.get("temperature_c")
        bat = tel.get("battery") or {}
        snapshot["battery_pct"] = bat.get("percent")
        snapshot["battery_ac"] = bool(bat.get("ac", True))
    except Exception:
        pass

    if _CONFIG.get("include_uia", True) and os.name == "nt":
        try:
            from backend.core.gui_pilot import get_ui_state_snapshot
            ui = get_ui_state_snapshot(limit=8) or {}
            els = ui.get("elements") or []
            snapshot["uia_elements"] = [
                f"{e.get('type', '')}:{str(e.get('name', ''))[:40]}"
                for e in els[:8]
                if e.get("name")
            ]
        except Exception:
            pass

    try:
        from backend.core.desktop_perception import get_ambient_desktop_context
        amb = get_ambient_desktop_context() or {}
        snapshot["dev_stack"] = list(amb.get("dev_stack") or [])[:6]
    except Exception:
        pass

    snapshot["recent_files"] = _get_recent_workspace_files(max_files=5)

    try:
        from backend.core.memory_pilot import list_long_horizon_goals, recall_memory
        goals = list_long_horizon_goals(status="active", limit=5) or []
        snapshot["open_goals"] = [
            {"title": str(g.get("title") or "")[:80], "status": g.get("status", "active")}
            for g in goals[:5]
        ]
        query_seed = snapshot["active_window"] or (" ".join(snapshot["dev_stack"][:2]))
        if query_seed:
            recalled = recall_memory(query_seed, top_k=3, allow_cold_import=False) or {}
            items = recalled.get("memories") or recalled.get("results") or (recalled if isinstance(recalled, list) else [])
            snapshot["relevant_memories"] = [
                str(m.get("content") or m.get("text") or "")[:120]
                for m in items[:3]
                if isinstance(m, dict) and (m.get("content") or m.get("text"))
            ]
    except Exception:
        pass

    try:
        from backend.core.habit_miner import get_strategy_lessons
        lessons = get_strategy_lessons(limit=5) or []
        snapshot["strategy_lessons"] = [
            {
                "domain": l.get("domain"),
                "outcome": l.get("outcome"),
                "lesson": str(l.get("lesson") or l.get("task_summary") or "")[:100],
            }
            for l in lessons[:5]
        ]
    except Exception:
        pass

    try:
        from backend.core.task_daemon import list_active_tasks, get_proactive_alerts
        tasks = list_active_tasks() or []
        snapshot["active_tasks"] = [
            {"title": str(t.get("title") or "")[:80], "status": t.get("status"), "progress": t.get("progress")}
            for t in tasks[:5]
        ]
        alerts = get_proactive_alerts(limit=5) or []
        snapshot["recent_alerts"] = [
            {"category": a.get("category"), "message": str(a.get("message") or "")[:120]}
            for a in alerts[:3]
        ]
    except Exception:
        pass

    try:
        from backend.core.self_patcher import list_self_patches
        recent_patches = list_self_patches(limit=5)
        snapshot["recent_failures"] = [
            {"target": p.get("target_rel_path"), "status": p.get("status"), "issue": str(p.get("issue") or "")[:100]}
            for p in recent_patches
            if p.get("status") in ("discarded", "rolled_back")
        ][:3]
    except Exception:
        pass

    return snapshot


def compute_snapshot_fingerprint(snapshot: Dict[str, Any]) -> str:
    """Computes a stable digest of meaningful state (ignores raw timestamp jitter)."""
    material = {
        "active_window": snapshot.get("active_window", ""),
        "dev_stack": sorted(snapshot.get("dev_stack") or []),
        "active_tasks": snapshot.get("active_tasks") or [],
        "recent_alerts": [a.get("category") for a in (snapshot.get("recent_alerts") or [])],
        "recent_failures": snapshot.get("recent_failures") or [],
        "ram_bucket": int((snapshot.get("ram_used_pct") or 0) // 10),
        "battery_bucket": int((snapshot.get("battery_pct") or 100) // 10),
    }
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def check_thermal_guard(snapshot: Dict[str, Any]) -> Tuple[bool, str]:
    """Ensures reflection never adds GPU/RAM pressure on a hot or saturated machine."""
    gpu_temp = snapshot.get("gpu_temp_c")
    ram_pct = snapshot.get("ram_used_pct")
    if isinstance(gpu_temp, (int, float)) and gpu_temp >= _CONFIG["gpu_temp_ceiling_c"]:
        return False, f"gpu_temp_{int(gpu_temp)}c>=ceiling_{int(_CONFIG['gpu_temp_ceiling_c'])}c"
    if isinstance(ram_pct, (int, float)) and ram_pct >= _CONFIG["ram_ceiling_pct"]:
        return False, f"ram_{int(ram_pct)}pct>=ceiling_{int(_CONFIG['ram_ceiling_pct'])}pct"
    return True, "ok"


def _build_reflection_prompt(snapshot: Dict[str, Any], recent_proposals: List[Dict[str, Any]]) -> str:
    recent_titles = [p.get("title", "") for p in recent_proposals[:5]]
    return (
        "You are the quiet cognitive reflection core of Unleash-Agent Studio.\n"
        "Review the live workstation snapshot below and decide whether to stay silent or offer one concise, "
        "genuinely useful non-intrusive preparation/proposal.\n"
        "Return STRICT JSON ONLY with keys:\n"
        '{"decision":"NO_ACTION|PREPARE_SILENTLY|PROPOSE_VIA_HUD","action_kind":"none|memory_note|self_patch_proposal|sim_lab_prep|os_suggestion",'
        '"urgency":"low|normal|high|critical",'
        '"title":"short title","message":"concise user message","reason":"brief reasoning","confidence":0.0,"payload":{}}\n'
        "Rules:\n"
        "- Default to NO_ACTION when nothing genuinely actionable changed.\n"
        "- Never repeat recent proposal titles.\n"
        "- Never claim sentience, fake hacks, or dramatized warnings.\n"
        "- For code bug suggestions, set action_kind to self_patch_proposal with payload {\"target_rel_path\":...,\"issue\":...}.\n\n"
        f"Recent proposals (do not repeat): {json.dumps(recent_titles)}\n"
        f"Snapshot: {json.dumps(snapshot, ensure_ascii=False)}\n"
    )


def parse_reflection_json(raw_text: str) -> Dict[str, Any]:
    """Parses LLM JSON verdict defensively; falls back to safe NO_ACTION on malformed output."""
    text = (raw_text or "").strip()
    if not text:
        return {"decision": "NO_ACTION", "action_kind": "none", "confidence": 0.0, "reason": "empty_output"}

    # Strip <think>...</think> blocks if model emits reasoning tokens
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()

    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        return {"decision": "NO_ACTION", "action_kind": "none", "confidence": 0.0, "reason": "non_json_output"}
    try:
        obj = json.loads(match.group(0))
        if not isinstance(obj, dict):
            raise ValueError("JSON root is not object")
    except Exception:
        return {"decision": "NO_ACTION", "action_kind": "none", "confidence": 0.0, "reason": "json_parse_error"}

    decision = str(obj.get("decision") or "NO_ACTION").upper().strip()
    if decision not in _VALID_DECISIONS:
        decision = "NO_ACTION"
    action_kind = str(obj.get("action_kind") or "none").lower().strip()
    if action_kind not in _VALID_ACTION_KINDS:
        action_kind = "none"
    try:
        conf = max(0.0, min(1.0, float(obj.get("confidence", 0.0))))
    except (TypeError, ValueError):
        conf = 0.0
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    urgency = str(obj.get("urgency") or "normal").lower().strip()
    if urgency not in ("low", "normal", "high", "critical"):
        urgency = "normal"

    return {
        "decision": decision,
        "action_kind": action_kind,
        "urgency": urgency,
        "title": str(obj.get("title") or "").strip()[:120],
        "message": str(obj.get("message") or "").strip()[:500],
        "reason": str(obj.get("reason") or "").strip()[:300],
        "confidence": conf,
        "payload": payload,
    }


def _default_llm_reflect(prompt: str, model: str) -> Tuple[str, str]:
    import urllib.request

    ollama_url = get_ollama_base_url()
    # Fast liveness probe (<0.8s) so offline Ollama fails crisply instead of hanging 15s+
    try:
        with urllib.request.urlopen(f"{ollama_url}/api/tags", timeout=0.8) as ping_resp:
            if ping_resp.status != 200:
                raise ConnectionError(f"Ollama returned HTTP {ping_resp.status}")
    except Exception as exc:
        raise ConnectionError(f"Ollama offline at {ollama_url}: {exc}") from exc

    resolved = model
    try:
        from backend.core.unleash_executive import _resolve_available_executive_model
        resolved = _resolve_available_executive_model(model, ollama_url)
    except Exception:
        pass

    body = json.dumps({
        "model": resolved,
        "prompt": prompt,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.1, "num_predict": 260},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{ollama_url}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return str(data.get("response") or ""), resolved


def list_proposals(status: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
    with _get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM cognitive_proposals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, max(1, min(100, limit))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cognitive_proposals ORDER BY created_at DESC LIMIT ?",
                (max(1, min(100, limit)),),
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def get_reflection_history(limit: int = 20) -> List[Dict[str, Any]]:
    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM cognitive_reflections ORDER BY id DESC LIMIT ?",
            (max(1, min(100, limit)),),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for col in ("payload_json", "snapshot_json"):
            key = col.replace("_json", "")
            try:
                d[key] = json.loads(d.pop(col, "{}") or "{}")
            except Exception:
                d[key] = {}
        out.append(d)
    return out


def resolve_proposal(proposal_id: str, action: str, note: str = "") -> Dict[str, Any]:
    """
    Atomically approves or dismisses a pending HUD proposal (strictly at-most-once under concurrency).
    Approved self_patch_proposals launch in the isolated sandbox.
    """
    act = (action or "").strip().lower()
    if act not in ("approve", "approved", "dismiss", "dismissed"):
        return {"status": "error", "error": "action must be 'approve' or 'dismiss'"}
    new_status = "approved" if act.startswith("approv") else "dismissed"

    # Phase 1: Atomic claim inside write transaction to prevent double-approve race conditions
    with _COG_LOCK:
        with _get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM cognitive_proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
            if not row:
                conn.rollback()
                return {"status": "error", "error": f"Proposal '{proposal_id}' not found."}
            if row["status"] != "pending":
                conn.rollback()
                return {"status": "error", "error": f"Proposal '{proposal_id}' is already {row['status']}."}
            cur = conn.execute(
                "UPDATE cognitive_proposals SET status = ?, updated_at = ?, resolution_note = ? "
                "WHERE proposal_id = ? AND status = 'pending'",
                (new_status, _utc_iso(), note or "", proposal_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return {"status": "error", "error": f"Proposal '{proposal_id}' was already resolved concurrently."}
            conn.commit()
            payload = json.loads(row["payload_json"] or "{}")
            action_kind = row["action_kind"]
            row_msg = row["message"]

    # Phase 2: Launch side effect outside DB lock (guaranteed exactly once!)
    launched: Dict[str, Any] = {}
    if new_status == "approved" and action_kind == "self_patch_proposal":
        target = str(payload.get("target_rel_path") or "").strip()
        issue = str(payload.get("issue") or row_msg or "").strip()
        if target and issue:
            try:
                from backend.core.self_patcher import start_self_patch_async
                launched = start_self_patch_async(target_rel_path=target, issue=issue)
            except Exception as exc:
                launched = {"status": "error", "error": str(exc)}
    elif new_status == "approved" and action_kind == "sim_lab_prep":
        goal = str(payload.get("goal") or row_msg or "").strip()
        if goal:
            try:
                from backend.core.sim_lab import start_simulation_lab_async
                launched = start_simulation_lab_async(goal=goal, max_rounds=3, max_minutes=5.0)
            except Exception as exc:
                launched = {"status": "error", "error": str(exc)}

    if launched and not note:
        with _COG_LOCK:
            with _get_conn() as conn:
                conn.execute(
                    "UPDATE cognitive_proposals SET resolution_note = ?, updated_at = ? WHERE proposal_id = ?",
                    (f"launched:{launched.get('status')}", _utc_iso(), proposal_id),
                )
                conn.commit()

    return {
        "status": "success",
        "proposal_id": proposal_id,
        "resolution": new_status,
        "action_kind": action_kind,
        "launched": launched,
    }


def _execute_silent_action(verdict: Dict[str, Any]) -> Dict[str, Any]:
    """Executes safe, reversible low-risk actions autonomously for PREPARE_SILENTLY decisions."""
    kind = verdict.get("action_kind", "none")
    payload = verdict.get("payload") or {}
    msg = verdict.get("message") or verdict.get("title") or ""
    result: Dict[str, Any] = {"action_kind": kind, "executed": False}

    try:
        if kind == "memory_note" and msg:
            from backend.core.memory_pilot import remember_fact
            remember_fact(
                content=f"[Cognitive Note] {verdict.get('title', '')}: {msg}".strip(),
                category="insight",
                importance=4,
            )
            result["executed"] = True
            result["detail"] = "saved_memory_note"
        elif kind == "sim_lab_prep":
            goal = str(payload.get("goal") or msg).strip()
            if goal:
                from backend.core.sim_lab import start_simulation_lab_async
                launched = start_simulation_lab_async(goal=goal, max_rounds=2, max_minutes=3.0)
                result["executed"] = launched.get("status") != "blocked"
                result["detail"] = launched
    except Exception as exc:
        result["error"] = str(exc)

    if result.get("executed"):
        with _COG_LOCK:
            _STATE["silent_actions_executed"] = int(_STATE.get("silent_actions_executed", 0)) + 1
    return result


def reflect_once(
    *,
    force: bool = False,
    trigger_reason: str = "manual_or_watchdog",
    snapshot: Optional[Dict[str, Any]] = None,
    llm_fn: Optional[Callable[[str], str]] = None,
    emit_hud_alert: bool = True,
) -> Dict[str, Any]:
    """
    Runs a single thermal-safe, transition-gated cognitive reflection cycle.
    Accepts optional `snapshot` and `llm_fn` for deterministic testing.
    """
    with _COG_LOCK:
        if not force and not _CONFIG["enabled"]:
            return {"status": "skipped", "reason": "disabled"}

        now = time.time()
        elapsed = now - float(_STATE["last_reflect_epoch"] or 0.0)
        if not force and elapsed < float(_CONFIG["min_interval_sec"]):
            _STATE["skipped_cooldown"] += 1
            return {"status": "skipped", "reason": "cooldown", "retry_after_sec": round(_CONFIG["min_interval_sec"] - elapsed, 1)}

    snap = snapshot if snapshot is not None else build_perception_snapshot()
    thermal_ok, thermal_reason = check_thermal_guard(snap)
    if not thermal_ok and not force:
        with _COG_LOCK:
            _STATE["skipped_thermal"] += 1
        return {"status": "skipped", "reason": f"thermal_guard:{thermal_reason}"}

    fp = compute_snapshot_fingerprint(snap)
    with _COG_LOCK:
        if not force and fp == _STATE["last_fingerprint"]:
            _STATE["skipped_unchanged"] += 1
            return {"status": "skipped", "reason": "unchanged_state", "fingerprint": fp}

    recent = list_proposals(limit=8)
    prompt = _build_reflection_prompt(snap, recent)
    model_used = str(_CONFIG["model"])
    try:
        from backend.core.wake_word_listener import _get_active_voice_model
        active_m = _get_active_voice_model()
        if active_m:
            model_used = active_m
    except Exception:
        pass
    try:
        if llm_fn is not None:
            raw_reply = llm_fn(prompt)
            model_used = "injected_llm"
        else:
            raw_reply, model_used = _default_llm_reflect(prompt, model_used)
    except Exception as exc:
        return {"status": "error", "reason": f"llm_error:{exc}"}

    verdict = parse_reflection_json(raw_reply)
    decision = verdict["decision"]
    confidence = verdict["confidence"]
    if decision != "NO_ACTION" and confidence < float(_CONFIG["min_confidence"]):
        verdict["reason"] = f"confidence_{confidence:.2f}<min_{_CONFIG['min_confidence']:.2f} ({verdict['reason']})"
        decision = "NO_ACTION"
        verdict["decision"] = "NO_ACTION"

    reflection_id = f"ref_{int(now * 1000)}_{os.getpid() % 1000}"
    proposal_id = ""
    now_iso = _utc_iso()

    with _get_conn() as conn:
        conn.execute(
            """
            INSERT INTO cognitive_reflections
            (reflection_id, created_at, fingerprint, decision, action_kind, title, message, reason, confidence, payload_json, snapshot_json, model_used)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reflection_id,
                now_iso,
                fp,
                decision,
                verdict["action_kind"],
                verdict["title"],
                verdict["message"],
                verdict["reason"],
                confidence,
                json.dumps(verdict["payload"], ensure_ascii=False),
                json.dumps(snap, ensure_ascii=False),
                model_used,
            ),
        )

        if decision == "PROPOSE_VIA_HUD" and verdict["message"]:
            proposal_id = f"prop_{int(now * 1000)}_{len(recent) % 100}"
            title = verdict["title"] or "Proactive Suggestion"
            conn.execute(
                """
                INSERT INTO cognitive_proposals
                (proposal_id, created_at, updated_at, status, action_kind, title, message, reason, confidence, payload_json)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    now_iso,
                    now_iso,
                    verdict["action_kind"],
                    title,
                    verdict["message"],
                    verdict["reason"],
                    confidence,
                    json.dumps(verdict["payload"], ensure_ascii=False),
                ),
            )
            if emit_hud_alert:
                try:
                    from backend.api.mobile_router import enqueue_mobile_event, should_escalate_to_call
                    raw_urgency = str(verdict.get("urgency") or "normal").strip().lower()
                    # Treat critically low battery off AC as critical even if LLM didn't tag it
                    bat_pct = snap.get("battery_pct")
                    if (
                        raw_urgency not in ("high", "critical")
                        and bat_pct is not None
                        and not snap.get("battery_ac", True)
                        and float(bat_pct) <= 15.0
                    ):
                        raw_urgency = "critical"
                    ring, _reason = should_escalate_to_call(urgency=raw_urgency)
                    enqueue_mobile_event(
                        kind="call" if ring else "message",
                        title=title,
                        body=verdict["message"],
                        priority="high" if ring else "normal",
                    )
                except Exception:
                    pass
        conn.commit()

    silent_action_result: Optional[Dict[str, Any]] = None
    if decision == "PREPARE_SILENTLY" and verdict.get("action_kind") in ("memory_note", "sim_lab_prep"):
        silent_action_result = _execute_silent_action(verdict)

    with _COG_LOCK:
        _STATE["last_fingerprint"] = fp
        _STATE["last_reflect_epoch"] = now
        _STATE["last_trigger_reason"] = trigger_reason
        _STATE["total_reflections"] += 1

    try:
        from backend.core.habit_miner import record_strategy_outcome
        record_strategy_outcome(
            domain="cognitive_reflection",
            task_summary=verdict.get("title") or trigger_reason,
            strategy=f"{decision}:{verdict.get('action_kind')}",
            outcome="completed" if decision != "NO_ACTION" else "silent",
            lesson=verdict.get("reason", ""),
        )
    except Exception:
        pass

    if proposal_id and emit_hud_alert:
        try:
            from backend.core.task_daemon import _emit_proactive_alert
            _emit_proactive_alert(
                alert_key=f"cognitive_{proposal_id}",
                raw_message=f"{verdict['title'] or 'Suggestion'}: {verdict['message']}",
                category="cognitive_proposal",
                urgency="normal",
                cooldown_sec=60.0,
            )
        except Exception:
            pass

    return {
        "status": "completed",
        "reflection_id": reflection_id,
        "proposal_id": proposal_id or None,
        "fingerprint": fp,
        "trigger_reason": trigger_reason,
        "decision": decision,
        "action_kind": verdict["action_kind"],
        "title": verdict["title"],
        "message": verdict["message"],
        "reason": verdict["reason"],
        "confidence": confidence,
        "silent_action": silent_action_result,
        "model_used": model_used,
    }


def start_cognitive_event_watcher(poll_sec: float = 5.0) -> None:
    """
    Lightweight event-driven watcher (zero LLM cost unless state transitions!).
    Wakes reflect_once() ONLY on:
      - meaningful foreground window/app switch (after settling), or
      - user idle >= idle_trigger_sec (default 60s).
    Always respects thermal guard and cooldown inside reflect_once().
    """
    global _EVENT_WATCHER_STARTED
    with _COG_LOCK:
        if _EVENT_WATCHER_STARTED:
            return
        _EVENT_WATCHER_STARTED = True
        _STATE["event_watcher_active"] = True
        _EVENT_WATCHER_STOP.clear()

    def _watch() -> None:
        last_window = ""
        idle_fired = False
        while not _EVENT_WATCHER_STOP.is_set():
            try:
                if _CONFIG.get("enabled", True):
                    # 1. Foreground window transition check (<0.1ms Win32 call)
                    cur_window = ""
                    try:
                        from backend.core.workstation_sensors import get_live_active_window
                        aw = get_live_active_window() or {}
                        cur_window = str(aw.get("title") or aw.get("process") or "")[:120]
                    except Exception:
                        pass
                    if cur_window and last_window and cur_window != last_window:
                        last_window = cur_window
                        reflect_once(trigger_reason="app_switch")
                    elif cur_window and not last_window:
                        last_window = cur_window

                    # 2. Idle consolidation check (>= idle_trigger_sec)
                    idle_sec = get_system_idle_seconds()
                    threshold = float(_CONFIG.get("idle_trigger_sec", 60.0))
                    if idle_sec >= threshold and not idle_fired:
                        idle_fired = True
                        reflect_once(trigger_reason=f"idle_{int(idle_sec)}s")
                    elif idle_sec < 10.0:
                        idle_fired = False
            except Exception:
                pass
            _EVENT_WATCHER_STOP.wait(max(2.0, float(poll_sec)))

    t = threading.Thread(target=_watch, daemon=True, name="CognitiveEventWatcher")
    t.start()

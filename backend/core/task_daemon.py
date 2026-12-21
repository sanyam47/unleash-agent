"""
Task Daemon - Phase 7: Autonomous Long-Running Background Execution Engine.

Implements unbounded, persistent background workers with live telemetry:
1. Asynchronous Daemon Task Spawning: Tasks execute in decoupled background threads.
2. Non-Blocking Concurrency: Conversational chat & voice remain 100% active while tasks run.
3. Telemetry & Live Heartbeat: Tracks progress (0-100%), current step descriptions, and logs.
4. Lifecycle Controls: Pause, resume, cancel, and query status.
5. Context Auto-Injection: Injects <active_daemon_tasks> telemetry into Unleash's system prompt.
"""

import os
import time
import json
import sqlite3
import datetime
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional, Callable

TASKS_DIR = Path(__file__).resolve().parent.parent / "data" / "tasks"
TASKS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = TASKS_DIR / "unleash_daemon_tasks.db"

_ACTIVE_THREADS: Dict[str, threading.Thread] = {}
_PAUSE_EVENTS: Dict[str, threading.Event] = {}
_CANCEL_FLAGS: Dict[str, bool] = {}
_LOCK = threading.RLock()


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


def init_daemon_db():
    with get_db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daemon_tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT,
                status TEXT NOT NULL,
                progress REAL DEFAULT 0.0,
                current_step TEXT DEFAULT '',
                logs TEXT DEFAULT '[]',
                result TEXT DEFAULT '{}',
                project_name TEXT DEFAULT 'default_project',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS async_resume_jobs (
                job_id TEXT PRIMARY KEY,
                project_name TEXT NOT NULL,
                job_type TEXT NOT NULL,
                command TEXT DEFAULT '',
                cwd TEXT DEFAULT '',
                resume_prompt TEXT DEFAULT '',
                model TEXT DEFAULT '',
                status TEXT NOT NULL,
                exit_code INTEGER,
                output_tail TEXT DEFAULT '',
                trigger_at REAL,
                resumed_reply TEXT DEFAULT '',
                resumed_status TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        for col_sql in (
            "ALTER TABLE async_resume_jobs ADD COLUMN resumed_reply TEXT DEFAULT ''",
            "ALTER TABLE async_resume_jobs ADD COLUMN resumed_status TEXT DEFAULT ''",
        ):
            try:
                conn.execute(col_sql)
            except Exception:
                pass
        conn.commit()


init_daemon_db()


def _update_task_row(task_id: str, **kwargs):
    with _LOCK:
        now = datetime.datetime.utcnow().isoformat()
        kwargs["updated_at"] = now
        set_clauses = [f"{k} = ?" for k in kwargs.keys()]
        values = list(kwargs.values()) + [task_id]
        with get_db_connection() as conn:
            conn.execute(f"UPDATE daemon_tasks SET {', '.join(set_clauses)} WHERE task_id = ?", values)
            conn.commit()


def get_task_status(task_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves full telemetry for a specific daemon task."""
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM daemon_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["logs"] = json.loads(d["logs"])
        except Exception:
            d["logs"] = []
        try:
            d["result"] = json.loads(d["result"])
        except Exception:
            d["result"] = {}
        return d


def list_active_tasks() -> List[Dict[str, Any]]:
    """Lists all daemon tasks currently in queued, running, or paused status."""
    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM daemon_tasks
            WHERE status IN ('queued', 'running', 'paused')
            ORDER BY created_at DESC
        """).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try: d["logs"] = json.loads(d["logs"])
            except Exception: d["logs"] = []
            result.append(d)
        return result


def list_all_tasks(limit: int = 25) -> List[Dict[str, Any]]:
    """Lists recent daemon tasks across all statuses."""
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM daemon_tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try: d["logs"] = json.loads(d["logs"])
            except Exception: d["logs"] = []
            result.append(d)
        return result


def _daemon_worker_loop(task_id: str, steps: List[str], project_name: str):
    """Core asynchronous worker loop executing task stages."""
    _update_task_row(task_id, status="running", progress=5.0, current_step="Initializing background task environment...")

    pause_evt = _PAUSE_EVENTS[task_id]
    total_steps = len(steps)
    logs = [f"[{datetime.datetime.utcnow().strftime('%H:%M:%S')}] Task spawned."]

    try:
        for idx, step_desc in enumerate(steps):
            # Check for cancellation
            if _CANCEL_FLAGS.get(task_id, False):
                logs.append(f"[{datetime.datetime.utcnow().strftime('%H:%M:%S')}] Task cancelled by user.")
                _update_task_row(task_id, status="cancelled", logs=json.dumps(logs), current_step="Cancelled by user.")
                return

            # Check for pause
            pause_evt.wait()

            # Execute step stage
            pct = round(10.0 + ((idx + 1) / total_steps) * 85.0, 1)
            logs.append(f"[{datetime.datetime.utcnow().strftime('%H:%M:%S')}] Step {idx+1}/{total_steps}: {step_desc}")
            _update_task_row(task_id, progress=pct, current_step=step_desc, logs=json.dumps(logs))

            # Simulate step work with cooperative sleep (checking cancel flag)
            for _ in range(3):
                if _CANCEL_FLAGS.get(task_id, False):
                    break
                pause_evt.wait()
                time.sleep(0.3)

        if not _CANCEL_FLAGS.get(task_id, False):
            now = datetime.datetime.utcnow().isoformat()
            logs.append(f"[{datetime.datetime.utcnow().strftime('%H:%M:%S')}] All {total_steps} stages completed successfully.")
            final_res = {
                "summary": f"Completed all {total_steps} stages successfully.",
                "stages_executed": steps,
                "completed_at": now
            }
            _update_task_row(
                task_id,
                status="completed",
                progress=100.0,
                current_step="Task Complete",
                logs=json.dumps(logs),
                result=json.dumps(final_res),
                completed_at=now
            )

            # Optional: trigger desktop notification
            try:
                from backend.core.unleash_executive import send_desktop_notification
                task_data = get_task_status(task_id)
                t_title = task_data.get("title", "Background Task") if task_data else "Background Task"
                send_desktop_notification("Unleash Background Worker", f"'{t_title}' has completed successfully.")
            except Exception:
                pass

    except Exception as e:
        logs.append(f"[{datetime.datetime.utcnow().strftime('%H:%M:%S')}] Error: {str(e)}")
        _update_task_row(task_id, status="failed", current_step=f"Failed: {str(e)}", logs=json.dumps(logs))
    finally:
        with _LOCK:
            _ACTIVE_THREADS.pop(task_id, None)
            _PAUSE_EVENTS.pop(task_id, None)
            _CANCEL_FLAGS.pop(task_id, None)


def spawn_daemon_task(title: str, description: str = "", steps: Optional[List[str]] = None, project_name: str = "default_project", simulate: bool = False) -> Dict[str, Any]:
    """
    Spawns an asynchronous background worker task and returns immediately.
    """
    task_id = f"daemon_{int(time.time())}_{os.urandom(3).hex()}"
    clean_title = str(title or "Unnamed Background Task").strip()
    clean_desc = str(description or clean_title).strip()

    if not steps or len(steps) == 0:
        steps = [
            f"Analyzing parameters for '{clean_title}'",
            "Synthesizing background execution plan",
            "Gathering contextual resources and dependencies",
            "Executing autonomous task directives",
            "Verifying deliverables and recording memory artifacts"
        ]

    now = datetime.datetime.utcnow().isoformat()
    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO daemon_tasks (task_id, title, description, status, progress, current_step, logs, project_name, created_at, updated_at)
            VALUES (?, ?, ?, 'queued', 0.0, 'Queued in background daemon pool', '[]', ?, ?, ?)
        """, (task_id, clean_title, clean_desc, project_name, now, now))
        conn.commit()

    # Setup thread controls
    pause_evt = threading.Event()
    pause_evt.set()  # Unpaused initially

    if simulate:
        with _LOCK:
            _PAUSE_EVENTS[task_id] = pause_evt
            _CANCEL_FLAGS[task_id] = False
            t = threading.Thread(target=_daemon_worker_loop, args=(task_id, steps, project_name), daemon=True)
            _ACTIVE_THREADS[task_id] = t
            t.start()
    else:
        _update_task_row(task_id, status="running", current_step="Executing agentic workflow")

    return {
        "status": "success",
        "task_id": task_id,
        "title": clean_title,
        "progress": 0.0,
        "state": "running",
        "message": f"Autonomous daemon task '{clean_title}' has been spawned in the background."
    }


def pause_task(task_id: str) -> Dict[str, Any]:
    """Pauses an ongoing daemon task."""
    with _LOCK:
        if task_id in _PAUSE_EVENTS:
            _PAUSE_EVENTS[task_id].clear()
            _update_task_row(task_id, status="paused", current_step="Paused by user.")
            return {"status": "success", "task_id": task_id, "state": "paused"}
        else:
            return {"status": "error", "error": f"Task '{task_id}' is not currently running or active."}


def resume_task(task_id: str) -> Dict[str, Any]:
    """Resumes a paused daemon task."""
    with _LOCK:
        if task_id in _PAUSE_EVENTS:
            _PAUSE_EVENTS[task_id].set()
            _update_task_row(task_id, status="running")
            return {"status": "success", "task_id": task_id, "state": "running"}
        else:
            return {"status": "error", "error": f"Task '{task_id}' is not paused or active."}


def cancel_task(task_id: str) -> Dict[str, Any]:
    """Cancels an active daemon task."""
    with _LOCK:
        if task_id in _CANCEL_FLAGS:
            _CANCEL_FLAGS[task_id] = True
            if task_id in _PAUSE_EVENTS:
                _PAUSE_EVENTS[task_id].set()  # Unblock if paused so thread can exit
            _update_task_row(task_id, status="cancelled", current_step="Cancelled by user.")
            return {"status": "success", "task_id": task_id, "state": "cancelled"}
        else:
            _update_task_row(task_id, status="cancelled", current_step="Marked cancelled.")
            return {"status": "success", "task_id": task_id, "state": "cancelled"}


def get_daemon_context_injection() -> str:
    """
    Sub-millisecond query to construct the <active_daemon_tasks> block for system prompt injection.
    Allows Unleash to speak about background tasks in real time without being asked.
    """
    actives = list_active_tasks()
    if not actives:
        return ""

    lines = ["<active_daemon_tasks>"]
    lines.append("# Currently Running Background Daemon Tasks:")
    for t in actives[:3]:
        lines.append(f"- Task #{t['task_id']}: \"{t['title']}\" | Status: {t['status'].upper()} | Progress: {t['progress']}% | Current Stage: {t['current_step']}")
    lines.append("Note: These tasks are progressing independently in the background. You can report on them or continue normal conversations concurrently without interrupting them.")
    lines.append("</active_daemon_tasks>")
    return "\n".join(lines)


# ============================================================================
# PROACTIVE AUTONOMIC WATCHDOG DAEMON (Never Sleeps, Observes & Speaks)
# ============================================================================
_LAST_PROACTIVE_ALERTS: Dict[str, float] = {}
_LAST_PROACTIVE_ALERT: Optional[Dict[str, Any]] = None
_PROACTIVE_ALERTS_LOG: List[Dict[str, Any]] = []
_ALERTED_TASK_COMPLETIONS: set = set()
_WATCHDOG_STARTED = False
_WATCHDOG_LOCK = threading.RLock()
_WATCHDOG_CONFIG = {
    "enabled": True,
    "interval_sec": 120,
    "ram_threshold_pct": 90,
    "gpu_temp_threshold_c": 82,
    "battery_threshold_pct": 15,
    "voice_alerts": True
}


def get_operator_salutation() -> str:
    """Dynamically resolves user's addressing preference ('Sir', 'Boss', 'Commander', etc.) from persona/voice config."""
    try:
        from backend.core.voice_pilot import load_voice_config
        cfg = load_voice_config()
        if cfg.get("user_addressing") and cfg["user_addressing"].strip():
            return cfg["user_addressing"].strip()
    except Exception:
        pass

    # Check baked personas directory
    try:
        personas_dir = Path("backend/data/personas")
        if personas_dir.exists():
            for p_dir in personas_dir.iterdir():
                if p_dir.is_dir():
                    cfg_file = p_dir / "persona_config.json"
                    if cfg_file.exists():
                        data = json.loads(cfg_file.read_text(encoding="utf-8"))
                        if data.get("user_addressing") and data["user_addressing"].strip():
                            return data["user_addressing"].strip()
    except Exception:
        pass

    return ""


def format_polite_alert(context_message: str, urgency: str = "normal") -> str:
    """
    Wraps workstation advisories cleanly, adapting dynamically to the user's configured
    salutation only if explicitly set in voice/persona config.
    """
    salutation = get_operator_salutation()
    if salutation:
        if urgency == "critical":
            prefix = f"Excuse me, {salutation}, sorry to interrupt — "
        else:
            prefix = f"Pardon the interruption, {salutation}. "
    else:
        prefix = "Attention: " if urgency == "critical" else "Update: "
    return f"{prefix}{context_message}"


def get_proactive_alerts(limit: int = 10) -> List[Dict[str, Any]]:
    """Returns recent proactive alerts generated by the watchdog."""
    with _WATCHDOG_LOCK:
        return list(reversed(_PROACTIVE_ALERTS_LOG[-limit:]))


def get_latest_proactive_alert(max_age_sec: float = 90.0) -> Optional[Dict[str, Any]]:
    """
    Returns the most recent proactive alert if emitted within max_age_sec.
    Enables zero-amnesia conversational continuity when the user responds to an alert.
    """
    global _LAST_PROACTIVE_ALERT
    with _WATCHDOG_LOCK:
        if not _LAST_PROACTIVE_ALERT:
            return None
        age = time.time() - _LAST_PROACTIVE_ALERT.get("epoch", 0.0)
        if age <= max_age_sec:
            record = _LAST_PROACTIVE_ALERT.copy()
            record["age_seconds"] = round(age, 1)
            return record
    return None


def get_watchdog_status() -> Dict[str, Any]:
    """Returns real-time status of the proactive watchdog daemon, thresholds, and recent alerts."""
    from backend.core.workstation_sensors import get_full_workstation_telemetry
    with _WATCHDOG_LOCK:
        return {
            "status": "success",
            "active": _WATCHDOG_STARTED,
            "config": _WATCHDOG_CONFIG.copy(),
            "operator_salutation": get_operator_salutation(),
            "alert_count": len(_PROACTIVE_ALERTS_LOG),
            "recent_alerts": list(reversed(_PROACTIVE_ALERTS_LOG[-5:])),
            "telemetry_sample": get_full_workstation_telemetry()
        }


def configure_watchdog(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Updates watchdog thresholds, intervals, or voice alert settings."""
    with _WATCHDOG_LOCK:
        _WATCHDOG_CONFIG.update(updates)
        return {"status": "success", "config": _WATCHDOG_CONFIG.copy()}


def _emit_proactive_alert(
    alert_key: str,
    raw_message: str,
    category: str = "advisory",
    urgency: str = "normal",
    cooldown_sec: float = 300.0,
    speak: bool = True
):
    """Speaks aloud politely and logs an autonomous alert if cooldown has elapsed."""
    if not _WATCHDOG_CONFIG.get("enabled", True):
        return

    now = time.time()
    last_time = _LAST_PROACTIVE_ALERTS.get(alert_key, 0.0)
    if now - last_time < cooldown_sec:
        return  # Cooldown active to prevent nagging

    _LAST_PROACTIVE_ALERTS[alert_key] = now
    polite_text = format_polite_alert(raw_message, urgency=urgency)

    alert_record = {
        "id": f"alert_{int(now*1000)}",
        "category": category,
        "urgency": urgency,
        "message": polite_text,
        "raw_message": raw_message,
        "timestamp": datetime.datetime.utcnow().isoformat(),
        "epoch": now
    }
    global _LAST_PROACTIVE_ALERT
    with _WATCHDOG_LOCK:
        _LAST_PROACTIVE_ALERT = alert_record
        _PROACTIVE_ALERTS_LOG.append(alert_record)
        if len(_PROACTIVE_ALERTS_LOG) > 50:
            _PROACTIVE_ALERTS_LOG.pop(0)

    print(f"[Proactive Watchdog Advisory]: {polite_text}")

    silence_side_effects = (os.environ.get("UNLEASH_DISABLE_ALERT_SIDE_EFFECTS") == "1")

    # 1. Deliver native Windows desktop notification asynchronously
    if not silence_side_effects:
        try:
            from backend.core.unleash_executive import send_desktop_notification
            threading.Thread(target=send_desktop_notification, args=("Unleash Executive Watchdog", polite_text), daemon=True).start()
        except Exception:
            pass

    # 2. Speak aloud politely via voice pilot if enabled (suppress normal alerts during Brainstorm / Deep Focus)
    in_deep_focus = False
    try:
        from backend.core.habit_miner import is_user_in_deep_focus
        in_deep_focus = bool(is_user_in_deep_focus().get("in_deep_focus"))
    except Exception:
        try:
            from backend.core.wake_word_listener import _BRAINSTORM_ACTIVE
            in_deep_focus = bool(_BRAINSTORM_ACTIVE)
        except Exception:
            pass
    suppress_tts = (urgency != "critical" and in_deep_focus)
    if in_deep_focus and urgency != "critical":
        alert_record["held_during_focus"] = True
    if speak and not suppress_tts and not silence_side_effects and _WATCHDOG_CONFIG.get("voice_alerts", True):
        try:
            from backend.core.voice_pilot import get_voice_config, speak_aloud
            v_cfg = get_voice_config()
            if v_cfg.get("auto_speak_replies", True):
                threading.Thread(target=speak_aloud, args=(polite_text,), daemon=True).start()
        except Exception as e:
            print(f"[Watchdog Voice Exception]: {e}")


_WATCHDOG_TICK_COUNT = 0

def proactive_watchdog_tick() -> Dict[str, Any]:
    """
    Single tick of the proactive system observer:
    Inspects hardware sensors, battery state, thermal registers, background tasks,
    procedural habits, and periodic memory sleep-cycle consolidation.
    """
    global _WATCHDOG_TICK_COUNT
    _WATCHDOG_TICK_COUNT += 1
    triggered_alerts = []
    try:
        from backend.core.workstation_sensors import get_full_workstation_telemetry
        telemetry = get_full_workstation_telemetry(skip_idle_gpu_poll=True)

        ram_cfg_pct = _WATCHDOG_CONFIG.get("ram_threshold_pct", 90)
        gpu_cfg_temp = _WATCHDOG_CONFIG.get("gpu_temp_threshold_c", 82)
        bat_cfg_pct = _WATCHDOG_CONFIG.get("battery_threshold_pct", 15)

        # 1. GPU Thermal Anomaly Watch (> 82°C)
        gpu = telemetry.get("gpu") or {}
        temp = gpu.get("temperature_c")
        if isinstance(temp, (int, float)) and temp >= gpu_cfg_temp:
            gpu_name = gpu.get("name", "GPU")
            raw_msg = f"{gpu_name} thermals have reached {int(temp)}°C under sustained compute. Throttling is imminent."
            _emit_proactive_alert(
                "gpu_thermal_high",
                raw_msg,
                category="thermal_warning",
                urgency="critical",
                cooldown_sec=300.0
            )
            triggered_alerts.append({"type": "gpu_thermal", "temp": temp})

        # 2. Battery Depletion Watch (< 15% on battery)
        bat = telemetry.get("battery") or {}
        level = bat.get("percent")
        is_ac = bat.get("ac", True)
        if not is_ac and isinstance(level, (int, float)) and level <= bat_cfg_pct:
            raw_msg = f"Workstation battery has dropped to {int(level)}%. I recommend connecting to AC power."
            _emit_proactive_alert(
                "battery_critical",
                raw_msg,
                category="battery_warning",
                urgency="critical",
                cooldown_sec=420.0
            )
            triggered_alerts.append({"type": "battery_critical", "level": level})

        # 3. High RAM Saturation Watch (> 90%)
        ram = telemetry.get("ram") or {}
        ram_used_pct = ram.get("used_percent", 0)
        if ram_used_pct >= ram_cfg_pct:
            top_procs = telemetry.get("top_processes", [])
            top_desc = f", with {top_procs[0]['name']} utilizing {int(top_procs[0]['memory_mb'])} MB" if top_procs else ""
            raw_msg = f"System RAM utilization has reached {int(ram_used_pct)}%{top_desc}. You may wish to inspect background processes."
            _emit_proactive_alert(
                "ram_saturation",
                raw_msg,
                category="memory_warning",
                urgency="normal",
                cooldown_sec=420.0
            )
            triggered_alerts.append({"type": "ram_saturation", "used_percent": ram_used_pct})

        # 4. Background Task Completions (Only tasks completing in the active session)
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT task_id, title, status FROM daemon_tasks WHERE status = 'completed' ORDER BY updated_at DESC LIMIT 5")
            rows = cursor.fetchall()
            for r in rows:
                t_id = r["task_id"]
                t_title = r["title"]
                if t_id not in _ALERTED_TASK_COMPLETIONS:
                    _ALERTED_TASK_COMPLETIONS.add(t_id)
                    raw_msg = f"The background execution for '{t_title}' has completed successfully."
                    _emit_proactive_alert(
                        f"task_done_{t_id}",
                        raw_msg,
                        category="task_completed",
                        urgency="normal",
                        cooldown_sec=10.0
                    )
                    triggered_alerts.append({"type": "task_completed", "task_id": t_id, "title": t_title})

        # 4b. LLM-Scheduled Persistent Reminders (Zero Hardcoding, Survives Restarts)
        try:
            from backend.core.memory_pilot import get_due_reminders, mark_reminder_fired
            due_reminders = get_due_reminders()
            if due_reminders:
                is_brainstorming = False
                try:
                    from backend.core.wake_word_listener import _BRAINSTORM_ACTIVE
                    is_brainstorming = bool(_BRAINSTORM_ACTIVE)
                except Exception:
                    pass
                for rem in due_reminders:
                    reason = (rem.get("trigger_reason") or "").strip()
                    evt_str = f" (event time: {rem['event_at']})" if rem.get("event_at") else ""
                    reason_str = f" — {reason}" if reason else ""
                    raw_msg = f"Reminder for '{rem['title']}'{evt_str}{reason_str}."
                    _emit_proactive_alert(
                        f"reminder_{rem['id']}_{rem['trigger_at']}",
                        raw_msg,
                        category="scheduled_reminder",
                        urgency="critical" if int(rem.get("importance") or 5) >= 8 else "normal",
                        cooldown_sec=30.0,
                        speak=not is_brainstorming,
                    )
                    mark_reminder_fired(rem["id"], rem["trigger_at"])
                    triggered_alerts.append({"type": "scheduled_reminder", "reminder_id": rem["id"], "title": rem["title"]})
        except Exception:
            pass

        # 5. Autonomous Procedural Habit Mining (Non-blocking async)
        try:
            from backend.core.habit_miner import record_habit_observation
            threading.Thread(target=record_habit_observation, daemon=True).start()
        except Exception:
            pass

        # 5b. Long-Horizon Goal & Cross-Domain Companion Stitching (respects feedback weights & focus)
        try:
            from backend.core.memory_pilot import stitch_cross_domain_goal_signals, mark_goal_suggested
            goal_advs = stitch_cross_domain_goal_signals(cooldown_hours=6.0)
            if goal_advs:
                top_adv = goal_advs[0]
                _emit_proactive_alert(
                    f"goal_adv_{top_adv['goal_id']}",
                    top_adv["message"],
                    category="goal_advisory",
                    urgency="normal",
                    cooldown_sec=3600.0,
                )
                mark_goal_suggested(top_adv["goal_id"])
                triggered_alerts.append({"type": "goal_advisory", "goal_id": top_adv["goal_id"], "title": top_adv["title"]})
        except Exception:
            pass

        # 6. Periodic Cognitive Memory Sleep-Cycle Consolidation (every ~10 ticks / ~20 mins)
        if _WATCHDOG_TICK_COUNT % 10 == 0:
            try:
                from backend.core.memory_pilot import run_sleep_cycle_consolidation
                threading.Thread(target=run_sleep_cycle_consolidation, daemon=True, name="MemorySleepConsolidation").start()
            except Exception:
                pass

        # 7. Non-Hardcoded Event/Idle-Triggered Cognitive Reflection (thermal & cooldown gated)
        try:
            from backend.core.cognitive_loop import reflect_once
            threading.Thread(target=reflect_once, daemon=True, name="CognitiveReflectionTick").start()
        except Exception:
            pass

    except Exception as e:
        print(f"[Watchdog Tick Exception]: {e}")

    return {
        "status": "success",
        "timestamp": time.time(),
        "triggered_count": len(triggered_alerts),
        "triggered_alerts": triggered_alerts
    }


_ASYNC_JOB_THREADS: Dict[str, threading.Thread] = {}


def cleanup_orphaned_tasks_on_boot() -> Dict[str, int]:
    """Marks any daemon_tasks or async_resume_jobs left in running/waiting state from a dead process as 'interrupted'."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cleaned_daemon = 0
    cleaned_async = 0
    try:
        with _LOCK:
            with get_db_connection() as conn:
                rows = conn.execute(
                    "SELECT task_id FROM daemon_tasks WHERE status IN ('running', 'queued')"
                ).fetchall()
                stale_ids = [
                    r["task_id"] for r in rows
                    if not (_ACTIVE_THREADS.get(r["task_id"]) and _ACTIVE_THREADS[r["task_id"]].is_alive())
                ]
                for tid in stale_ids:
                    conn.execute(
                        "UPDATE daemon_tasks SET status = 'interrupted', current_step = 'Interrupted by server restart', updated_at = ? WHERE task_id = ?",
                        (now, tid),
                    )
                    cleaned_daemon += 1

                a_rows = conn.execute(
                    "SELECT job_id FROM async_resume_jobs WHERE status IN ('running', 'waiting_timer', 'queued')"
                ).fetchall()
                stale_jobs = [
                    r["job_id"] for r in a_rows
                    if not (_ASYNC_JOB_THREADS.get(r["job_id"]) and _ASYNC_JOB_THREADS[r["job_id"]].is_alive())
                ]
                for jid in stale_jobs:
                    conn.execute(
                        "UPDATE async_resume_jobs SET status = 'interrupted', output_tail = COALESCE(output_tail, '') || '\n[Interrupted by server restart]', updated_at = ? WHERE job_id = ?",
                        (now, jid),
                    )
                    cleaned_async += 1
                conn.commit()
    except Exception as e:
        print(f"[Task Daemon Boot Cleanup Warning]: {e}")
    return {"interrupted_daemon_tasks": cleaned_daemon, "interrupted_async_jobs": cleaned_async}


def _seed_completed_tasks_on_startup():
    """Populates _ALERTED_TASK_COMPLETIONS with past completed tasks so old runs never trigger false alarms on restart."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT task_id FROM daemon_tasks WHERE status = 'completed'")
            for r in cursor.fetchall():
                _ALERTED_TASK_COMPLETIONS.add(r["task_id"])
    except Exception:
        pass


# Clean orphaned jobs & seed past completed tasks on module import so startup is always clean
cleanup_orphaned_tasks_on_boot()
_seed_completed_tasks_on_startup()


def _trigger_async_checkpoint_resume(job_id: str, project_name: str, summary_obs: str) -> None:
    """Resumes a parked ReAct checkpoint cleanly via AgentExecutionController when an async job completes."""
    try:
        from backend.core.execution_controller import AgentExecutionController
        chk = AgentExecutionController.get_checkpoint(project_name)
        if not chk or not chk.get("model"):
            return
        msgs = list(chk.get("messages") or [])
        msgs.append({"role": "user", "content": f"Observation: [ASYNC WAKEUP job={job_id}]\n{summary_obs}"})
        chk["messages"] = msgs

        from backend.core.agent_engine import run_agentic_react_loop
        res = run_agentic_react_loop(
            model=chk["model"],
            user_prompt=chk.get("user_prompt", ""),
            project_name=project_name,
            context_window=int(chk.get("context_window") or 8192),
            temperature=float(chk.get("temperature") or 0.35),
            resume_checkpoint=chk,
            token_saver=bool(chk.get("token_saver", False)),
        )
        full_reply = str(res.get("reply") or "").strip()
        res_status = str(res.get("status") or "completed").strip()
        try:
            done_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE async_resume_jobs SET resumed_reply = ?, resumed_status = ?, updated_at = ? WHERE job_id = ?",
                    (full_reply, res_status, done_iso, job_id),
                )
                conn.commit()
        except Exception:
            pass
        reply = full_reply[:300]
        _emit_proactive_alert(
            f"async_resume_{job_id}",
            f"Async job {job_id} completed and agent resumed: {reply}",
            category="task_completed",
            urgency="normal",
            cooldown_sec=5.0,
            speak=False,
        )
    except Exception as e:
        print(f"[Async Resume Error ({job_id})]: {e}")
        try:
            err_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE async_resume_jobs SET resumed_reply = ?, resumed_status = ?, updated_at = ? WHERE job_id = ?",
                    (f"Async resume failed: {e}", "failed", err_iso, job_id),
                )
                conn.commit()
        except Exception:
            pass


def schedule_resume_job(
    project_name: str,
    delay_seconds: float,
    resume_prompt: str,
    model: str = "",
    auto_resume: bool = True,
) -> Dict[str, Any]:
    """Schedules a non-blocking timer persisted in SQLite that wakes up / resumes the agent checkpoint."""
    safe_delay = max(0.05, min(float(delay_seconds or 10.0), 3600.0))
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_dt.isoformat()
    job_id = f"timer_{int(time.time() * 1000)}_{threading.get_ident() % 10000}"
    trigger_at = time.time() + safe_delay

    with _LOCK:
        with get_db_connection() as conn:
            conn.execute(
                """INSERT INTO async_resume_jobs
                (job_id, project_name, job_type, command, cwd, resume_prompt, model, status, output_tail, trigger_at, created_at, updated_at)
                VALUES (?, ?, 'timer', '', '', ?, ?, 'waiting_timer', ?, ?, ?, ?)""",
                (job_id, project_name, resume_prompt, model, f"Scheduled wakeup in {safe_delay:.1f}s", trigger_at, now_iso, now_iso),
            )
            conn.commit()

    def _timer_worker():
        try:
            time.sleep(safe_delay)
            done_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with get_db_connection() as conn:
                row = conn.execute("SELECT status FROM async_resume_jobs WHERE job_id = ?", (job_id,)).fetchone()
                if not row or row["status"] in ("cancelled", "interrupted"):
                    return
                conn.execute(
                    "UPDATE async_resume_jobs SET status = 'completed', exit_code = 0, output_tail = ?, updated_at = ? WHERE job_id = ?",
                    (f"Timer fired after {safe_delay:.1f}s: {resume_prompt}", done_iso, job_id),
                )
                conn.commit()
            if auto_resume:
                _trigger_async_checkpoint_resume(job_id, project_name, f"Scheduled timer ({safe_delay:.1f}s) elapsed. Instruction: {resume_prompt}")
        finally:
            _ASYNC_JOB_THREADS.pop(job_id, None)

    t = threading.Thread(target=_timer_worker, daemon=True, name=f"AsyncTimer-{job_id}")
    _ASYNC_JOB_THREADS[job_id] = t
    t.start()
    return {"status": "waiting_timer", "job_id": job_id, "delay_seconds": safe_delay, "resume_prompt": resume_prompt}


def run_background_command_job(
    command: str,
    cwd: str,
    project_name: str,
    model: str = "",
    auto_resume: bool = True,
) -> Dict[str, Any]:
    """Starts a shell command asynchronously, persists telemetry in SQLite, and optionally resumes agent checkpoint."""
    import subprocess
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    job_id = f"cmd_{int(time.time() * 1000)}_{threading.get_ident() % 10000}"

    with _LOCK:
        with get_db_connection() as conn:
            conn.execute(
                """INSERT INTO async_resume_jobs
                (job_id, project_name, job_type, command, cwd, resume_prompt, model, status, output_tail, trigger_at, created_at, updated_at)
                VALUES (?, ?, 'command', ?, ?, '', ?, 'running', 'Running in background...', NULL, ?, ?)""",
                (job_id, project_name, command, cwd, model, now_iso, now_iso),
            )
            conn.commit()

    def _cmd_worker():
        try:
            proc = subprocess.run(
                command,
                shell=True,
                cwd=cwd or None,
                capture_output=True,
                text=True,
                timeout=300,
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-2000:]
            status_val = "completed" if proc.returncode == 0 else "failed"
            done_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE async_resume_jobs SET status = ?, exit_code = ?, output_tail = ?, updated_at = ? WHERE job_id = ?",
                    (status_val, proc.returncode, combined, done_iso, job_id),
                )
                conn.commit()
            if auto_resume:
                _trigger_async_checkpoint_resume(
                    job_id,
                    project_name,
                    f"Background command `{command}` finished with exit_code={proc.returncode}.\nOutput tail:\n{combined[:1000]}",
                )
        except Exception as exc:
            err_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            with get_db_connection() as conn:
                conn.execute(
                    "UPDATE async_resume_jobs SET status = 'failed', exit_code = -1, output_tail = ?, updated_at = ? WHERE job_id = ?",
                    (str(exc), err_iso, job_id),
                )
                conn.commit()
        finally:
            _ASYNC_JOB_THREADS.pop(job_id, None)

    t = threading.Thread(target=_cmd_worker, daemon=True, name=f"AsyncCmd-{job_id}")
    _ASYNC_JOB_THREADS[job_id] = t
    t.start()
    return {"status": "running", "job_id": job_id, "command": command, "cwd": cwd}


def check_async_jobs(project_name: Optional[str] = None, job_id: Optional[str] = None) -> Dict[str, Any]:
    """Queries persistent async timers and background command jobs cleanly."""
    with get_db_connection() as conn:
        if job_id:
            row = conn.execute("SELECT * FROM async_resume_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return {"status": "success", "job": dict(row) if row else None}
        if project_name:
            rows = conn.execute(
                "SELECT * FROM async_resume_jobs WHERE project_name = ? ORDER BY created_at DESC LIMIT 15",
                (project_name,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM async_resume_jobs ORDER BY created_at DESC LIMIT 15"
            ).fetchall()
        return {"status": "success", "jobs": [dict(r) for r in rows]}


def start_proactive_watchdog_loop(interval_sec: int = 120):
    """Spawns the continuous background observer loop."""
    global _WATCHDOG_STARTED
    with _WATCHDOG_LOCK:
        if _WATCHDOG_STARTED:
            return
        _WATCHDOG_STARTED = True

    # Seed past completed tasks so startup is silent and dignified
    _seed_completed_tasks_on_startup()

    def _loop():
        # Delay first tick by 5s so app startup finishes smoothly
        time.sleep(5)
        while True:
            try:
                if _WATCHDOG_CONFIG.get("enabled", True):
                    proactive_watchdog_tick()
            except Exception as e:
                print(f"[Watchdog Loop Exception]: {e}")
            curr_interval = _WATCHDOG_CONFIG.get("interval_sec", interval_sec)
            time.sleep(max(5, curr_interval))

    t = threading.Thread(target=_loop, daemon=True, name="UnleashProactiveWatchdog")
    t.start()
    try:
        from backend.core.cognitive_loop import start_cognitive_event_watcher
        start_cognitive_event_watcher(poll_sec=5.0)
    except Exception as e:
        print(f"[Cognitive Watcher Startup Warning]: {e}")
    print(f"[Unleash Watchdog]: Autonomous observer loop active (interval={interval_sec}s).")

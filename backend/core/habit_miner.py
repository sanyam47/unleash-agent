"""
Procedural Habit Miner - Pillar 3: Autonomous User Behavior Graph

Silently and continuously observes user workstation habits without requiring manual entry:
1. Active App & Session Tracker: Periodically logs running creative/dev tools.
2. Temporal Pattern Extraction: Identifies peak productive hours (e.g. night coding).
3. Stack & Ecosystem Affinity: Measures reliance on Python, Docker, Node, Windows CLI.
4. Autonomous Habit Synthesis: Produces a high-signal behavioral persona memory for Unleash.
"""

import os
import re
import math
import time
import sqlite3
import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional

from backend.core.desktop_perception import get_interactive_session_processes

HABITS_DIR = Path("backend/data/habits")
HABITS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = HABITS_DIR / "unleash_habits.db"


def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_habit_db():
    conn = get_db()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                hour_of_day INTEGER NOT NULL,
                active_apps TEXT NOT NULL,
                dev_stack TEXT NOT NULL
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS habit_profiles (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                confidence REAL NOT NULL,
                last_updated TEXT NOT NULL
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS behavior_weights (
                topic_key TEXT PRIMARY KEY,
                display_topic TEXT NOT NULL,
                score REAL NOT NULL DEFAULT 1.0,
                positive_hits INTEGER NOT NULL DEFAULT 0,
                negative_hits INTEGER NOT NULL DEFAULT 0,
                last_feedback_at TEXT NOT NULL
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS strategy_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                domain TEXT NOT NULL,
                task_summary TEXT NOT NULL,
                strategy TEXT NOT NULL,
                outcome TEXT NOT NULL,
                lesson TEXT DEFAULT '',
                metadata_json TEXT DEFAULT '{}'
            );
        """)
        conn.commit()
    finally:
        conn.close()


# Initialize database schema
init_habit_db()


def record_habit_observation() -> Dict[str, Any]:
    """
    Called by the proactive watchdog daemon loop (every 60-120 seconds).
    Silently logs running applications and infers emergent user habits.
    """
    now = datetime.datetime.now()
    now_iso = now.isoformat()
    hour = now.hour

    apps = get_interactive_session_processes(top_n=8)
    app_names = [a["name"] for a in apps]
    
    dev_stack = []
    names_lower = [n.lower() for n in app_names]
    if any("antigravity" in n or "code" in n or "language_server" in n for n in names_lower):
        dev_stack.append("IDE / Antigravity")
    if any("docker" in n for n in names_lower):
        dev_stack.append("Docker")
    if any("python" in n for n in names_lower):
        dev_stack.append("Python")
    if any("chrome" in n or "msedge" in n for n in names_lower):
        dev_stack.append("Browser")
    if any("whatsapp" in n or "telegram" in n for n in names_lower):
        dev_stack.append("Messaging")

    apps_str = ", ".join(app_names)
    stack_str = ", ".join(dev_stack)

    with get_db() as conn:
        conn.execute("""
            INSERT INTO activity_log (timestamp, hour_of_day, active_apps, dev_stack)
            VALUES (?, ?, ?, ?)
        """, (now_iso, hour, apps_str, stack_str))
        conn.commit()

    # Re-synthesize high-level habits periodically
    return synthesize_user_habits()


def _decay_weight(ts_str: str, now_dt: datetime.datetime, half_life_days: float = 7.0) -> float:
    """Computes exponential recency weight in (0, 1] using half-life in days."""
    try:
        dt = datetime.datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        age_days = max(0.0, (now_dt - dt).total_seconds() / 86400.0)
        return math.exp(-age_days / max(0.5, float(half_life_days)))
    except Exception:
        return 0.5


def synthesize_user_habits(half_life_days: float = 7.0) -> Dict[str, Any]:
    """
    Mines activity logs with exponential recency decay so current routines adapt quickly
    while stale months-old habits naturally fade out.
    """
    now_dt = datetime.datetime.now()
    with get_db() as conn:
        total_rows = conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
        if total_rows < 1:
            return {"status": "insufficient_data", "summary": "Observing initial user activity patterns..."}

        recent_logs = conn.execute(
            "SELECT timestamp, hour_of_day, active_apps, dev_stack FROM activity_log ORDER BY id DESC LIMIT 300"
        ).fetchall()

    hour_weights: Dict[int, float] = {}
    app_freq: Dict[str, float] = {}
    stack_freq: Dict[str, float] = {}

    for r in recent_logs:
        w = _decay_weight(r["timestamp"], now_dt, half_life_days=half_life_days)
        hr = int(r["hour_of_day"])
        hour_weights[hr] = hour_weights.get(hr, 0.0) + w
        for a in (r["active_apps"] or "").split(", "):
            clean_a = a.strip()
            if clean_a:
                app_freq[clean_a] = app_freq.get(clean_a, 0.0) + w
        for s in (r["dev_stack"] or "").split(", "):
            clean_s = s.strip()
            if clean_s:
                stack_freq[clean_s] = stack_freq.get(clean_s, 0.0) + w

    sorted_hours = sorted(hour_weights.items(), key=lambda x: x[1], reverse=True)
    max_hw = sorted_hours[0][1] if sorted_hours else 0.0
    peak_hours = [h for h, hw in sorted_hours if hw >= max_hw * 0.15][:3]
    sorted_apps = sorted(app_freq.items(), key=lambda x: x[1], reverse=True)
    max_aw = sorted_apps[0][1] if sorted_apps else 0.0
    top_apps = [(a, w) for a, w in sorted_apps if w >= max_aw * 0.15][:5]
    sorted_stacks = sorted(stack_freq.items(), key=lambda x: x[1], reverse=True)
    max_sw = sorted_stacks[0][1] if sorted_stacks else 0.0
    top_stack = [(s, w) for s, w in sorted_stacks if w >= max_sw * 0.15][:4]

    night_weight = sum(w for h, w in hour_weights.items() if h >= 20 or h <= 4)
    day_weight = sum(w for h, w in hour_weights.items() if 5 <= h <= 19)
    work_time_desc = "Night developer" if night_weight > day_weight else "Daytime developer"
    fav_stack = [s[0] for s in top_stack if s[0]]
    fav_apps = [a[0] for a in top_apps if a[0]]

    summary_text = (
        f"Work schedule: {work_time_desc} (active around {', '.join(f'{h}:00' for h in peak_hours)}). "
        f"Primary tools: {', '.join(fav_apps[:3])}. "
        f"Ecosystem stack: {', '.join(fav_stack)}."
    )

    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO habit_profiles (key, value, confidence, last_updated)
            VALUES (?, ?, ?, ?)
        """, ("user_profile", summary_text, min(1.0, 0.4 + (total_rows * 0.02)), now_dt.isoformat()))
        conn.commit()

    return {
        "status": "active",
        "observations_count": total_rows,
        "peak_hours": peak_hours,
        "top_apps": fav_apps,
        "top_stack": fav_stack,
        "summary": summary_text,
    }


def _norm_topic_key(topic: str) -> str:
    return re.sub(r"\s+", "_", re.sub(r"[^\w\s]", "", (topic or "").lower())).strip("_")[:80]


def record_behavior_feedback(topic: str, delta: float, source: str = "implicit") -> Dict[str, Any]:
    """
    Reinforcement weight updater: positive delta boosts future affinity (acted on / liked),
    negative delta suppresses future interruptions/suggestions (dismissed / muted).
    Neutral baseline is 1.0, clamped to [0.05, 2.0].
    """
    clean_topic = str(topic or "").strip()
    t_key = _norm_topic_key(clean_topic)
    if not t_key:
        return {"status": "error", "error": "Empty feedback topic."}

    now_dt = datetime.datetime.now()
    now_iso = now_dt.isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT score, positive_hits, negative_hits, last_feedback_at FROM behavior_weights WHERE topic_key = ?",
            (t_key,),
        ).fetchone()
        if row:
            # Decay prior deviation gently toward neutral 1.0 over 14-day half-life
            w = _decay_weight(row["last_feedback_at"], now_dt, half_life_days=14.0)
            base_score = 1.0 + (float(row["score"]) - 1.0) * w
            pos_hits = int(row["positive_hits"]) + (1 if delta > 0 else 0)
            neg_hits = int(row["negative_hits"]) + (1 if delta < 0 else 0)
        else:
            base_score = 1.0
            pos_hits = 1 if delta > 0 else 0
            neg_hits = 1 if delta < 0 else 0

        new_score = round(max(0.05, min(2.0, base_score + float(delta))), 4)
        conn.execute("""
            INSERT INTO behavior_weights (topic_key, display_topic, score, positive_hits, negative_hits, last_feedback_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(topic_key) DO UPDATE SET
                display_topic = excluded.display_topic,
                score = excluded.score,
                positive_hits = excluded.positive_hits,
                negative_hits = excluded.negative_hits,
                last_feedback_at = excluded.last_feedback_at
        """, (t_key, clean_topic[:100], new_score, pos_hits, neg_hits, now_iso))
        conn.commit()

    return {
        "status": "success",
        "topic": clean_topic,
        "topic_key": t_key,
        "score": new_score,
        "positive_hits": pos_hits,
        "negative_hits": neg_hits,
        "source": source,
    }


def get_topic_affinity(topic: str) -> float:
    """
    Returns time-decayed reinforcement affinity for a topic in [0.05, 2.0] (1.0 = neutral).
    Scores < 0.45 indicate user-muted/dismissed topics.
    """
    t_key = _norm_topic_key(topic)
    if not t_key:
        return 1.0
    now_dt = datetime.datetime.now()
    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT topic_key, display_topic, score, last_feedback_at FROM behavior_weights WHERE topic_key = ?",
                (t_key,),
            ).fetchone()
            if not row:
                # Fallback Jaccard token-overlap matching (>= 0.50, prevents 1 generic word poisoning other topics)
                t_tokens = {w for w in t_key.split("_") if len(w) >= 3}
                if t_tokens:
                    all_rows = conn.execute("SELECT topic_key, display_topic, score, last_feedback_at FROM behavior_weights").fetchall()
                    best_ratio = 0.0
                    for cand in all_rows:
                        c_tokens = {w for w in cand["topic_key"].split("_") if len(w) >= 3}
                        if not c_tokens:
                            continue
                        ov = len(t_tokens & c_tokens)
                        ratio = ov / len(t_tokens | c_tokens)
                        if ratio >= 0.50 and ratio > best_ratio:
                            best_ratio = ratio
                            row = cand
            if row:
                w = _decay_weight(row["last_feedback_at"], now_dt, half_life_days=14.0)
                return round(1.0 + (float(row["score"]) - 1.0) * w, 4)
    except Exception:
        pass
    return 1.0


def is_user_in_deep_focus() -> Dict[str, Any]:
    """
    Detects whether user is in deep workflow/flow state (active Brainstorm Mode,
    running foreground IDE + active GPU load, or active autonomous daemon tasks).
    """
    reasons: List[str] = []
    try:
        from backend.core.wake_word_listener import _BRAINSTORM_ACTIVE
        if _BRAINSTORM_ACTIVE:
            reasons.append("voice_brainstorm_active")
    except Exception:
        pass

    try:
        from backend.core.workstation_sensors import get_live_active_window, get_live_gpu_metrics
        win = get_live_active_window() or {}
        title = str(win.get("title") or "").lower()
        proc = str(win.get("process") or "").lower()
        if any(k in proc or k in title for k in ("code", "antigravity", "cursor", "pycharm", "devenv", "terminal", "powershell")):
            gpu = get_live_gpu_metrics() or {}
            if isinstance(gpu.get("load_percent"), (int, float)) and gpu["load_percent"] >= 35:
                reasons.append("ide_plus_active_compute")
    except Exception:
        pass

    return {
        "in_deep_focus": len(reasons) > 0,
        "reasons": reasons,
    }


def get_current_habit_summary() -> str:
    """Returns the current time-decayed habit summary plus learned topic preferences."""
    base = "Work schedule: Active systems developer. Primary environment: Antigravity IDE, Python & Docker."
    try:
        with get_db() as conn:
            row = conn.execute("SELECT value FROM habit_profiles WHERE key = 'user_profile'").fetchone()
            if row and row["value"]:
                base = row["value"]
            weights = conn.execute(
                "SELECT display_topic, score, last_feedback_at FROM behavior_weights ORDER BY last_feedback_at DESC LIMIT 12"
            ).fetchall()
            now_dt = datetime.datetime.now()
            boosted: List[str] = []
            muted: List[str] = []
            for w_row in weights:
                dec = 1.0 + (float(w_row["score"]) - 1.0) * _decay_weight(w_row["last_feedback_at"], now_dt, 14.0)
                if dec >= 1.25:
                    boosted.append(w_row["display_topic"])
                elif dec <= 0.65:
                    muted.append(w_row["display_topic"])
            if boosted:
                base += f" High-interest topics: {', '.join(boosted[:3])}."
            if muted:
                base += f" Suppressed/muted topics: {', '.join(muted[:3])}."
    except Exception:
        pass
    return base


def record_strategy_outcome(
    domain: str,
    task_summary: str,
    strategy: str,
    outcome: str,
    lesson: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Logs a real execution outcome (success / failure / corrected) into unleash_habits.db
    so future planning can retrieve past failure & success patterns instead of repeating mistakes.
    """
    import json

    init_habit_db()
    now_iso = datetime.datetime.now().isoformat()
    safe_domain = str(domain or "general").strip()[:60]
    safe_task = str(task_summary or "").strip()[:240]
    safe_strategy = str(strategy or "").strip()[:240]
    safe_outcome = str(outcome or "unknown").strip().lower()[:32]
    safe_lesson = str(lesson or "").strip()[:300]
    meta_json = json.dumps(metadata or {}, ensure_ascii=False)

    conn = get_db()
    try:
        cur = conn.execute(
            """
            INSERT INTO strategy_outcomes (timestamp, domain, task_summary, strategy, outcome, lesson, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (now_iso, safe_domain, safe_task, safe_strategy, safe_outcome, safe_lesson, meta_json),
        )
        conn.commit()
        return {
            "status": "success",
            "id": cur.lastrowid,
            "domain": safe_domain,
            "outcome": safe_outcome,
            "timestamp": now_iso,
        }
    finally:
        conn.close()


def get_strategy_lessons(
    domain: Optional[str] = None,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Retrieves recent behavioral/strategy lessons (failures and verified successes) for planning."""
    import json

    init_habit_db()
    safe_limit = max(1, min(50, int(limit)))
    conn = get_db()
    try:
        if domain:
            rows = conn.execute(
                """
                SELECT * FROM strategy_outcomes
                WHERE domain = ?
                ORDER BY id DESC LIMIT ?
                """,
                (str(domain).strip()[:60], safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM strategy_outcomes ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
    finally:
        conn.close()

    results: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
        except Exception:
            d["metadata"] = {}
        results.append(d)
    return results

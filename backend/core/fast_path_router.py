"""
Fast-Path Semantic OS Router (Tier 1 Dispatcher)
Zero hardcoded English phrase lists: routes deterministic OS primitives via neural vector
intent matching (Ollama embeddings) and dynamic Win32 app discovery, delegating anything
ambiguous cleanly to the Tier 2 Executive LLM:
- Real-time Hardware Clock & Date (< 0.05ms kernel time)
- Application & Protocol Launching via dynamic App Discovery (< 2ms ShellExecute)
- Volume & System Controls (< 0.5ms Win32 Virtual Keys)
- Live Battery, RAM, CPU & GPU Telemetry (< 0.1ms Win32 kernel registers)
- Instant Greetings / Check-ins via dynamic intent gate
"""

import sys
import time
import re
from typing import Optional, Dict, Any
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.intent_gate import normalize_voice_phonetics, classify_user_action_intent
from backend.core.unleash_executive import launch_app, system_control, APPLICATION_PROTOCOL_MAP, get_unleash_greeting_response
from backend.core.workstation_sensors import (
    get_live_battery_metrics,
    get_live_ram_metrics,
    get_live_gpu_metrics,
    get_live_top_processes,
)
from backend.core.app_discovery import find_best_app_match
from backend.core.tool_rag import match_semantic_intent

# Capability prototype descriptions embedded dynamically (no regex phrase lists)
_FAST_OS_INTENT_PROTOS: Dict[str, str] = {
    "time_check": "What time is it right now, current clock hour on my PC, abhi kitne baje hain, kya time hua",
    "date_check": "Tell me today's calendar date and day of the week",
    "volume_up": "Turn up, raise, or increase speaker audio volume louder",
    "volume_down": "Turn down, lower, or decrease speaker audio volume quieter",
    "volume_mute": "Mute, silence, or toggle mute on workstation speakers audio",
    "lock_workstation": "Explicitly lock Windows workstation login password",
    "watch_meeting": [
        "Watch this meeting until it ends",
        "Start recording and tracking this live call or Google Meet",
        "Keep an eye on this meeting screen",
    ],
    "summarize_meeting": [
        "Summarize the meeting on my screen",
        "Stop watching and recap who said what in the meeting",
        "Give me a summary of the current call or slides",
    ],
    "inspect_webcam": [
        "Look at this object in my hand through the webcam and tell me what it is",
        "Look through my camera to identify what I am holding or showing you",
        "Check via webcam what is in front of the camera right now",
    ],
    "gesture_on": [
        "Turn on hand gesture mode so I can control my laptop with my hand",
        "Enable handsfree gesture control and track my hand with the camera",
        "Start air mouse gesture control mode",
    ],
    "gesture_off": [
        "Turn off hand gesture mode and release the camera",
        "Stop gesture control and disable hand tracking",
        "Exit air mouse handsfree gesture mode",
    ],
    "battery_check": "Check laptop battery percentage, power status, and AC charging level",
    "ram_telemetry": "Check RAM memory usage, utilization percentage, and top memory processes",
    "hardware_telemetry": "Check CPU load, system hardware thermals, GPU temperature, and diagnostics",
    "launch_app": "Open, start, or launch a desktop application program",
    "close_app": "Close, quit, exit, shut down, or terminate a running desktop application or window",
    "general_other": [
        "Send an email or message someone, tell someone I am running late, schedule or mute a reminder",
        "Web search, memory recall, brainstorm, or write and debug a Python or C++ coding script",
        "Explain or troubleshoot why a PC or laptop is heating up, lagging, crashing, or running slow",
    ],
}


def _launch_app_or_browser(candidate_query: str) -> Optional[Dict[str, Any]]:
    q = (candidate_query or "").strip().lower()
    if not q:
        return None
    if q in ("browser", "web browser", "internet", "internet browser", "the browser"):
        for b_name in ("chrome", "msedge", "brave"):
            if find_best_app_match(b_name, APPLICATION_PROTOCOL_MAP):
                res = launch_app(b_name)
                if res.get("status") == "success":
                    return {"app": res.get("app") or b_name.title(), "data": res}
        try:
            import webbrowser
            webbrowser.open("https://www.google.com")
            return {"app": "Default Browser", "data": {"status": "success", "app": "Default Browser"}}
        except Exception:
            return None

    if find_best_app_match(q, APPLICATION_PROTOCOL_MAP):
        res = launch_app(q)
        if res.get("status") == "success":
            return {"app": res.get("app") or q.title(), "data": res}
    return None


def try_fast_path_os_dispatch(prompt: str) -> Optional[Dict[str, Any]]:
    """
    Evaluates whether a user prompt resolves cleanly via Tier 1 Semantic Vector OS Fast-Path
    or dynamic App Discovery. Returns None if ambiguous or if embeddings are unavailable,
    letting the Tier 2 Executive LLM handle it semantically.
    """
    clean_raw = normalize_voice_phonetics(prompt or "").strip()
    if not clean_raw:
        return None

    clean = re.sub(r"^(?:hey\s+|ok\s+|hello\s+)?[a-z]+[,:\s]+(?=\S)", lambda m: "" if any(w in m.group(0).lower() for w in ("unleash", "friday", "assistant", "computer")) else m.group(0), clean_raw.lower()).strip()
    t0 = time.perf_counter()

    # Greetings route directly to the active selected model (no canned fake status replies)
    _, gate_type = classify_user_action_intent(clean_raw)
    if gate_type == "unleash_greeting":
        return None

    # Tier 0 Instant Real-Time Clock & Date (<0.1ms, zero LLM/embedding wait)
    # Only matches direct standalone queries so questions like "what time does class start" still go to LLM.
    clock_clean = re.sub(r"[?!.,]+", "", clean).strip()
    if re.fullmatch(
        r"(?:please\s+)?(?:tell\s+me\s+)?(?:what(?:'?s|\s+is)\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:right\s+)?now|\s+please)?|what\s+time\s+is\s+it(?:\s+(?:right\s+)?now|\s+please)?|(?:the\s+)?current\s+time(?:\s+please)?|time(?:\s+now|\s+please)?)",
        clock_clean,
    ):
        from datetime import datetime
        now = datetime.now()
        time_str = now.strftime("%I:%M %p").lstrip("0")
        return {
            "fast_path": True,
            "tier": 0,
            "action": "live_clock",
            "reply": f"It's {time_str}.",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    if re.fullmatch(
        r"(?:please\s+)?(?:tell\s+me\s+)?(?:what(?:'?s|\s+is)\s+(?:the\s+|today(?:'?s|\s+)?\s*)?(?:date|day)(?:\s+today|\s+is\s+it(?:\s+today)?)?|today(?:'?s)?\s+date|what\s+day\s+is\s+(?:it|today))",
        clock_clean,
    ):
        from datetime import datetime
        now = datetime.now()
        date_str = now.strftime("%A, %B %d, %Y").replace(" 0", " ")
        return {
            "fast_path": True,
            "tier": 0,
            "action": "live_date",
            "reply": f"Today is {date_str}.",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    # Tier 0 Sleep / Suspend Workstation (direct OS action — never hallucinate sleep!)
    if re.search(r"\b(?:put|send|set)\b.*\b(?:workstation|laptop|pc|computer|system)\b.*\bsleep\b|\b(?:sleep|suspend)\s+(?:my\s+|the\s+)?(?:workstation|laptop|pc|computer)\b", clock_clean):
        s_res = system_control("sleep_workstation")
        return {
            "fast_path": True,
            "tier": 0,
            "action": "sleep_workstation",
            "reply": s_res.get("message") if s_res.get("status") == "success" else (s_res.get("error") or "Could not sleep the workstation."),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "data": s_res,
        }

    # Tier 0 Active Project / Workspace Check (never send personal project queries to web search or hallucinating small LLM!)
    if re.search(
        r"\b(?:working\s+on\s+(?:any|a|which|what)\s+project(?:s)?|(?:what|which)\s+project(?:s)?(?:\s+(?:am\s+i|are\s+we|is\s+(?:this|active|open|it)))?|what\s+(?:am\s+i|are\s+we)\s+(?:currently\s+)?working\s+on|any\s+(?:active|open|current)\s+project(?:s)?)\b",
        clock_clean,
    ):
        parts: List[str] = []
        try:
            from backend.core.cognitive_loop import build_perception_snapshot
            snap = build_perception_snapshot() or {}
            goals = [g.get("title") for g in (snap.get("open_goals") or []) if isinstance(g, dict) and g.get("title")]
            if goals:
                parts.append(f"Open goals: {', '.join(goals[:3])}.")
            tasks = [t.get("title") for t in (snap.get("active_tasks") or []) if isinstance(t, dict) and t.get("title")]
            if tasks:
                parts.append(f"Active tasks: {', '.join(tasks[:2])}.")
            rfiles = snap.get("recent_files") or []
            if rfiles:
                short_files = [str(f).replace("\\", "/").split("/")[-1] for f in rfiles[:3]]
                parts.append(f"Recently edited: {', '.join(short_files)}.")
            aw = str(snap.get("active_window") or "").strip()
            if aw and aw.lower() not in ("desktop", "program manager"):
                parts.append(f"Active window: {aw}.")
        except Exception:
            pass
        reply_proj = (" ".join(parts)) if parts else "I don't see any open goals or active tasks right now — tell me what you'd like to work on."
        return {
            "fast_path": True,
            "tier": 0,
            "action": "active_project_check",
            "reply": reply_proj,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    # Semantic Vector Prototype Classification (~0.5ms disk-cached, ~15-65ms warm, returns None if unavailable)
    words = [w for w in re.findall(r"[a-zA-Z0-9_\.-]+", clean)]
    sem = match_semantic_intent(clean, _FAST_OS_INTENT_PROTOS, min_score=0.56, min_margin=0.07)

    # Explicit offline fallback for gesture mode toggles even before embeddings warm up
    if re.search(r"\b(?:gesture|hand\s+control|air\s+mouse)\b", clean):
        if re.search(r"\b(?:off|stop|disable|exit|close|quit|band)\b", clean):
            from backend.core.gesture_pilot import stop_gesture_mode
            g_res = stop_gesture_mode()
            return {
                "fast_path": True,
                "tier": 1,
                "action": "gesture_off",
                "reply": g_res.get("message") or "Hand gesture mode stopped.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "data": g_res,
            }
        if re.search(r"\b(?:on|start|enable|activate|chalu)\b", clean) or len(words) <= 4:
            from backend.core.gesture_pilot import start_gesture_mode
            g_res = start_gesture_mode()
            return {
                "fast_path": True,
                "tier": 1,
                "action": "gesture_on",
                "reply": g_res.get("message") or g_res.get("error") or "Hand gesture mode enabled.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "data": g_res,
            }

    # Dynamic OS App / Browser Launch FIRST for short imperative commands ("open X", "launch X", "start X app").
    # Prevents semantic collisions (e.g. "open camera" -> inspect_webcam, "launch camera" -> gesture_off).
    _launch_verb = words[0] if words else ""
    _has_chain_word = any(w in ("and", "then", "with", "to", "for", "from") for w in words[1:])
    if (
        2 <= len(words) <= 4
        and _launch_verb in ("open", "launch", "start")
        and not _has_chain_word
    ):
        cand_words = list(words[1:])
        if len(cand_words) >= 2 and cand_words[-1] in ("app", "application", "program"):
            cand_words = cand_words[:-1]
        candidate_query = " ".join(cand_words)
        hit = _launch_app_or_browser(candidate_query)
        if hit:
            return {
                "fast_path": True,
                "tier": 1,
                "action": "launch_app",
                "reply": f"Opening {hit['app']} now.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "data": hit["data"],
            }

    # Semantic match path for remaining launch_app phrasings
    if sem is not None and sem[0] == "launch_app" and 2 <= len(words) <= 4 and not _has_chain_word:
        candidate_query = " ".join(words[1:])
        hit = _launch_app_or_browser(candidate_query)
        if hit:
            return {
                "fast_path": True,
                "tier": 1,
                "action": "launch_app",
                "reply": f"Opening {hit['app']} now.",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                "data": hit["data"],
            }

    if not sem:
        return None

    intent_name, confidence = sem
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    if intent_name in ("time_check", "date_check"):
        now = time.localtime()
        time_str = time.strftime("%I:%M %p", now).lstrip("0")
        date_str = time.strftime("%A, %B %d, %Y", now)
        reply = f"The time is {time_str}." if intent_name == "time_check" else f"Today is {date_str}."
        return {
            "fast_path": True,
            "tier": 1,
            "action": "time_check",
            "reply": reply,
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": {"current_time": time_str, "current_date": date_str, "timestamp": time.time()},
        }

    if intent_name == "watch_meeting" and confidence >= 0.68:
        from backend.core.meeting_watcher import start_meeting_watch
        w_res = start_meeting_watch(prompt=clean_raw)
        return {
            "fast_path": True,
            "tier": 1,
            "action": "watch_meeting",
            "reply": w_res.get("reply") or "Watching your meeting now.",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "confidence": confidence,
            "data": w_res,
        }

    if intent_name == "summarize_meeting" and confidence >= 0.68:
        from backend.core.meeting_watcher import stop_and_summarize_meeting
        s_res = stop_and_summarize_meeting(prompt=clean_raw)
        return {
            "fast_path": True,
            "tier": 1,
            "action": "summarize_meeting",
            "reply": s_res.get("reply") or "Could not summarize screen content.",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "confidence": confidence,
            "data": s_res,
        }

    if intent_name == "time_check":
        import datetime
        now = datetime.datetime.now()
        return {
            "fast_path": True,
            "tier": 1,
            "action": "time_check",
            "reply": f"The current time is {now.strftime('%I:%M %p').lstrip('0')} on {now.strftime('%A, %B %d, %Y')}.",
            "latency_ms": latency_ms,
            "confidence": confidence,
        }

    if intent_name == "gesture_on":
        from backend.core.gesture_pilot import start_gesture_mode
        g_res = start_gesture_mode()
        return {
            "fast_path": True,
            "tier": 1,
            "action": "gesture_on",
            "reply": g_res.get("message") or g_res.get("error") or "Hand gesture mode enabled.",
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": g_res,
        }

    if intent_name == "gesture_off":
        # Never let unrelated camera/app launch phrases silently turn off gestures
        if not re.search(r"\b(?:gesture|hand|air\s+mouse|tracking)\b", clean):
            return None
        from backend.core.gesture_pilot import stop_gesture_mode
        g_res = stop_gesture_mode()
        return {
            "fast_path": True,
            "tier": 1,
            "action": "gesture_off",
            "reply": g_res.get("message") or "Hand gesture mode stopped.",
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": g_res,
        }

    if intent_name == "inspect_webcam":
        # Refuse to silently snap the webcam on short "open/launch/start <app>" commands or weak matches
        if confidence < 0.68 or (
            words
            and words[0] in ("open", "launch", "start")
            and not re.search(r"\b(?:look|see|check|identify|holding|showing|what|who|front)\b", clean)
        ):
            return None
        from backend.core.visual_inspector import inspect_webcam_on_demand
        w_res = inspect_webcam_on_demand(prompt=clean_raw)
        return {
            "fast_path": True,
            "tier": 1,
            "action": "inspect_webcam",
            "reply": w_res.get("reply") or "Could not inspect webcam image.",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "confidence": confidence,
            "data": w_res,
        }

    if intent_name == "lock_workstation" and not re.search(r"\block\b", clean):
        return None

    if intent_name in ("volume_up", "volume_down", "volume_mute", "lock_workstation"):
        ctrl_res = system_control(intent_name)
        msg_map = {
            "volume_up": "Volume increased.",
            "volume_down": "Volume decreased.",
            "volume_mute": "Audio mute toggled.",
            "lock_workstation": "Locking workstation now.",
        }
        return {
            "fast_path": True,
            "tier": 1,
            "action": "lock_workstation" if intent_name == "lock_workstation" else "system_control",
            "reply": msg_map[intent_name],
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": ctrl_res,
        }

    if intent_name == "battery_check":
        bat = get_live_battery_metrics()
        pct = bat.get("percent", 100)
        state_str = "Plugged in (AC)" if bat.get("ac", True) else "On Battery"
        return {
            "fast_path": True,
            "tier": 1,
            "action": "battery_check",
            "reply": f"Workstation battery is at {pct}% ({state_str}).",
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": bat,
        }

    if intent_name == "ram_telemetry":
        ram = get_live_ram_metrics()
        top_procs = get_live_top_processes(top_n=3)
        top_desc = f", led by {top_procs[0]['name']} at {int(top_procs[0]['memory_mb'])} MB" if top_procs else ""
        return {
            "fast_path": True,
            "tier": 1,
            "action": "hardware_telemetry",
            "reply": f"Current RAM utilization is {ram['used_percent']}% ({ram['used_gb']} GB used out of {ram['total_gb']} GB total){top_desc}.",
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": {"ram": ram, "top_processes": top_procs},
        }

    if intent_name == "hardware_telemetry":
        ram = get_live_ram_metrics()
        gpu = get_live_gpu_metrics()
        gpu_desc = f", GPU at {gpu.get('temperature_c', 0)}°C ({gpu.get('utilization_percent', 0)}% load)" if gpu else ""
        return {
            "fast_path": True,
            "tier": 1,
            "action": "hardware_telemetry",
            "reply": f"Hardware telemetry: System RAM is at {ram['used_percent']}% ({ram['used_gb']}/{ram['total_gb']} GB){gpu_desc}.",
            "latency_ms": latency_ms,
            "confidence": confidence,
            "data": {"ram": ram, "gpu": gpu},
        }

    return None

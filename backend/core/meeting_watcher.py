"""
Continuous Meeting & Screen Watcher with Auto-Stop and Speaker Attribution.

Tracks a live meeting (Google Meet, Zoom, Teams, browser call, or shared screen):
- Captures screen OCR (`win_ocr.ps1`) periodically and deduplicates new captions/slides.
- Captures rolling WASAPI speaker loopback audio (`audio_aec.py`) and transcribes chunks via `faster-whisper`.
- Extracts "Who said what" cleanly when Live Captions (`CC`) or meeting chat display `Name: utterance`.
- Automatically stops and generates a full LLM summary when the meeting window closes/ends,
  or on explicit user request ("summarize the meeting").
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

_MEETING_TITLE_HINTS = ("meet", "zoom", "teams", "webex", "huddle", "discord", "call")
_MEETING_ENDED_HINTS = ("you left the meeting", "the meeting has ended", "return to home screen", "call ended")


def _extract_speaker_lines(ocr_text: str) -> List[str]:
    """Extracts clean caption/chat lines, preserving `Speaker: text` attribution when visible."""
    out: List[str] = []
    for raw in (ocr_text or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if len(line) < 4:
            continue
        # Skip common UI chrome noise (timestamps alone, single icons)
        if re.fullmatch(r"[\d:AMPamp\s\-\./|•]+", line):
            continue
        out.append(line)
    return out


class MeetingWatcher:
    """Singleton background watcher tracking screen captions/slides + speaker audio until meeting end."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = 0.0
        self._target_window_hint = ""
        self._seen_lines: set[str] = set()
        self._timeline: List[Dict[str, str]] = []
        self._pending_summary: Optional[str] = None
        self._last_audio_ts = 0.0
        self._missing_window_ticks = 0

    @property
    def is_active(self) -> bool:
        return self._active

    def pop_pending_summary(self) -> Optional[str]:
        with self._lock:
            msg = self._pending_summary
            self._pending_summary = None
            return msg

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": self._active,
                "elapsed_sec": round(time.time() - self._started_at, 1) if self._active else 0.0,
                "target_window": self._target_window_hint,
                "captured_entries": len(self._timeline),
            }

    def start(self, prompt: str = "") -> Dict[str, Any]:
        with self._lock:
            if self._active:
                return {
                    "status": "success",
                    "already_active": True,
                    "reply": f"Already watching your meeting ({len(self._timeline)} entries captured so far). Say 'summarize the meeting' whenever you're ready.",
                }
            self._active = True
            self._stop_event.clear()
            self._started_at = time.time()
            self._seen_lines.clear()
            self._timeline.clear()
            self._pending_summary = None
            self._last_audio_ts = time.monotonic()
            self._missing_window_ticks = 0
            self._target_window_hint = self._detect_meeting_window_hint()

        try:
            from backend.core.audio_aec import start_aec_loopback
            start_aec_loopback()
        except Exception:
            pass

        self._thread = threading.Thread(target=self._watch_loop, daemon=True, name="UnleashMeetingWatcher")
        self._thread.start()
        win_msg = f" ({self._target_window_hint})" if self._target_window_hint else ""
        return {
            "status": "success",
            "reply": (
                f"Watching your meeting now{win_msg}. I'll track screen captions/slides and call audio "
                "until you ask for a summary or the meeting ends. (Tip: turn on Captions `CC` for per-speaker names!)"
            ),
        }

    def _detect_meeting_window_hint(self) -> str:
        try:
            from backend.core.desktop_perception import get_ambient_desktop_context
            ctx = get_ambient_desktop_context()
            active = str(ctx.get("active_window") or "").strip()
            if any(h in active.lower() for h in _MEETING_TITLE_HINTS):
                return active[:80]
            for w in ctx.get("open_windows") or []:
                ws = str(w or "").strip()
                if any(h in ws.lower() for h in _MEETING_TITLE_HINTS):
                    return ws[:80]
            return active[:80]
        except Exception:
            return ""

    def _is_target_meeting_still_open(self, latest_ocr: str) -> bool:
        low_ocr = (latest_ocr or "").lower()
        if any(phrase in low_ocr for phrase in _MEETING_ENDED_HINTS):
            return False
        if not self._target_window_hint:
            return True
        if not any(h in self._target_window_hint.lower() for h in _MEETING_TITLE_HINTS):
            return True
        try:
            from backend.core.desktop_perception import get_ambient_desktop_context
            ctx = get_ambient_desktop_context()
            all_wins = [str(ctx.get("active_window") or "")] + [str(w or "") for w in (ctx.get("open_windows") or [])]
            for w in all_wins:
                if any(h in w.lower() for h in _MEETING_TITLE_HINTS):
                    return True
            return False
        except Exception:
            return True

    def _capture_tick(self, poll_audio_secs: float = 12.0) -> None:
        from backend.core.visual_inspector import capture_desktop_screenshot, _extract_screen_ocr
        img_path = capture_desktop_screenshot()
        ocr_text = _extract_screen_ocr(img_path) if img_path else ""
        ts_str = time.strftime("%H:%M:%S")

        new_lines = []
        for line in _extract_speaker_lines(ocr_text):
            key = line.lower()
            if key not in self._seen_lines:
                self._seen_lines.add(key)
                new_lines.append(line)

        if new_lines:
            with self._lock:
                self._timeline.append({"t": ts_str, "source": "screen", "text": " | ".join(new_lines[:18])})

        # Continuous speaker loopback transcription (slices exact elapsed delta so no audio is skipped)
        now_m = time.monotonic()
        delta_s = now_m - self._last_audio_ts
        if delta_s >= poll_audio_secs and delta_s >= 0.8:
            self._last_audio_ts = now_m
            try:
                import numpy as np
                from backend.core.audio_aec import get_recent_speaker_audio_f32
                audio = get_recent_speaker_audio_f32(seconds=min(115.0, max(1.0, delta_s)))
                if audio is not None and float(np.sqrt(np.mean(audio * audio))) > 0.0025:
                    from backend.core.wake_word_listener import _get_local_whisper_model
                    w_model = _get_local_whisper_model()
                    if w_model is not None:
                        segs, _ = w_model.transcribe(audio, language="en", beam_size=1, temperature=0.0, vad_filter=True)
                        spoken = " ".join(s.text.strip() for s in segs if s.text).strip()
                        if spoken:
                            with self._lock:
                                self._timeline.append({"t": ts_str, "source": "call_audio", "text": spoken})
            except Exception:
                pass

        # Auto-stop check when tracking a meeting window
        if not self._is_target_meeting_still_open(ocr_text):
            self._missing_window_ticks += 1
        else:
            self._missing_window_ticks = 0

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._capture_tick(poll_audio_secs=12.0)
                if self._missing_window_ticks >= 2 and (time.time() - self._started_at) >= 15.0:
                    # Meeting window ended/closed -> auto-summarize & queue notification
                    res = self.stop_and_summarize(prompt="Auto-summary after meeting ended", _from_watcher_thread=True)
                    with self._lock:
                        self._pending_summary = res.get("reply")
                    break
            except Exception:
                pass
            self._stop_event.wait(10.0)

    def stop_and_summarize(self, prompt: str = "Summarize the meeting", _from_watcher_thread: bool = False) -> Dict[str, Any]:
        with self._lock:
            was_active = self._active
            self._active = False
            self._stop_event.set()
            entries = list(self._timeline)
            elapsed = round(time.time() - self._started_at, 1) if self._started_at else 0.0

        if not _from_watcher_thread and self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

        # Run one final capture flush to ensure latest screen + audio isn't missed
        try:
            self._capture_tick(poll_audio_secs=0.0)
            with self._lock:
                entries = list(self._timeline)
        except Exception:
            pass

        if not was_active and not entries:
            from backend.core.visual_inspector import summarize_meeting_on_screen
            res = summarize_meeting_on_screen(prompt=prompt)
            res["watched_full_session"] = False
            return res

        # Build chronological transcript + screen timeline
        timeline_lines = [f"[{e['t']}] ({e['source']}) {e['text']}" for e in entries[-80:]]
        timeline_blob = "\n".join(timeline_lines).strip()
        if not timeline_blob:
            return {
                "status": "success",
                "watched_full_session": True,
                "reply": f"Watched for {elapsed}s, but no readable captions, slides, or speaker audio were captured.",
            }

        summary = self._llm_summarize_timeline(prompt=prompt, timeline_blob=timeline_blob, elapsed=elapsed)
        # Save meeting summary into Hybrid Memory cleanly when available
        try:
            from backend.core.latent_kv_pilot import ingest_document_to_vector_kv
            ingest_document_to_vector_kv(
                title=f"Meeting Summary ({time.strftime('%Y-%m-%d %H:%M')})",
                text=summary,
                doc_id=f"meeting_{int(time.time())}",
            )
        except Exception:
            pass

        return {
            "status": "success",
            "watched_full_session": True,
            "elapsed_sec": elapsed,
            "entries_count": len(entries),
            "reply": summary,
        }

    def _llm_summarize_timeline(self, prompt: str, timeline_blob: str, elapsed: float) -> str:
        sys_msg = (
            "You summarize recorded meeting timelines accurately. Organize into:\n"
            "1. **Topic / Overview**\n"
            "2. **Who Said What / Key Points** (attribute speaker names ONLY if explicitly present in captions/text; otherwise label as Call Audio / Screen)\n"
            "3. **Decisions & Action Items**\n"
            "Never invent names, numbers, or facts not present in the timeline."
        )
        user_msg = f"User request: {prompt}\nDuration watched: ~{int(elapsed)}s\n\nMeeting Timeline:\n{timeline_blob[:6000]}"

        try:
            from backend.core.privacy_mode import is_frontier_allowed
            if is_frontier_allowed():
                from backend.core.gemini_client import gemini_available, _call_gemini
                if gemini_available():
                    ans = _call_gemini(f"{sys_msg}\n\n{user_msg}")
                    if ans and ans.strip():
                        return ans.strip()
        except Exception:
            pass

        try:
            from backend.core.paths import get_ollama_base_url
            req_body = json.dumps({
                "model": (os.environ.get("UNLEASH_SUMMARY_MODEL") or "jarvis-qlora:latest").strip(),
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": user_msg},
                ],
                "stream": False,
                "options": {"temperature": 0.2, "num_predict": 420},
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{get_ollama_base_url()}/api/chat",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ans = (data.get("message") or {}).get("content", "").strip()
                if ans:
                    return ans
        except Exception:
            pass

        return f"Meeting Notes ({int(elapsed)}s):\n{timeline_blob[:900]}"


_GLOBAL_MEETING_WATCHER = MeetingWatcher()


def start_meeting_watch(prompt: str = "") -> Dict[str, Any]:
    return _GLOBAL_MEETING_WATCHER.start(prompt=prompt)


def stop_and_summarize_meeting(prompt: str = "Summarize the meeting") -> Dict[str, Any]:
    return _GLOBAL_MEETING_WATCHER.stop_and_summarize(prompt=prompt)


def get_meeting_watch_status() -> Dict[str, Any]:
    return _GLOBAL_MEETING_WATCHER.status()


def pop_completed_meeting_summary() -> Optional[str]:
    return _GLOBAL_MEETING_WATCHER.pop_pending_summary()

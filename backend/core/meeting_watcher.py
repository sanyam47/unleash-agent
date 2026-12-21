"""
Continuous Meeting & Screen Watcher (Zero-Hardcoding, ~1s Frame-Diff Vision + Zero-Gap Audio).

Tracks a live meeting or shared screen continuously:
- Samples a lightweight 320x180 grayscale frame every ~1.0s; triggers Windows OCR (`win_ocr.ps1`)
  immediately whenever pixels change (e.g. new Live Captions `CC`, slides, or chat messages)
  plus a 10s heartbeat fallback, deduplicating lines chronologically.
- Captures continuous WASAPI speaker loopback audio (`audio_aec.py`) slicing the exact elapsed
  time delta between transcriptions via `faster-whisper` (zero audio gaps).
- Detects meeting window & meeting completion semantically via neural embeddings (`tool_rag.match_semantic_intent`),
  without hardcoded brand lists or phrase tuples.
- Preserves `"Speaker: utterance"` attribution when visible in captions/chat and saves the LLM
  summary into Hybrid Memory + pops it to the Dynamic Island on completion.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional

_MEETING_WINDOW_PROTOS: Dict[str, Any] = {
    "video_call_window": [
        "Active online video conference, audio call, screen share, or virtual meeting room window",
        "Browser tab or desktop client hosting a live remote team call or voice huddle",
    ],
    "non_meeting_window": [
        "Code editor, terminal console, file explorer, desktop wallpaper, or local settings window",
        "Empty browser new tab page, local document viewer, or offline workspace",
    ],
}

_MEETING_STATE_PROTOS: Dict[str, Any] = {
    "meeting_ended": [
        "The video call has ended, you left the meeting, disconnected from the call, or returned to the home screen",
        "Call summary feedback screen after leaving an online meeting room",
    ],
    "meeting_active": [
        "Ongoing call with participants, mute microphone or camera controls, live captions, chat, or shared slides",
        "Active remote meeting session in progress with presentation content",
    ],
}


def _extract_speaker_lines(ocr_text: str) -> List[str]:
    """Extracts clean caption/chat lines, preserving `Speaker: text` attribution when visible."""
    out: List[str] = []
    for raw in (ocr_text or "").splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if len(line) < 4:
            continue
        if re.fullmatch(r"[\d:AMPamp\s\-\./|•]+", line):
            continue
        out.append(line)
    return out


def _image_to_gray_thumb(image_path: str):
    """Loads a tiny 320x180 grayscale float/int16 array for <2ms change detection."""
    import numpy as np
    from PIL import Image

    with Image.open(image_path) as im:
        gray = im.convert("L").resize((320, 180))
        return np.asarray(gray, dtype=np.int16)


class MeetingWatcher:
    """Singleton background watcher tracking screen diffs (~1s) + continuous speaker audio."""

    def __init__(
        self,
        frame_poll_secs: float = 1.0,
        ocr_heartbeat_secs: float = 10.0,
        audio_poll_secs: float = 10.0,
        diff_threshold: float = 1.8,
    ) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = 0.0
        self._target_window_hint = ""
        self._target_is_call = False
        self._seen_lines: set[str] = set()
        self._timeline: List[Dict[str, str]] = []
        self._pending_summary: Optional[str] = None
        self._prev_thumb = None
        self._last_ocr_ts = 0.0
        self._last_audio_ts = 0.0
        self._missing_window_ticks = 0

        self.frame_poll_secs = float(frame_poll_secs)
        self.ocr_heartbeat_secs = float(ocr_heartbeat_secs)
        self.audio_poll_secs = float(audio_poll_secs)
        self.diff_threshold = float(diff_threshold)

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
            self._prev_thumb = None
            self._last_ocr_ts = 0.0
            self._last_audio_ts = time.monotonic()
            self._missing_window_ticks = 0
            self._target_window_hint, self._target_is_call = self._detect_meeting_window_hint()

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
                f"Continuously watching your meeting now{win_msg}. I capture screen changes (~1s frame-diff) "
                "and call audio until you ask for a summary or the meeting ends. (Turn on Captions `CC` for per-speaker names!)"
            ),
        }

    @staticmethod
    def _classify_window_is_call(title: str) -> Optional[bool]:
        clean = (title or "").strip()
        if not clean:
            return None
        try:
            from backend.core.tool_rag import match_semantic_intent
            hit = match_semantic_intent(clean, _MEETING_WINDOW_PROTOS, min_score=0.46, min_margin=0.04)
            if hit is not None:
                return hit[0] == "video_call_window"
        except Exception:
            pass
        return None

    def _detect_meeting_window_hint(self) -> tuple[str, bool]:
        try:
            from backend.core.desktop_perception import get_ambient_desktop_context
            ctx = get_ambient_desktop_context()
            active = str(ctx.get("active_window") or "").strip()
            if active and self._classify_window_is_call(active) is True:
                return active[:80], True
            for w in ctx.get("open_windows") or []:
                ws = str(w or "").strip()
                if ws and self._classify_window_is_call(ws) is True:
                    return ws[:80], True
            return active[:80], False
        except Exception:
            return "", False

    def _is_target_meeting_still_open(self, latest_ocr: str) -> bool:
        if latest_ocr and len(latest_ocr.strip()) >= 12:
            try:
                from backend.core.tool_rag import match_semantic_intent
                hit = match_semantic_intent(latest_ocr[:600], _MEETING_STATE_PROTOS, min_score=0.48, min_margin=0.05)
                if hit is not None and hit[0] == "meeting_ended":
                    return False
            except Exception:
                pass

        if not self._target_window_hint or not self._target_is_call:
            return True

        try:
            from backend.core.desktop_perception import get_ambient_desktop_context
            ctx = get_ambient_desktop_context()
            all_wins = [str(ctx.get("active_window") or "")] + [str(w or "") for w in (ctx.get("open_windows") or [])]
            target_low = self._target_window_hint.lower()
            for w in all_wins:
                ws = w.strip()
                if not ws:
                    continue
                if ws.lower() == target_low or self._classify_window_is_call(ws) is True:
                    return True
            return False
        except Exception:
            return True

    def _capture_tick(self, poll_audio_secs: Optional[float] = None, force_ocr: bool = False) -> bool:
        """
        Captures a fast screen probe, triggers OCR only on visual change (or heartbeat/force),
        and slices continuous speaker audio. Returns True if OCR ran on this tick.
        """
        from backend.core.visual_inspector import capture_desktop_screenshot, _extract_screen_ocr

        now_m = time.monotonic()
        ts_str = time.strftime("%H:%M:%S")
        img_path = capture_desktop_screenshot()
        ocr_ran = False
        ocr_text = ""

        if img_path:
            should_ocr = bool(force_ocr or self._prev_thumb is None or (now_m - self._last_ocr_ts) >= self.ocr_heartbeat_secs)
            thumb = None
            try:
                thumb = _image_to_gray_thumb(img_path)
                if not should_ocr and self._prev_thumb is not None and thumb.shape == self._prev_thumb.shape:
                    import numpy as np
                    mad = float(np.abs(thumb - self._prev_thumb).mean())
                    if mad >= self.diff_threshold:
                        should_ocr = True
            except Exception:
                should_ocr = True

            if should_ocr:
                ocr_ran = True
                self._last_ocr_ts = now_m
                if thumb is not None:
                    self._prev_thumb = thumb
                ocr_text = _extract_screen_ocr(img_path)

                new_lines = []
                for line in _extract_speaker_lines(ocr_text):
                    key = line.lower()
                    if key not in self._seen_lines:
                        self._seen_lines.add(key)
                        new_lines.append(line)

                if new_lines:
                    with self._lock:
                        self._timeline.append({"t": ts_str, "source": "screen", "text": " | ".join(new_lines[:18])})

        # Continuous speaker loopback transcription (exact elapsed delta -> zero missed audio)
        audio_interval = self.audio_poll_secs if poll_audio_secs is None else float(poll_audio_secs)
        delta_s = time.monotonic() - self._last_audio_ts
        if delta_s >= audio_interval and delta_s >= 0.8:
            self._last_audio_ts = time.monotonic()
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

        # Auto-stop window & semantic state check
        if ocr_ran or (now_m - self._last_ocr_ts) < 0.2:
            if not self._is_target_meeting_still_open(ocr_text):
                self._missing_window_ticks += 1
            else:
                self._missing_window_ticks = 0
        return ocr_ran

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._capture_tick()
                if self._missing_window_ticks >= 2 and (time.time() - self._started_at) >= 15.0:
                    res = self.stop_and_summarize(prompt="Auto-summary after meeting ended", _from_watcher_thread=True)
                    with self._lock:
                        self._pending_summary = res.get("reply")
                    break
            except Exception:
                pass
            self._stop_event.wait(self.frame_poll_secs)

    def stop_and_summarize(self, prompt: str = "Summarize the meeting", _from_watcher_thread: bool = False) -> Dict[str, Any]:
        with self._lock:
            was_active = self._active
            self._active = False
            self._stop_event.set()
            entries = list(self._timeline)
            elapsed = round(time.time() - self._started_at, 1) if self._started_at else 0.0

        if not _from_watcher_thread and self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

        try:
            self._capture_tick(poll_audio_secs=0.0, force_ocr=True)
            with self._lock:
                entries = list(self._timeline)
        except Exception:
            pass

        if not was_active and not entries:
            from backend.core.visual_inspector import summarize_meeting_on_screen
            res = summarize_meeting_on_screen(prompt=prompt)
            res["watched_full_session"] = False
            return res

        timeline_lines = [f"[{e['t']}] ({e['source']}) {e['text']}" for e in entries[-100:]]
        timeline_blob = "\n".join(timeline_lines).strip()
        if not timeline_blob:
            return {
                "status": "success",
                "watched_full_session": True,
                "reply": f"Watched for {elapsed}s, but no readable captions, slides, or speaker audio were captured.",
            }

        summary = self._llm_summarize_timeline(prompt=prompt, timeline_blob=timeline_blob, elapsed=elapsed)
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
                "model": (os.environ.get("UNLEASH_SUMMARY_MODEL") or "unleash-qlora:latest").strip(),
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

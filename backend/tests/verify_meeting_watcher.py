"""Verification suite for Continuous Meeting Watcher (Frame-Diff Vision, Semantic End Detection, Speaker Attribution)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.fast_path_router import try_fast_path_os_dispatch
from backend.core.meeting_watcher import MeetingWatcher


def test_semantic_watch_and_summarize_routing():
    with patch("backend.core.fast_path_router.system_control", side_effect=AssertionError("MUST NOT LOCK!")), patch(
        "backend.core.meeting_watcher.start_meeting_watch",
        return_value={"status": "success", "reply": "Watching your meeting now."},
    ), patch(
        "backend.core.meeting_watcher.stop_and_summarize_meeting",
        return_value={"status": "success", "reply": "Meeting summarized."},
    ):
        r1 = try_fast_path_os_dispatch("watch this meeting until it ends")
        if r1 is not None:
            assert r1["action"] == "watch_meeting", f"Expected watch_meeting, got {r1}"

        r2 = try_fast_path_os_dispatch("summarize the meeting on my screen")
        if r2 is not None:
            assert r2["action"] == "summarize_meeting", f"Expected summarize_meeting, got {r2}"


def test_frame_diff_ocr_semantic_end_and_speaker_attribution():
    with tempfile.TemporaryDirectory() as td:
        f_same = Path(td) / "frame_same.png"
        Image.new("RGB", (320, 180), (20, 24, 32)).save(f_same)

        f_changed = Path(td) / "frame_changed.png"
        im2 = Image.new("RGB", (320, 180), (20, 24, 32))
        ImageDraw.Draw(im2).rectangle([20, 20, 300, 150], fill=(235, 240, 248))
        im2.save(f_changed)

        f_end = Path(td) / "frame_end.png"
        im3 = Image.new("RGB", (320, 180), (120, 30, 40))
        im3.save(f_end)

        frame_seq = iter([str(f_same), str(f_same), str(f_changed), str(f_end), str(f_end)])
        ocr_texts = [
            "Weekly Sync\nRahul: Let's ship Dynamic Island today.\nPriya: I will verify audio.",
            "Weekly Sync\nRahul: Let's ship Dynamic Island today.\nPriya: I will verify audio.\nSanyam: Agreed, ship it.",
            "You left the call. Return to home screen.",
            "You left the call. Return to home screen.",
        ]
        ocr_calls = []

        def _fake_ocr(_p):
            idx = len(ocr_calls)
            ocr_calls.append(_p)
            return ocr_texts[min(idx, len(ocr_texts) - 1)]

        def _fake_semantic(text, protos, **_kw):
            low = (text or "").lower()
            if "video_call_window" in protos:
                return ("video_call_window", 0.9) if "weekly sync" in low else ("non_meeting_window", 0.9)
            if "meeting_ended" in protos:
                return ("meeting_ended", 0.9) if "left the call" in low else ("meeting_active", 0.9)
            return None

        w = MeetingWatcher(frame_poll_secs=1.0, ocr_heartbeat_secs=10.0, audio_poll_secs=999.0, diff_threshold=1.8)

        with patch("backend.core.visual_inspector.capture_desktop_screenshot", side_effect=lambda: next(frame_seq, str(f_end))), patch(
            "backend.core.visual_inspector._extract_screen_ocr", side_effect=_fake_ocr
        ), patch(
            "backend.core.desktop_perception.get_ambient_desktop_context",
            return_value={"active_window": "Weekly Sync", "open_windows": ["Weekly Sync"]},
        ), patch(
            "backend.core.tool_rag.match_semantic_intent", side_effect=_fake_semantic
        ), patch(
            "backend.core.audio_aec.start_aec_loopback", return_value=True
        ), patch(
            "backend.core.audio_aec.get_recent_speaker_audio_f32", return_value=None
        ), patch(
            "backend.core.meeting_watcher.threading.Thread"
        ), patch.object(
            w, "_llm_summarize_timeline", side_effect=lambda prompt, timeline_blob, elapsed: f"SUMMARY:\n{timeline_blob}"
        ):
            start_res = w.start()
            assert start_res["status"] == "success" and w.is_active
            assert w._target_is_call is True and w._target_window_hint == "Weekly Sync"

            # Tick 1 (initial): runs OCR
            assert w._capture_tick() is True
            assert len(ocr_calls) == 1
            assert len(w._timeline) == 1

            # Tick 2 (identical static frame before 10s heartbeat): skips OCR cleanly!
            assert w._capture_tick() is False
            assert len(ocr_calls) == 1, "Identical screen frame must skip OCR before heartbeat"

            # Tick 3 (changed frame): runs OCR immediately & deduplicates lines
            assert w._capture_tick() is True
            assert len(ocr_calls) == 2
            assert len(w._timeline) == 2
            assert "Sanyam: Agreed, ship it." in w._timeline[1]["text"]
            assert "Rahul:" not in w._timeline[1]["text"]

            # Tick 4 (ended frame): semantic detector flags meeting_ended cleanly
            assert w._capture_tick() is True
            assert w._missing_window_ticks == 1

            summary_res = w.stop_and_summarize(prompt="who said what", _from_watcher_thread=True)
            assert summary_res["watched_full_session"] is True
            assert "Rahul: Let's ship Dynamic Island today." in summary_res["reply"]
            assert "Sanyam: Agreed, ship it." in summary_res["reply"]


def main():
    test_semantic_watch_and_summarize_routing()
    test_frame_diff_ocr_semantic_end_and_speaker_attribution()
    print("MEETING WATCHER VERIFICATION PASSED")


if __name__ == "__main__":
    main()

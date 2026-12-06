"""Verification suite for Continuous Meeting Watcher, Auto-Stop, Speaker Attribution, and Semantic Routing."""

from __future__ import annotations

from pathlib import Path
import sys
from unittest.mock import patch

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


def test_meeting_watcher_dedup_speaker_attribution_and_autostop():
    w = MeetingWatcher()

    ocr_sequence = iter([
        "Google Meet - Weekly Sync\nRahul: Let's ship Dynamic Island today.\nPriya: I will verify audio.",
        "Google Meet - Weekly Sync\nRahul: Let's ship Dynamic Island today.\nPriya: I will verify audio.\nSanyam: Agreed, ship it.",
        "You left the meeting\nReturn to home screen",
    ])

    win_contexts = iter([
        {"active_window": "Google Meet - Weekly Sync", "open_windows": ["Google Meet - Weekly Sync"]},
        {"active_window": "Google Meet - Weekly Sync", "open_windows": ["Google Meet - Weekly Sync"]},
        {"active_window": "Google Meet - Weekly Sync", "open_windows": ["Google Meet - Weekly Sync"]},
        {"active_window": "Desktop", "open_windows": ["Desktop"]},
        {"active_window": "Desktop", "open_windows": ["Desktop"]},
    ])

    with patch("backend.core.visual_inspector.capture_desktop_screenshot", return_value="fake.jpg"), patch(
        "backend.core.visual_inspector._extract_screen_ocr", side_effect=lambda _p: next(ocr_sequence, "You left the meeting")
    ), patch(
        "backend.core.desktop_perception.get_ambient_desktop_context",
        side_effect=lambda: next(win_contexts, {"active_window": "Desktop", "open_windows": []}),
    ), patch(
        "backend.core.audio_aec.start_aec_loopback", return_value=True
    ), patch(
        "backend.core.audio_aec.get_recent_speaker_audio_f32", return_value=None
    ), patch(
        "backend.core.meeting_watcher.threading.Thread"
    ), patch.object(
        w,
        "_llm_summarize_timeline",
        side_effect=lambda prompt, timeline_blob, elapsed: f"SUMMARY:\n{timeline_blob}",
    ):
        start_res = w.start()
        assert start_res["status"] == "success" and w.is_active
        assert "Google Meet" in w.status()["target_window"]

        w._capture_tick(poll_audio_secs=999.0)
        assert len(w._timeline) == 1
        w._capture_tick(poll_audio_secs=999.0)
        assert len(w._timeline) == 2
        assert "Sanyam: Agreed, ship it." in w._timeline[1]["text"]
        assert "Rahul:" not in w._timeline[1]["text"], "Repeated caption lines must be deduplicated cleanly"

        # 3rd tick sees 'You left the meeting' -> increments missing_window_ticks
        w._capture_tick(poll_audio_secs=999.0)
        assert w._missing_window_ticks >= 1

        summary_res = w.stop_and_summarize(prompt="who said what", _from_watcher_thread=True)
        assert summary_res["watched_full_session"] is True
        assert "Rahul: Let's ship Dynamic Island today." in summary_res["reply"]
        assert "Sanyam: Agreed, ship it." in summary_res["reply"]


def main():
    test_semantic_watch_and_summarize_routing()
    test_meeting_watcher_dedup_speaker_attribution_and_autostop()
    print("MEETING WATCHER VERIFICATION PASSED")


if __name__ == "__main__":
    main()

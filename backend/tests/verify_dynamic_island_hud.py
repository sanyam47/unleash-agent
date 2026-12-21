"""Cross-platform verification for Dynamic Island HUD renderer, hit-box geometry, and IslandChatDrawer routing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.dynamic_island_renderer import DynamicIslandRenderer
from backend.core.gyro_sphere_renderer import SphereVisualState
from backend.scripts.island_chat_drawer import DOC_PHOTO_EXTS, MEDIA_EXTS, IslandChatDrawer


def _bright_white_pixel_count(img: Image.Image) -> int:
    arr = np.asarray(img)
    return int(((arr[:, :, 0] > 210) & (arr[:, :, 1] > 210) & (arr[:, :, 2] > 210) & (arr[:, :, 3] > 200)).sum())


def test_dynamic_island_renderer_states():
    renderer = DynamicIslandRenderer(width=220, height=58)

    warm_st = SphereVisualState(mode="WARMING_UP", mic_active=False)
    warm_img = renderer.render_frame(warm_st, dt=1 / 30.0)
    assert _bright_white_pixel_count(warm_img) > 10, "Expected `- -` warming-up eyes"

    idle_st = SphereVisualState(mode="IDLE", mic_active=False)
    idle_img = renderer.render_frame(idle_st, dt=1 / 30.0)
    assert idle_img.size == (220, 58)
    assert idle_img.mode == "RGBA"
    idle_white = _bright_white_pixel_count(idle_img)
    assert idle_white > 10, f"Expected sleeping white eye arcs in IDLE, got {idle_white}"

    listen_st = SphereVisualState(mode="LISTENING", mic_active=True, mic_energy=0.65)
    listen_img = renderer.render_frame(listen_st, dt=1 / 30.0)
    listen_white = _bright_white_pixel_count(listen_img)
    assert listen_white > idle_white, "Listening open eyes should show more white eye pixels than sleeping arcs"

    speak_st = SphereVisualState(mode="SPEAKING", mic_active=True, speech_energy=0.85)
    speak_img = renderer.render_frame(speak_st, dt=1 / 30.0)
    assert _bright_white_pixel_count(speak_img) > 15

    think_st = SphereVisualState(mode="THINKING", mic_active=False, active_tasks_count=1)
    think_img = renderer.render_frame(think_st, dt=1 / 30.0)
    assert _bright_white_pixel_count(think_img) > idle_white

    renderer.trigger_drop_flash()
    drop_img = renderer.render_frame(idle_st, dt=1 / 30.0)
    bounds = renderer.get_pill_bounds_px(idle_st)
    assert len(bounds) == 4 and bounds[0] < bounds[2] <= 220 and bounds[1] < bounds[3] <= 58

    # Ensure different states look visually distinct (WARMING_UP vs IDLE vs LISTENING vs SPEAKING)
    diff_idle_speak = float(np.abs(np.asarray(idle_img, dtype=np.int16) - np.asarray(speak_img, dtype=np.int16)).mean())
    diff_warm_listen = float(np.abs(np.asarray(warm_img, dtype=np.int16) - np.asarray(listen_img, dtype=np.int16)).mean())
    assert diff_idle_speak > 1.0, f"IDLE vs SPEAKING frames too similar: {diff_idle_speak}"
    assert diff_warm_listen > 1.0, f"WARMING_UP vs LISTENING frames too similar: {diff_warm_listen}"

    return {"warm": warm_img, "idle": idle_img, "listening": listen_img, "thinking": think_img, "speaking": speak_img, "drop": drop_img}


def test_island_chat_drawer_silent_and_drop_routing():
    captured_payloads = []
    captured_uploads = []

    class _FakeResp:
        def __init__(self, body: dict):
            self._data = json.dumps(body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._data

    def _fake_urlopen(req, timeout=30.0):
        raw = req.data.decode("utf-8") if req.data else "{}"
        url = req.full_url
        if url.endswith("/api/chat/send"):
            captured_payloads.append(json.loads(raw))
            return _FakeResp({"reply": "Silent summary complete."})
        return _FakeResp({"status": "ok"})

    def _fake_upload(url: str, field_name: str, file_path: Path, timeout: float = 35.0):
        captured_uploads.append((url, field_name, file_path.name))
        return {"added_chunks": 4}

    drawer = IslandChatDrawer.__new__(IslandChatDrawer)
    drawer.backend_url = "http://127.0.0.1:8001"
    drawer._q = __import__("queue").Queue()
    drawer._visible = False
    drawer._anchor = (500, 4)
    drawer._attached_file = None
    drawer._has_ingested_docs = False
    drawer._messages = []
    drawer._display_count = 0
    drawer._busy = False
    drawer._thinking = False
    drawer._mic_active = False
    drawer._mode = "IDLE"
    drawer.on_expand_change = None

    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = Path(tmpdir) / "meeting_notes.txt"
        doc_path.write_text("Action item 1: ship Dynamic Island.", encoding="utf-8")
        photo_path = Path(tmpdir) / "snap.png"
        Image.new("RGBA", (32, 32), (80, 140, 240, 255)).save(photo_path)
        vid_path = Path(tmpdir) / "clip.mp4"
        vid_path.write_bytes(b"fake-mp4")

        assert ".txt" in DOC_PHOTO_EXTS and ".mp4" in MEDIA_EXTS

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen), patch(
            "backend.scripts.island_chat_drawer._multipart_upload", side_effect=_fake_upload
        ):
            drawer._process_drops_worker([str(doc_path)])
            assert len(captured_uploads) == 1
            assert captured_uploads[0][2] == "meeting_notes.txt"
            assert drawer._attached_file is None

            drawer._process_drops_worker([str(photo_path)])
            assert len(captured_uploads) == 2
            assert drawer._attached_file == str(photo_path), "Dropped photo should stay attached for silent visual questions"

            drawer._process_drops_worker([str(vid_path)])
            assert drawer._attached_file == str(vid_path)

            events = []
            while not drawer._q.empty():
                events.append(drawer._q.get_nowait())
            assert any(k == "drop_preview" and v.get("kind") == "photo" for k, v in events)

            drawer._send_prompt_worker("trim first 10 seconds")
            assert len(captured_payloads) == 1
            sent = captured_payloads[0]
            assert sent["speak_reply"] is False, "Typed drawer prompt MUST reply silently without TTS!"
            assert sent["is_voice"] is False
            assert sent["use_vector_kv"] is True
            assert sent["memory_mode"] == "hybrid"
            assert str(vid_path) in sent["messages"][-1]["content"]


def test_hud_style_switch_and_hit_rect():
    from backend.scripts.unleash_desktop_hud import rgba_to_premultiplied_bgra

    img = Image.new("RGBA", (220, 58), (0, 0, 0, 0))
    bgra = rgba_to_premultiplied_bgra(img, hit_rect=(30, 8, 190, 48))
    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(58, 220, 4)
    # Alpha inside hit_rect should be raised to >=1 for reliable mouse capture
    assert int(arr[20, 110, 3]) >= 1
    assert int(arr[0, 0, 3]) == 0


def test_voice_activity_triggers_listening_animation():
    """Verify ambient mic_energy in IDLE does NOT falsely trigger LISTENING, while duplex_state=LISTENING does."""
    from unittest.mock import patch
    from backend.scripts.unleash_desktop_hud import BackendBridge

    bridge = BackendBridge.__new__(BackendBridge)
    bridge.base_url = "http://127.0.0.1:8001"
    bridge._state_lock = __import__("threading").Lock()
    bridge._visual_state = SphereVisualState(mode="IDLE")
    bridge._server_online = True
    bridge._last_poll = 0.0
    bridge._init_t = 0.0
    bridge._poll_in_flight = False
    bridge._optimistic_mic_until = 0.0
    bridge._voice_activity_until = 0.0
    bridge._standalone_listener_active = False
    bridge._standalone_booting = False
    bridge._quitting = False

    with patch.object(
        bridge,
        "_http_json",
        return_value={"mic_active": True, "is_listening": True, "duplex_state": "IDLE", "mic_energy": 0.12},
    ):
        st = bridge.poll_once()
        assert st.mode == "IDLE", f"Ambient mic_energy in IDLE must stay IDLE, got {st.mode}"

    with patch.object(
        bridge,
        "_http_json",
        return_value={"mic_active": True, "is_listening": True, "duplex_state": "LISTENING", "mic_energy": 0.12},
    ):
        st = bridge.poll_once()
        assert st.mode == "LISTENING", f"Expected duplex_state=LISTENING to trigger LISTENING, got {st.mode}"


def test_live_win32_style_switch_ipc():
    """Starts the Win32 HUD in isolated IPC port mode, switches Sphere <-> Dynamic Island via IPC, and quits cleanly."""
    if sys.platform != "win32":
        return
    import socket
    import subprocess
    import time

    # Pick a free localhost port so we never collide with a running HUD
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        ipc_port = int(s.getsockname()[1])

    from backend.scripts.unleash_desktop_hud import load_hud_prefs, save_hud_prefs
    orig_style = load_hud_prefs().get("hud_style", "sphere")

    env = dict(os.environ)
    env["UNLEASH_HUD_IPC_PORT"] = str(ipc_port)
    env["UNLEASH_HUD_MUTEX_NAME"] = f"Local\\UnleashTestHUD_{ipc_port}"
    env["UNLEASH_HUD_WINDOW_CLASS"] = f"UnleashTestHUDWnd_{ipc_port}"
    env["UNLEASH_HUD_NO_STANDALONE_MIC"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "backend/scripts/unleash_desktop_hud.py", "--visible"],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # Wait up to 8s for IPC port
        ready = False
        for _ in range(40):
            try:
                with socket.create_connection(("127.0.0.1", ipc_port), timeout=0.4) as c:
                    c.sendall(b"STATUS")
                    data = json.loads(c.recv(512).decode("utf-8"))
                    if data.get("running"):
                        ready = True
                        break
            except Exception:
                time.sleep(0.2)
        assert ready, "Live HUD IPC server did not become ready in time"

        def _ipc(cmd: str) -> dict:
            with socket.create_connection(("127.0.0.1", ipc_port), timeout=1.5) as c:
                c.sendall(cmd.encode("utf-8"))
                return json.loads(c.recv(512).decode("utf-8"))

        r1 = _ipc("STYLE ISLAND")
        assert r1.get("style") == "island", f"Expected island style, got {r1}"
        time.sleep(0.35)
        r2 = _ipc("STATUS")
        assert r2.get("style") == "island" and r2.get("visible") is True, f"STATUS after STYLE ISLAND: {r2}"

        r3 = _ipc("STYLE SPHERE")
        assert r3.get("style") == "sphere", f"Expected sphere style, got {r3}"
        time.sleep(0.35)
        r4 = _ipc("STATUS")
        assert r4.get("style") == "sphere", f"STATUS after STYLE SPHERE: {r4}"

        r5 = _ipc("QUIT")
        assert r5.get("running") is False
        rc = proc.wait(timeout=8)
        assert rc == 0, f"HUD exited with non-zero code {rc}"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        save_hud_prefs({"hud_style": orig_style})


def main():
    frames = test_dynamic_island_renderer_states()
    test_island_chat_drawer_silent_and_drop_routing()
    test_hud_style_switch_and_hit_rect()
    test_voice_activity_triggers_listening_animation()
    test_live_win32_style_switch_ipc()

    out_dir = Path(os.getenv("ISLAND_PREVIEW_DIR", "")).expanduser() if os.getenv("ISLAND_PREVIEW_DIR") else None
    if out_dir and out_dir.exists():
        grid = Image.new("RGBA", (220 * 2 + 12, 58 * 3 + 16), (26, 30, 38, 255))
        grid.paste(frames["warm"], (4, 4), frames["warm"])
        grid.paste(frames["idle"], (220 + 8, 4), frames["idle"])
        grid.paste(frames["listening"], (4, 58 + 8), frames["listening"])
        grid.paste(frames["thinking"], (220 + 8, 58 + 8), frames["thinking"])
        grid.paste(frames["speaking"], (4, 58 * 2 + 12), frames["speaking"])
        grid.save(out_dir / "dynamic_island_states_preview.png")

    print("DYNAMIC ISLAND HUD VERIFICATION PASSED")


if __name__ == "__main__":
    main()

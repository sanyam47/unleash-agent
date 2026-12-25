"""
Verification suite for Unleash Fast OS Layer:
  1. Self-Healing UIA Hot Cache (hit, title drift, window resize/move, window close, TTL expiry, bounds check).
  2. execute_self_healing_gui_action uses uia_hot_cache without re-walking the UIA tree on hits.
  3. Silent Browser CDP Pilot (DOM read, click, type, navigate, cursor_moved=False, fast fail-soft fallback).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import gui_pilot as gp
from backend.core import cdp_pilot as cp


def test_uia_hot_cache_self_healing() -> None:
    gp.clear_uia_hot_cache()
    with gp._UI_HOT_CACHE_LOCK:
        gp._UI_HOT_CACHE_STATS.update({"hits": 0, "misses": 0, "evictions": 0, "heals": 0})

    hwnd = 424242
    rect_orig = (100, 100, 900, 700)
    meta_ok = {"hwnd": hwnd, "title": "WhatsApp", "rect": rect_orig}

    # 1. Miss on empty cache
    with patch.object(gp, "_get_live_window_meta", return_value=meta_ok):
        assert gp._lookup_uia_hot_cache(hwnd, "Send") is None

    # 2. Store & hit
    gp._store_uia_hot_cache(hwnd, "WhatsApp", "Send", {"name": "Send", "type": "button", "x": 500, "y": 400}, window_rect=rect_orig)
    with patch.object(gp, "_get_live_window_meta", return_value=meta_ok):
        hit = gp._lookup_uia_hot_cache(hwnd, "send")
        assert hit is not None and hit["x"] == 500 and hit["y"] == 400
        assert gp.get_uia_cache_stats()["hits"] == 1

    # 3. Title changed -> self-heal eviction
    with patch.object(gp, "_get_live_window_meta", return_value={"hwnd": hwnd, "title": "WhatsApp - Settings", "rect": rect_orig}):
        assert gp._lookup_uia_hot_cache(hwnd, "Send") is None
        assert gp.get_uia_cache_stats()["size"] == 0

    # 4. Window moved/resized -> self-heal eviction (prevents wrong clicks!)
    gp._store_uia_hot_cache(hwnd, "WhatsApp", "Send", {"name": "Send", "type": "button", "x": 500, "y": 400}, window_rect=rect_orig)
    with patch.object(gp, "_get_live_window_meta", return_value={"hwnd": hwnd, "title": "WhatsApp", "rect": (140, 100, 940, 700)}):
        assert gp._lookup_uia_hot_cache(hwnd, "Send") is None
        assert gp.get_uia_cache_stats()["size"] == 0

    # 5. Window closed -> self-heal eviction
    gp._store_uia_hot_cache(hwnd, "WhatsApp", "Send", {"name": "Send", "type": "button", "x": 500, "y": 400}, window_rect=rect_orig)
    with patch.object(gp, "_get_live_window_meta", return_value=None):
        assert gp._lookup_uia_hot_cache(hwnd, "Send") is None
        assert gp.get_uia_cache_stats()["size"] == 0

    # 6. TTL expiry -> eviction
    gp._store_uia_hot_cache(hwnd, "WhatsApp", "Send", {"name": "Send", "type": "button", "x": 500, "y": 400}, window_rect=rect_orig)
    with gp._UI_HOT_CACHE_LOCK:
        gp._UI_HOT_CACHE[(hwnd, gp._norm_ui_key("Send"))]["cached_at"] = time.monotonic() - 999.0
    with patch.object(gp, "_get_live_window_meta", return_value=meta_ok):
        assert gp._lookup_uia_hot_cache(hwnd, "Send") is None

    # 7. execute_self_healing_gui_action skips pre-action UIA tree walk on hot cache hit
    gp._store_uia_hot_cache(hwnd, "WhatsApp", "Send", {"name": "Send", "type": "button", "x": 500, "y": 400}, window_rect=rect_orig)
    snap_calls = []

    def fake_snap(*args, **kwargs):
        snap_calls.append(1)
        # Simulate UI state changing after the button click succeeded
        return {"hwnd": hwnd, "window_title": "WhatsApp - Sent", "process": "WhatsApp.exe", "dialogs": [], "elements": [{"name": "Sent", "x": 500, "y": 400}]}

    with patch.object(gp, "_get_foreground_hwnd", return_value=hwnd), \
         patch.object(gp, "_get_live_window_meta", return_value=meta_ok), \
         patch.object(gp, "get_ui_state_snapshot", side_effect=fake_snap), \
         patch.object(gp, "desktop_click", return_value={"success": True}):
        out = gp.execute_self_healing_gui_action(action="click_target", target="Send")
        assert out["status"] == "success"
        assert out["strategy"] == "uia_hot_cache"
        # Only the post-action snapshot ran (pre-action tree walk was skipped!)
        assert len(snap_calls) == 1, f"Expected 1 post-action snapshot, got {len(snap_calls)}"

    gp.clear_uia_hot_cache()
    print("[OK] Self-healing UIA Hot Cache verified")


def test_cdp_pilot_silent_browser() -> None:
    # 1. Fail-soft fast check on unused port (never hangs or throws)
    t0 = time.monotonic()
    st = cp.cdp_status(port=19229)
    assert st["available"] is False and st["tab_count"] == 0
    assert (time.monotonic() - t0) < 2.5

    fake_tabs = [{"id": "1", "title": "YouTube", "url": "https://www.youtube.com/", "ws_url": "ws://127.0.0.1:9222/devtools/page/1"}]

    with patch.object(cp, "discover_cdp_targets", return_value=fake_tabs):
        # 2. DOM read
        with patch.object(cp, "_eval_js", return_value={"status": "success", "value": {"title": "YouTube", "url": "https://www.youtube.com/", "text": "Home", "elements": [{"tag": "button", "label": "Search"}]}}):
            dom = cp.cdp_read_dom()
            assert dom["status"] == "success" and dom["engine"] == "cdp" and dom["title"] == "YouTube"

        # 3. Silent click (zero cursor movement)
        with patch.object(cp, "_eval_js", return_value={"status": "success", "value": {"clicked": True, "matched": "subscribe", "tag": "button"}}):
            ck = cp.cdp_click_element("Subscribe")
            assert ck["status"] == "success" and ck["cursor_moved"] is False and ck["matched"] == "subscribe"

        # 4. Silent type + enter (zero cursor movement)
        with patch.object(cp, "_eval_js", return_value={"status": "success", "value": {"typed": True, "matched": "search"}}):
            tp = cp.try_cdp_ui_interact("type_target", target="Search", text="lofi beats", press_enter=True)
            assert tp is not None and tp["status"] == "success" and tp["cursor_moved"] is False

        # 5. Navigate
        with patch.object(cp, "_send_cdp_command", return_value={"status": "success", "result": {"frameId": "1"}}):
            nav = cp.cdp_navigate("https://github.com")
            assert nav["status"] == "success" and nav["cursor_moved"] is False

        # 6. Miss falls back cleanly (returns None so UIA takes over)
        with patch.object(cp, "_eval_js", return_value={"status": "success", "value": {"clicked": False, "reason": "not_found"}}):
            assert cp.try_cdp_ui_interact("click_target", target="Nonexistent Button") is None

    print("[OK] Silent CDP browser pilot verified")


def test_native_cpp_helper() -> None:
    from backend.core import native_uia_bridge as nb
    if not nb.native_helper_available():
        print("[SKIP] Native C++ helper binary not compiled on this runner")
        return
    ping = nb.native_ping()
    assert ping["available"] is True and ping["engine"] == "native_cpp", ping
    fg = nb.native_foreground_window()
    assert isinstance(fg, dict) and "hwnd" in fg and "title" in fg
    wins = nb.native_list_windows()
    assert isinstance(wins, list)
    print(f"[OK] Native C++ helper verified (ping={ping['latency_ms']}ms, windows={len(wins)})")


def test_com_sta_worker() -> None:
    import threading
    import types
    from unittest.mock import MagicMock
    from backend.core import com_worker as cw

    worker = cw.COMSTAWorker.get_instance()
    tid = worker.run_in_sta(lambda: threading.current_thread().name)
    assert tid == "UnleashCOMSTA", f"Expected UnleashCOMSTA thread, got {tid}"

    fake_app = MagicMock()
    fake_app.Visible = True
    fake_client = types.ModuleType("win32com.client")
    fake_client.GetActiveObject = MagicMock(return_value=fake_app)
    fake_win32com = types.ModuleType("win32com")
    fake_win32com.client = fake_client
    with patch.dict(sys.modules, {"win32com": fake_win32com, "win32com.client": fake_client}):
        a1 = worker.get_warm_app("Fake.TestApp", attach_only=True)
        a2 = worker.get_warm_app("Fake.TestApp", attach_only=True)
        assert a1 is a2 and fake_client.GetActiveObject.call_count == 1
        assert worker.status()["cache_hits"] >= 1
    assert worker.release_app("Fake.TestApp") is True
    print("[OK] Persistent warm COM STA worker verified")


def test_shm_zero_disk_capture() -> None:
    from PIL import Image
    from backend.core import shm_capture as sc

    sc.cleanup_shm()
    img1 = Image.new("RGB", (160, 90), (20, 30, 40))
    img2 = Image.new("RGB", (160, 90), (240, 10, 10))
    frames = iter([img1, img1, img2])
    with patch("PIL.ImageGrab.grab", side_effect=lambda bbox=None: next(frames)):
        f1 = sc.capture_frame_to_shm()
        assert f1["status"] == "success" and f1["zero_disk"] is True and f1["seq"] == 1
        f2 = sc.capture_frame_to_shm()
        assert f2["visual_delta_pct"] == 0.0, f"Expected 0.0% delta on identical frame, got {f2['visual_delta_pct']}"
        f3 = sc.capture_frame_to_shm()
        assert f3["visual_delta_pct"] > 50.0, f"Expected high delta on changed frame, got {f3['visual_delta_pct']}"
        jpg = sc.read_shm_frame_jpeg(max_width=120, quality=70, capture_new=False)
        assert jpg[:2] == b"\xff\xd8" and len(jpg) > 100
    sc.cleanup_shm()
    assert sc.shm_capture_status()["active"] is False
    print("[OK] Zero-disk RAM Shared-Memory screen capture verified")


if __name__ == "__main__":
    test_uia_hot_cache_self_healing()
    test_cdp_pilot_silent_browser()
    test_native_cpp_helper()
    test_com_sta_worker()
    test_shm_zero_disk_capture()
    print("ALL FAST OS LAYER CHECKS PASSED")

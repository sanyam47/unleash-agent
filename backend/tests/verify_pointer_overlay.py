"""
Verification suite for On-Demand Click-Through Screen Pointer Overlay (Milestone A):
  1. Pure Pillow RGBA rendering (alpha fade, bounding box, tooltip, edge clamping).
  2. Semantic UIA target lookup (`T.A.V Family` <-> `tav family`) and honest `not_found`.
  3. Executive `action='point_to_target'` dispatch (never clicks or lies when missing).
  4. FastAPI `/api/daemon/pointer/{status,locate,dismiss}` endpoints.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import pointer_overlay as po
from backend.core import unleash_executive as je


def test_render_pointer_overlay() -> None:
    img_full = po.render_pointer_overlay_image(
        440, 320, 220, 160, label="Don't save", alpha_scale=1.0, box_rect=(180, 140, 260, 180)
    )
    assert img_full.size == (440, 320) and img_full.mode == "RGBA"
    arr_full = np.array(img_full)
    assert arr_full[:, :, 3].max() > 200, "Expected opaque glowing arrow/tooltip pixels"

    img_zero = po.render_pointer_overlay_image(440, 320, 220, 160, label="Fade", alpha_scale=0.0)
    assert np.array(img_zero)[:, :, 3].max() == 0, "Expected fully transparent image at alpha_scale=0"

    # Edge-of-screen target must clamp safely without crashing
    img_edge = po.render_pointer_overlay_image(440, 320, 5, 5, label="Corner Button", alpha_scale=1.0)
    assert img_edge.size == (440, 320)
    print("[OK] Screen Pointer Overlay RGBA renderer verified")


def test_locate_and_point_ui_target() -> None:
    fake_snap = {
        "window_title": "WhatsApp",
        "elements": [
            {"type": "ListItem", "name": "T.A.V Family 💕", "x": 200, "y": 300, "left": 80, "top": 280, "right": 320, "bottom": 320, "is_enabled": True},
        ],
    }
    with patch("backend.core.gui_pilot.get_ui_state_snapshot", return_value=fake_snap), \
         patch.object(po, "show_screen_pointer", return_value={"status": "showing"}) as mock_show:
        res = po.locate_and_point_ui_target("tav family", label="T.A.V Family")
        assert res["status"] == "found", res
        assert res["x"] == 200 and res["y"] == 300
        assert mock_show.call_count == 1
        assert mock_show.call_args.kwargs["box_rect"] == (80, 280, 320, 320)

        missing = po.locate_and_point_ui_target("nonexistent unicorn button")
        assert missing["status"] == "not_found", missing
        assert mock_show.call_count == 1  # Never points on missing target!
    print("[OK] UIA locate_and_point_ui_target verified")


def test_executive_point_to_target_dispatch() -> None:
    with patch.object(po, "locate_and_point_ui_target", return_value={"status": "found", "matched_name": "Save", "x": 100, "y": 200}):
        res = je._execute_parsed_executive_action(
            {"action": "point_to_target", "target": "Save", "reply": "Pointing at Save."},
            "where is save",
            "mock:8b",
            "http://127.0.0.1:11434",
            {},
        )
        assert res is not None and res["status"] == "success" and res["action"] == "point_to_target", res

    with patch.object(po, "locate_and_point_ui_target", return_value={"status": "not_found", "target": "Missing"}):
        res_miss = je._execute_parsed_executive_action(
            {"action": "point_to_target", "target": "Missing", "reply": "Should not lie."},
            "where is missing",
            "mock:8b",
            "http://127.0.0.1:11434",
            {},
        )
        assert res_miss is not None and res_miss["status"] == "error" and "couldn't find" in res_miss["reply"].lower(), res_miss
    assert "point_to_target" in je._EXECUTIVE_RESPONSE_JSON_SCHEMA["properties"]["action"]["enum"]
    assert "ui_interact" in je._EXECUTIVE_RESPONSE_JSON_SCHEMA["properties"]["action"]["enum"]
    assert "os_loop" in je._EXECUTIVE_RESPONSE_JSON_SCHEMA["properties"]["action"]["enum"]
    print("[OK] Executive point_to_target dispatch & JSON schema enum verified")


def test_fastapi_pointer_endpoints() -> None:
    from fastapi.testclient import TestClient
    from backend.api.main import app

    client = TestClient(app)
    r_st = client.get("/api/daemon/pointer/status")
    assert r_st.status_code == 200 and r_st.json()["status"] == "success"

    r_dis = client.post("/api/daemon/pointer/dismiss")
    assert r_dis.status_code == 200 and r_dis.json()["status"] == "dismissed"

    with patch("backend.core.pointer_overlay.locate_and_point_ui_target", return_value={"status": "not_found", "target": "X"}):
        r_loc = client.post("/api/daemon/pointer/locate", json={"target": "X"})
        assert r_loc.status_code == 200 and r_loc.json()["status"] == "not_found"
    print("[OK] FastAPI pointer endpoints verified")


if __name__ == "__main__":
    test_render_pointer_overlay()
    test_locate_and_point_ui_target()
    test_executive_point_to_target_dispatch()
    test_fastapi_pointer_endpoints()
    print("ALL POINTER OVERLAY CHECKS PASSED")

"""Verification suite for Hand Gesture OS Control, Fast-Path Voice, API, & Dynamic Island HUD."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.gesture_pilot import (
    GestureStateEngine,
    OneEuroFilter,
    extract_hand_features,
    normalize_landmarks,
)
from backend.core.gyro_sphere_renderer import SphereVisualState
from backend.core.dynamic_island_renderer import DynamicIslandRenderer
from backend.api.main import app


def make_hand(
    palm_x: float = 0.50,
    palm_y: float = 0.55,
    scale: float = 0.14,
    index_up: bool = True,
    middle_up: bool = False,
    ring_up: bool = False,
    pinky_up: bool = False,
    pinch: bool = False,
    pinch_ratio_target: float = 0.18,
    index_dip: float = 0.0,
):
    """Generates a anatomically consistent 21-landmark synthetic hand for deterministic testing."""
    pts = [(palm_x, palm_y, 0.0) for _ in range(21)]
    wrist = (palm_x, palm_y + 1.0 * scale, 0.0)
    pts[0] = wrist

    # Thumb
    pts[1] = (palm_x - 0.35 * scale, palm_y + 0.7 * scale, 0.0)
    pts[2] = (palm_x - 0.58 * scale, palm_y + 0.35 * scale, 0.0)
    pts[3] = (palm_x - 0.72 * scale, palm_y + 0.05 * scale, 0.0)
    pts[4] = (palm_x - 0.85 * scale, palm_y - 0.18 * scale, 0.0)

    # Index finger (5..8)
    idx_mcp = (palm_x - 0.25 * scale, palm_y + 0.05 * scale, 0.0)
    pts[5] = idx_mcp
    if index_up:
        pts[6] = (idx_mcp[0], idx_mcp[1] - 0.45 * scale, 0.0)
        pts[7] = (idx_mcp[0], idx_mcp[1] - 0.78 * scale + index_dip * 0.55 * scale, 0.0)
        pts[8] = (idx_mcp[0], idx_mcp[1] - 1.12 * scale + index_dip * 1.15 * scale, 0.0)
    else:
        pts[6] = (idx_mcp[0], idx_mcp[1] - 0.30 * scale, 0.0)
        pts[7] = (idx_mcp[0], idx_mcp[1] + 0.05 * scale, 0.0)
        pts[8] = (idx_mcp[0], idx_mcp[1] + 0.25 * scale, 0.0)

    if pinch:
        # Place thumb tip cleanly at `pinch_ratio_target * palm_size` from index tip
        pts[4] = (pts[8][0] - pinch_ratio_target * scale, pts[8][1], 0.0)

    # Middle finger (9..12)
    mid_mcp = (palm_x, palm_y, 0.0)
    pts[9] = mid_mcp
    if middle_up:
        pts[10] = (mid_mcp[0], mid_mcp[1] - 0.50 * scale, 0.0)
        pts[11] = (mid_mcp[0], mid_mcp[1] - 0.85 * scale, 0.0)
        pts[12] = (mid_mcp[0], mid_mcp[1] - 1.20 * scale, 0.0)
    else:
        pts[10] = (mid_mcp[0], mid_mcp[1] - 0.30 * scale, 0.0)
        pts[11] = (mid_mcp[0], mid_mcp[1] + 0.05 * scale, 0.0)
        pts[12] = (mid_mcp[0], mid_mcp[1] + 0.25 * scale, 0.0)

    # Ring finger (13..16)
    ring_mcp = (palm_x + 0.22 * scale, palm_y + 0.05 * scale, 0.0)
    pts[13] = ring_mcp
    if ring_up:
        pts[14] = (ring_mcp[0], ring_mcp[1] - 0.45 * scale, 0.0)
        pts[15] = (ring_mcp[0], ring_mcp[1] - 0.78 * scale, 0.0)
        pts[16] = (ring_mcp[0], ring_mcp[1] - 1.08 * scale, 0.0)
    else:
        pts[14] = (ring_mcp[0], ring_mcp[1] - 0.28 * scale, 0.0)
        pts[15] = (ring_mcp[0], ring_mcp[1] + 0.05 * scale, 0.0)
        pts[16] = (ring_mcp[0], ring_mcp[1] + 0.22 * scale, 0.0)

    # Pinky finger (17..20)
    pinky_mcp = (palm_x + 0.42 * scale, palm_y + 0.14 * scale, 0.0)
    pts[17] = pinky_mcp
    if pinky_up:
        pts[18] = (pinky_mcp[0], pinky_mcp[1] - 0.38 * scale, 0.0)
        pts[19] = (pinky_mcp[0], pinky_mcp[1] - 0.65 * scale, 0.0)
        pts[20] = (pinky_mcp[0], pinky_mcp[1] - 0.90 * scale, 0.0)
    else:
        pts[18] = (pinky_mcp[0], pinky_mcp[1] - 0.22 * scale, 0.0)
        pts[19] = (pinky_mcp[0], pinky_mcp[1] + 0.05 * scale, 0.0)
        pts[20] = (pinky_mcp[0], pinky_mcp[1] + 0.20 * scale, 0.0)

    return pts


class TestGesturePilot(unittest.TestCase):
    def test_one_euro_smooths_jitter(self):
        f = OneEuroFilter(min_cutoff=1.2, beta=0.05)
        vals = [f.filter(500.0 + (4.0 if i % 2 == 0 else -4.0), t=i * 0.033) for i in range(15)]
        # Output oscillation should be noticeably tighter than +/-4.0 input noise
        self.assertLess(abs(vals[-1] - vals[-2]), 3.0)

    def test_index_move_single_click_and_double_click(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 1.0
        # Stabilize baseline pointing
        for _ in range(5):
            act = eng.step([make_hand(0.45, 0.50, index_up=True)], t=t)
            t += 0.033
        self.assertEqual(act.state, "MOVE")
        self.assertIsNotNone(act.move_to)
        pre_tap_pos = act.move_to

        # Tap #1: slight dip onset + full dip downward, then snap back up -> cursor must stay pinned to pre_tap_pos
        eng.step([make_hand(0.45, 0.505, index_up=True, index_dip=0.22)], t=t)
        t += 0.03
        eng.step([make_hand(0.45, 0.51, index_up=True, index_dip=0.65)], t=t)
        t += 0.05
        click1 = eng.step([make_hand(0.45, 0.50, index_up=True, index_dip=0.0)], t=t)
        self.assertEqual(click1.state, "CLICK")
        self.assertEqual(click1.click, pre_tap_pos)

        # Tap #2 within double-click window (< 0.48s) -> DBL_CLICK at exact same pixel
        t += 0.08
        eng.step([make_hand(0.45, 0.505, index_up=True, index_dip=0.22)], t=t)
        t += 0.03
        eng.step([make_hand(0.45, 0.51, index_up=True, index_dip=0.65)], t=t)
        t += 0.05
        click2 = eng.step([make_hand(0.45, 0.50, index_up=True, index_dip=0.0)], t=t)
        self.assertEqual(click2.state, "DBL_CLICK")
        self.assertEqual(click2.click, pre_tap_pos)

    def test_finger_tilt_steers_cursor_without_moving_whole_hand(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        base = make_hand(0.50, 0.55, index_up=True)
        # Keep palm/knuckle fixed at 0.50; point index tip slightly left then right (screen X flips via mirror)
        tilt_left = [tuple(p) for p in base]
        tilt_left[8] = (tilt_left[8][0] - 0.10, tilt_left[8][1], 0.0)
        tilt_right = [tuple(p) for p in base]
        tilt_right[8] = (tilt_right[8][0] + 0.10, tilt_right[8][1], 0.0)

        a_left = eng.step([tilt_left], t=1.0)
        a_right = eng.step([tilt_right], t=1.1)
        self.assertEqual(a_left.state, "MOVE")
        self.assertEqual(a_right.state, "MOVE")
        self.assertGreater(abs(a_left.move_to[0] - a_right.move_to[0]), 250)

    def test_pinch_drag_and_drop_zero_jump_and_hysteresis(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 2.0
        for _ in range(4):
            mv = eng.step([make_hand(0.55, 0.55, index_up=True)], t=t)
            t += 0.033
        start_pos = mv.move_to

        # Begin pinch (ratio 0.18 < PINCH_ON 0.30)
        p0 = eng.step([make_hand(0.55, 0.55, index_up=True, pinch=True, pinch_ratio_target=0.18)], t=t)
        self.assertIn(p0.state, ("PINCH", "DRAG"))
        # Zero-jump check on grab
        self.assertLess(abs(p0.move_to[0] - start_pos[0]), 40)
        self.assertLess(abs(p0.move_to[1] - start_pos[1]), 40)

        # Hold >= PINCH_DRAG_HOLD_SEC (0.16s) -> triggers LEFTDOWN
        t += 0.18
        drag_start = eng.step([make_hand(0.55, 0.55, index_up=True, pinch=True, pinch_ratio_target=0.18)], t=t)
        self.assertTrue(drag_start.left_down)
        self.assertEqual(drag_start.state, "DRAG")

        # Move hand while ratio fluctuates to 0.35 (inside hysteresis < 0.42) -> must NOT drop clip!
        t += 0.04
        drag_mid = eng.step([make_hand(0.35, 0.55, index_up=True, pinch=True, pinch_ratio_target=0.35)], t=t)
        self.assertEqual(drag_mid.state, "DRAG")
        self.assertFalse(drag_mid.left_up)
        self.assertGreater(drag_mid.move_to[0], start_pos[0])  # Mirrored X moved right

        # Release pinch cleanly -> LEFTUP
        t += 0.04
        drop = eng.step([make_hand(0.35, 0.55, index_up=True, pinch=False)], t=t)
        self.assertTrue(drop.left_up)

    def test_two_hand_pinch_zoom_and_scroll_and_fist(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 5.0
        # Two non-pinched pointing hands must NOT accidentally trigger desktop zoom
        open_two = eng.step([make_hand(0.35, 0.55, index_up=True, pinch=False), make_hand(0.65, 0.55, index_up=True, pinch=False)], t=t)
        self.assertEqual(open_two.zoom_notches, 0)
        self.assertNotIn(open_two.state, ("ZOOM", "ZOOM_IN", "ZOOM_OUT"))

        # Two explicitly pinched hands -> arm (2 frames) -> spread apart -> ZOOM_IN
        t += 0.04
        eng.step([make_hand(0.42, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18), make_hand(0.58, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18)], t=t)
        t += 0.04
        eng.step([make_hand(0.42, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18), make_hand(0.58, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18)], t=t)
        t += 0.05
        zoom_in = eng.step([make_hand(0.28, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18), make_hand(0.72, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18)], t=t)
        self.assertGreater(zoom_in.zoom_notches, 0)
        self.assertEqual(zoom_in.state, "ZOOM_IN")

        # Bring hands together -> ZOOM_OUT
        t += 0.05
        zoom_out = eng.step([make_hand(0.45, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18), make_hand(0.55, 0.55, index_up=False, pinch=True, pinch_ratio_target=0.18)], t=t)
        self.assertLess(zoom_out.zoom_notches, 0)
        self.assertEqual(zoom_out.state, "ZOOM_OUT")

        # Peace sign -> SCROLL
        t += 0.1
        eng.step([make_hand(0.50, 0.55, index_up=True, middle_up=True)], t=t)
        t += 0.05
        scroll_up = eng.step([make_hand(0.50, 0.48, index_up=True, middle_up=True)], t=t)
        self.assertEqual(scroll_up.state, "SCROLL")
        self.assertGreater(scroll_up.scroll_notches, 0)

        # Fist -> PAUSED clutch
        t += 0.05
        paused = eng.step([make_hand(0.50, 0.55, index_up=False)], t=t)
        self.assertEqual(paused.state, "PAUSED")
        self.assertIsNone(paused.move_to)

        # Normalize tuple landmarks sanity check
        norm = normalize_landmarks(make_hand())
        feat = extract_hand_features(norm)
        self.assertTrue(feat.index_up)

    def test_open_hand_ignored_and_dataset_mlp_gates_cursor(self):
        from backend.core.gesture_dataset_trainer import NumpyPoseClassifier

        clf = NumpyPoseClassifier()
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 10.0

        # Moving an open palm randomly across camera MUST NOT move the cursor
        for px in (0.30, 0.50, 0.72, 0.40):
            open_h = make_hand(px, 0.50, index_up=True, middle_up=True, ring_up=True, pinky_up=True)
            cls, conf, _ = clf.predict(open_h)
            self.assertEqual(cls, "OPEN")
            act = eng.step([open_h], t=t, external_poses=[("Open_Palm", 0.90)])
            self.assertEqual(act.state, "READY")
            self.assertIsNone(act.move_to)
            t += 0.033

        # Deliberate single-index point engages MOVE seamlessly even on far-right side (0.78) of webcam
        pt0 = make_hand(0.78, 0.55, index_up=True)
        act_pt = eng.step([pt0], t=t, external_poses=[("Pointing_Up", 0.88)])
        self.assertEqual(act_pt.state, "MOVE")
        self.assertIsNotNone(act_pt.move_to)
        # Entry jump check: cursor starts smoothly where it was (center 960,540), NOT snapped to screen edge!
        self.assertEqual(act_pt.move_to, (960, 540))

        # Tilting index finger right moves cursor sharply right even at edge of webcam frame
        t += 0.05
        pt1 = [tuple(p) for p in pt0]
        pt1[8] = (pt1[8][0] - 0.08, pt1[8][1], 0.0)
        act_mv = eng.step([pt1], t=t, external_poses=[("Pointing_Up", 0.88)])
        self.assertEqual(act_mv.state, "MOVE")
        self.assertGreater(act_mv.move_to[0], 1150)

        # Slow cumulative movement back left (sub-deadband per frame) must NEVER vanish!
        start_x = act_mv.move_to[0]
        for step_i in range(1, 35):
            t += 0.033
            pt_slow = [tuple(p) for p in pt1]
            # 0.0005/frame raw tip delta is < deadband per frame, yet sums cleanly over 34 frames
            pt_slow[8] = (pt_slow[8][0] + step_i * 0.0005, pt_slow[8][1], 0.0)
            act_slow = eng.step([pt_slow], t=t, external_poses=[("Pointing_Up", 0.88)])
        self.assertGreater(start_x - act_slow.move_to[0], 120)

    def test_whole_hand_translation_ignored_and_velocity_scaling(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 12.0
        a0 = eng.step([make_hand(0.35, 0.55, index_up=True)], t=t, external_poses=[("Pointing_Up", 0.88)])
        pos0 = a0.move_to

        # Translating whole hand cleanly without tilting finger relative to MCP must barely budge cursor
        for px in (0.45, 0.58, 0.72, 0.50):
            t += 0.033
            ah = eng.step([make_hand(px, 0.50, index_up=True)], t=t, external_poses=[("Pointing_Up", 0.88)])
            self.assertEqual(ah.move_to, pos0)

        # Compare displacement speed: fast finger sweep moves farther than slow finger tilt for same total angle
        eng_slow = GestureStateEngine(screen_w=1920, screen_h=1080)
        eng_fast = GestureStateEngine(screen_w=1920, screen_h=1080)
        base = make_hand(0.50, 0.55, index_up=True)
        eng_slow.step([base], t=1.0, external_poses=[("Pointing_Up", 0.88)])
        eng_fast.step([base], t=1.0, external_poses=[("Pointing_Up", 0.88)])

        # Slow move over 12 frames (dt=0.08 -> low velocity)
        ts = 1.0
        for i in range(1, 13):
            ts += 0.08
            h = [tuple(p) for p in base]
            h[8] = (h[8][0] - 0.05 * (i / 12.0), h[8][1], 0.0)
            aslow = eng_slow.step([h], t=ts, external_poses=[("Pointing_Up", 0.88)])

        # Fast flick across same -0.05 span in 2 rapid frames (dt=0.02 -> high velocity)
        tf = 1.0
        for i in range(1, 3):
            tf += 0.02
            h = [tuple(p) for p in base]
            h[8] = (h[8][0] - 0.05 * (i / 2.0), h[8][1], 0.0)
            afast = eng_fast.step([h], t=tf, external_poses=[("Pointing_Up", 0.88)])

        self.assertGreater(afast.move_to[0] - 960, aslow.move_to[0] - 960)

    def test_single_hand_thumb_middle_zoom_in_out(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 15.0

        def make_thumb_middle_hand(span_ratio: float):
            h = make_hand(0.50, 0.55, scale=0.14, index_up=False, middle_up=True, ring_up=False, pinky_up=False)
            # Thumb tip positioned `span_ratio * scale` away from middle tip (joint 12)
            h[4] = (h[12][0] - span_ratio * 0.14, h[12][1], 0.0)
            return h

        # Start close pinch between thumb and middle (< 0.36) -> arms ZOOM over 2 frames
        z0 = eng.step([make_thumb_middle_hand(0.22)], t=t)
        self.assertEqual(z0.state, "ZOOM")
        t += 0.04
        z1 = eng.step([make_thumb_middle_hand(0.25)], t=t)
        self.assertEqual(z1.state, "ZOOM")

        # Pinch out (spread thumb and middle apart) -> ZOOM_IN
        t += 0.05
        zin = eng.step([make_thumb_middle_hand(0.85)], t=t)
        self.assertEqual(zin.state, "ZOOM_IN")
        self.assertGreater(zin.zoom_notches, 0)

        # Pinch in (bring thumb and middle closer) -> ZOOM_OUT
        t += 0.05
        zout = eng.step([make_thumb_middle_hand(0.20)], t=t)
        self.assertEqual(zout.state, "ZOOM_OUT")
        self.assertLess(zout.zoom_notches, 0)

    def test_three_finger_windows_swipes_and_scroll_hysteresis(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 20.0

        # 3-finger Swipe Up -> Win+Tab
        eng.step([make_hand(0.50, 0.60, index_up=True, middle_up=True, ring_up=True)], t=t)
        t += 0.06
        sw_up = eng.step([make_hand(0.50, 0.48, index_up=True, middle_up=True, ring_up=True)], t=t)
        self.assertEqual(sw_up.state, "SWIPE_UP")
        self.assertEqual(sw_up.hotkey, ("win", "tab"))

        # Release -> Swipe Down -> Win+D
        t += 0.8
        eng.step([make_hand(0.50, 0.50, index_up=True, middle_up=True, ring_up=True, pinky_up=True)], t=t)
        t += 0.05
        eng.step([make_hand(0.50, 0.45, index_up=True, middle_up=True, ring_up=True)], t=t)
        t += 0.06
        sw_dn = eng.step([make_hand(0.50, 0.58, index_up=True, middle_up=True, ring_up=True)], t=t)
        self.assertEqual(sw_dn.state, "SWIPE_DOWN")
        self.assertEqual(sw_dn.hotkey, ("win", "d"))

        # Release -> Swipe Right -> Alt+Tab (mirror_x=True: camera X decreases when moving hand right)
        t += 0.8
        eng.step([make_hand(0.50, 0.50, index_up=True, middle_up=True, ring_up=True, pinky_up=True)], t=t)
        t += 0.05
        eng.step([make_hand(0.55, 0.50, index_up=True, middle_up=True, ring_up=True)], t=t)
        t += 0.06
        sw_rt = eng.step([make_hand(0.42, 0.50, index_up=True, middle_up=True, ring_up=True)], t=t)
        self.assertEqual(sw_rt.state, "SWIPE_RIGHT")
        self.assertEqual(sw_rt.hotkey, ("alt", "tab"))

        # Scroll Up with Peace sign, then tiny downward bounce must NOT immediately scroll down!
        t += 0.8
        eng.step([make_hand(0.50, 0.55, index_up=True, middle_up=True)], t=t)
        t += 0.05
        sc_up = eng.step([make_hand(0.50, 0.45, index_up=True, middle_up=True)], t=t)
        self.assertEqual(sc_up.state, "SCROLL")
        self.assertGreater(sc_up.scroll_notches, 0)
        t += 0.05
        sc_bounce = eng.step([make_hand(0.50, 0.47, index_up=True, middle_up=True)], t=t)
        self.assertEqual(sc_bounce.scroll_notches, 0)

    def test_dynamic_island_renders_gesture_states(self):
        r = DynamicIslandRenderer()
        for g_st in ("READY", "DRAG", "ZOOM_IN", "PAUSED"):
            img = r.render_frame(SphereVisualState(mode="IDLE", gesture_active=True, gesture_state=g_st), dt=0.033)
            self.assertEqual(img.size, (220, 58))

    def test_api_fast_path_and_tool_dispatch_integration(self):
        client = TestClient(app)

        with patch("backend.core.gesture_pilot.start_gesture_mode", return_value={"status": "success", "active": True, "gesture_state": "READY", "message": "Gesture ON"}) as m_start, \
             patch("backend.core.gesture_pilot.stop_gesture_mode", return_value={"status": "success", "active": False, "gesture_state": "OFF", "message": "Gesture OFF"}) as m_stop, \
             patch("backend.core.gesture_pilot.get_gesture_status", return_value={"active": True, "gesture_state": "DRAG", "hands_detected": 1, "fps": 29.8}):

            r_stat = client.get("/api/daemon/gesture/status")
            self.assertEqual(r_stat.status_code, 200)
            self.assertEqual(r_stat.json()["gesture_state"], "DRAG")

            r_hud = client.get("/api/daemon/hud/state")
            self.assertEqual(r_hud.status_code, 200)
            self.assertTrue(r_hud.json()["gesture_active"])
            self.assertEqual(r_hud.json()["gesture_state"], "DRAG")

            r_on = client.post("/api/daemon/gesture/toggle", json={"active": True})
            self.assertEqual(r_on.status_code, 200)
            self.assertTrue(r_on.json()["active"])
            m_start.assert_called_once()

            r_off = client.post("/api/daemon/gesture/toggle", json={"active": False})
            self.assertEqual(r_off.status_code, 200)
            self.assertFalse(r_off.json()["active"])
            m_stop.assert_called_once()

            # Fast-path voice/chat routing check
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            fp_on = try_fast_path_os_dispatch("Unleash turn on gesture mode")
            self.assertIsNotNone(fp_on)
            self.assertEqual(fp_on["action"], "gesture_on")

            fp_off = try_fast_path_os_dispatch("Unleash stop gesture control")
            self.assertIsNotNone(fp_off)
            self.assertEqual(fp_off["action"], "gesture_off")

            # Tool dispatcher check
            from backend.core.agent_tools import dispatch_tool
            tool_res = dispatch_tool("toggle_gesture_mode", {"active": True}, {})
            self.assertTrue(tool_res["active"])

    def test_dropout_grace_and_brief_fist_flicker_stability(self):
        eng = GestureStateEngine(screen_w=1920, screen_h=1080)
        t = 30.0
        # Engage active DRAG via pinch
        for _ in range(6):
            act = eng.step([make_hand(0.55, 0.55, index_up=True, pinch=True, pinch_ratio_target=0.18)], t=t)
            t += 0.035
        self.assertEqual(act.state, "DRAG")

        # 2-frame camera dropout (< 0.26s) must NOT drop the dragged item!
        drop1 = eng.step([], t=t)
        self.assertEqual(drop1.state, "DRAG")
        self.assertFalse(drop1.left_up)
        t += 0.04
        drop2 = eng.step([], t=t)
        self.assertEqual(drop2.state, "DRAG")
        self.assertFalse(drop2.left_up)

        # Prolonged loss (> 0.26s) cleanly releases drag
        t += 0.30
        rel = eng.step([], t=t)
        self.assertTrue(rel.left_up)

        # Brief 1-frame FIST flicker during active POINT must NOT engage PAUSED or reset aim anchor
        t += 0.10
        h0 = make_hand(0.50, 0.55, index_up=True)
        m0 = eng.step([h0], t=t, external_poses=[("Pointing_Up", 0.88)])
        self.assertEqual(m0.state, "MOVE")
        t += 0.033
        flick = eng.step([make_hand(0.50, 0.55, index_up=False)], t=t, external_poses=[("Closed_Fist", 0.85)])
        self.assertNotEqual(flick.state, "PAUSED")
        self.assertIsNotNone(eng._prev_point_aim)


if __name__ == "__main__":
    unittest.main()

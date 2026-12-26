"""
Hand Gesture OS Control Pilot for Unleash-Agent / Unleash.

Provides full hands-free workstation & creative-editing control from a standard
laptop webcam using MediaPipe HandLandmarker (CPU-only, 0 GPU VRAM) and native
Win32 SendInput:
  - Index Finger Point          : Smooth One-Euro filtered cursor movement
  - Index Finger 1x / 2x Tap    : Instant Left Click & Double Click (with cursor lock)
  - Thumb + Index Pinch & Hold  : Seamless Drag & Drop (zero-jump anchor offset + hysteresis)
  - Two-Hand Pinch In / Out     : Timeline / Canvas Zoom In & Zoom Out (Ctrl + Wheel)
  - Index + Middle Fingers Up   : Vertical Scroll Up / Down
  - Three Fingers Up (Hold)     : Right Click
  - Closed Fist                 : Pause / Freeze Cursor Clutch (reposition hand safely)
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/"
    "hand_landmarker/float16/1/hand_landmarker.task"
)
DEFAULT_MODEL_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "models" / "hand_landmarker.task"
)
GESTURE_MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/gesture_recognizer/"
    "gesture_recognizer/float16/latest/gesture_recognizer.task"
)
DEFAULT_GESTURE_MODEL_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "models" / "gesture_recognizer.task"
)

_POSE_CLF_LOCK = threading.Lock()
_POSE_CLF_INSTANCE: Any = None
_POSE_CLF_LOAD_FAILED = False


def _get_pose_classifier():
    """Lazily loads the dataset-trained NumPy pose classifier singleton (<1 ms/call)."""
    global _POSE_CLF_INSTANCE, _POSE_CLF_LOAD_FAILED
    if _POSE_CLF_INSTANCE is not None or _POSE_CLF_LOAD_FAILED:
        return _POSE_CLF_INSTANCE
    with _POSE_CLF_LOCK:
        if _POSE_CLF_INSTANCE is None and not _POSE_CLF_LOAD_FAILED:
            try:
                from backend.core.gesture_dataset_trainer import (
                    DEFAULT_POSE_MODEL_PATH,
                    NumpyPoseClassifier,
                )

                if DEFAULT_POSE_MODEL_PATH.exists():
                    _POSE_CLF_INSTANCE = NumpyPoseClassifier(DEFAULT_POSE_MODEL_PATH)
                else:
                    _POSE_CLF_LOAD_FAILED = True
            except Exception:
                _POSE_CLF_LOAD_FAILED = True
    return _POSE_CLF_INSTANCE


# ---------------------------------------------------------------------------
# Signal Processing & Geometry Helpers (Pure, Deterministic, Testable)
# ---------------------------------------------------------------------------

class OneEuroFilter:
    """Velocity-adaptive low-pass filter: jitter-free when still, crisp on fast moves."""

    def __init__(self, min_cutoff: float = 1.35, beta: float = 0.045, d_cutoff: float = 1.0):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self._x_prev: Optional[float] = None
        self._dx_prev: float = 0.0
        self._t_prev: Optional[float] = None

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-5, cutoff))
        return 1.0 / (1.0 + tau / max(1e-5, dt))

    def reset(self) -> None:
        self._x_prev = None
        self._dx_prev = 0.0
        self._t_prev = None

    def filter(self, x: float, t: Optional[float] = None) -> float:
        now = float(time.monotonic() if t is None else t)
        if self._x_prev is None or self._t_prev is None:
            self._x_prev = float(x)
            self._dx_prev = 0.0
            self._t_prev = now
            return float(x)

        dt = max(1e-4, min(0.25, now - self._t_prev))
        dx = (float(x) - self._x_prev) / dt
        a_d = self._alpha(self.d_cutoff, dt)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx_prev

        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(cutoff, dt)
        x_hat = a * float(x) + (1.0 - a) * self._x_prev

        self._x_prev = x_hat
        self._dx_prev = dx_hat
        self._t_prev = now
        return x_hat


def _dist2d(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _dist3d(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    # Weight Z mildly so pointing straight toward camera preserves extension detection
    dz = (a[2] - b[2]) * 0.75
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + dz * dz)


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else v)


def normalize_landmarks(raw_landmarks: Any) -> List[Tuple[float, float, float]]:
    """Normalizes MediaPipe landmarks or `(x, y, [z])` tuples to `List[(x, y, z)]`."""
    out: List[Tuple[float, float, float]] = []
    for lm in raw_landmarks:
        if isinstance(lm, (tuple, list)):
            x = float(lm[0])
            y = float(lm[1])
            z = float(lm[2]) if len(lm) > 2 else 0.0
        else:
            x = float(getattr(lm, "x", 0.0))
            y = float(getattr(lm, "y", 0.0))
            z = float(getattr(lm, "z", 0.0))
        out.append((x, y, z))
    return out


@dataclass
class HandFeatures:
    """Extracted scale-invariant geometric + ML pose features for one tracked hand."""
    palm_size: float
    index_up: bool
    middle_up: bool
    ring_up: bool
    pinky_up: bool
    pinch_ratio: float
    mid_pinch_ratio: float
    is_fist: bool
    index_tip: Tuple[float, float]
    index_pip: Tuple[float, float]
    index_mcp: Tuple[float, float]
    palm_center: Tuple[float, float]
    pointer_anchor: Tuple[float, float]  # Pure knuckle-relative finger vector (ignores whole-hand motion)
    pinch_mid: Tuple[float, float]
    index_dip_metric: float  # Positive impulse indicates downward/forward index tap/flick
    two_finger_scroll_val: float = 0.0  # Tilt-invariant palm-axis projection of index+middle fingertips relative to knuckles
    pose_label: str = "OPEN"  # Dataset MLP prediction: OPEN | FIST | POINT | PINCH | PEACE | THREE
    pose_conf: float = 0.0
    pose_probs: Dict[str, float] = field(default_factory=dict)


def extract_hand_features(landmarks: List[Tuple[float, float, float]]) -> HandFeatures:
    """Computes 3D-aware finger extension, pinch distances, knuckle-relative aim, and trained MLP pose."""
    wrist = landmarks[0]
    thumb_tip = landmarks[4]
    index_mcp = landmarks[5]
    index_pip = landmarks[6]
    index_tip = landmarks[8]
    middle_mcp = landmarks[9]
    middle_pip = landmarks[10]
    middle_tip = landmarks[12]
    ring_pip = landmarks[14]
    ring_tip = landmarks[16]
    pinky_pip = landmarks[18]
    pinky_tip = landmarks[20]

    palm_size = max(0.035, _dist2d(wrist, middle_mcp))

    def _finger_extended(tip_i: Tuple[float, float, float], pip_i: Tuple[float, float, float]) -> bool:
        d_tip = _dist3d(tip_i, wrist)
        d_pip = _dist3d(pip_i, wrist)
        return d_tip > d_pip * 1.11 and (d_tip - d_pip) > (0.10 * palm_size)

    index_up = _finger_extended(index_tip, index_pip)
    middle_up = _finger_extended(middle_tip, middle_pip)
    ring_up = _finger_extended(ring_tip, ring_pip)
    pinky_up = _finger_extended(pinky_tip, pinky_pip)

    pinch_ratio = _dist3d(thumb_tip, index_tip) / palm_size
    mid_pinch_ratio = _dist3d(thumb_tip, middle_tip) / palm_size
    is_fist = (not index_up) and (not middle_up) and (not ring_up) and (not pinky_up)

    dy_tip_mcp = (index_tip[1] - index_mcp[1]) / palm_size
    tip_to_mcp = _dist2d(index_tip, index_mcp) / palm_size
    index_dip_metric = dy_tip_mcp - 0.85 * tip_to_mcp

    # Tilt-invariant 2-finger scroll metric along the hand's own palm axis (wrist -> middle_mcp).
    # Works at any tilt angle and isolates finger motion from whole-arm movement.
    px = middle_mcp[0] - wrist[0]
    py = middle_mcp[1] - wrist[1]
    plen = max(1e-4, math.hypot(px, py))
    ux, uy = px / plen, py / plen
    idx_proj = ((index_tip[0] - index_mcp[0]) * ux + (index_tip[1] - index_mcp[1]) * uy) / palm_size
    mid_proj = ((middle_tip[0] - middle_mcp[0]) * ux + (middle_tip[1] - middle_mcp[1]) * uy) / palm_size
    two_finger_scroll_val = 0.5 * (idx_proj + mid_proj)

    # Pure knuckle-relative index-finger vector: moving whole hand cancels out cleanly
    aim_x = (index_tip[0] - index_mcp[0]) / palm_size
    aim_y = (index_tip[1] - index_mcp[1]) / palm_size
    palm_center = (
        (wrist[0] + index_mcp[0] + middle_mcp[0]) / 3.0,
        (wrist[1] + index_mcp[1] + middle_mcp[1]) / 3.0,
    )

    pose_label = "POINT" if (index_up and not middle_up and not ring_up and not pinky_up) else "OPEN"
    pose_conf = 0.0
    pose_probs: Dict[str, float] = {}
    clf = _get_pose_classifier()
    if clf is not None:
        try:
            pose_label, pose_conf, pose_probs = clf.predict(landmarks)
        except Exception:
            pass

    return HandFeatures(
        palm_size=palm_size,
        index_up=index_up,
        middle_up=middle_up,
        ring_up=ring_up,
        pinky_up=pinky_up,
        pinch_ratio=pinch_ratio,
        mid_pinch_ratio=mid_pinch_ratio,
        is_fist=is_fist,
        index_tip=(index_tip[0], index_tip[1]),
        index_pip=(index_pip[0], index_pip[1]),
        index_mcp=(index_mcp[0], index_mcp[1]),
        palm_center=palm_center,
        pointer_anchor=(aim_x, aim_y),
        pinch_mid=((thumb_tip[0] + index_tip[0]) * 0.5, (thumb_tip[1] + index_tip[1]) * 0.5),
        index_dip_metric=index_dip_metric,
        two_finger_scroll_val=two_finger_scroll_val,
        pose_label=pose_label,
        pose_conf=pose_conf,
        pose_probs=pose_probs,
    )


@dataclass
class GestureAction:
    """Discrete OS action produced by `GestureStateEngine.step()`."""
    state: str = "READY"  # READY | MOVE | CLICK | DBL_CLICK | RIGHT_CLICK | DRAG | SCROLL | ZOOM_IN | ZOOM_OUT | SWIPE_* | PAUSED
    move_to: Optional[Tuple[int, int]] = None
    left_down: bool = False
    left_up: bool = False
    click: Optional[Tuple[int, int]] = None
    right_click: Optional[Tuple[int, int]] = None
    scroll_notches: int = 0
    zoom_notches: int = 0
    hotkey: Optional[Tuple[str, ...]] = None


class GestureStateEngine:
    """
    ML-gated gesture state machine translating 1 or 2 hand landmark frames
    into smooth knuckle-relative index-finger cursor motion, tap-lock click,
    thumb+middle pinch zoom, 3-finger Windows swipes, drag & drop, and scroll.
    """

    PINCH_ON_RATIO = 0.27
    PINCH_OFF_RATIO = 0.39
    PINCH_DRAG_HOLD_SEC = 0.16

    MID_ZOOM_ON_RATIO = 0.36
    MID_ZOOM_OFF_RATIO = 1.15

    TAP_DIP_DELTA = 0.140
    TAP_MIN_VEL = 1.05  # Impulse speed (/sec) separating quick air-tap from smooth downward aiming
    TAP_MIN_DURATION = 0.025
    TAP_MAX_DURATION = 0.45
    DOUBLE_TAP_WINDOW = 0.48
    POST_CLICK_FREEZE_SEC = 0.15
    FIST_HOLD_SEC = 0.24
    HAND_DROP_GRACE_SEC = 0.16
    HAND_DROP_HOLD_GRACE_SEC = 0.26

    RIGHT_CLICK_HOLD_SEC = 0.36
    RIGHT_CLICK_COOLDOWN_SEC = 0.80
    SWIPE_MIN_PALM = 0.34
    SWIPE_COOLDOWN_SEC = 0.65

    # Finger-only gain (screen pixels per 1.0 palm_size unit of index tip tilt relative to knuckle)
    POINT_GAIN_X = 2250.0
    POINT_GAIN_Y = 1650.0
    DRAG_GAIN_X = 1550.0
    DRAG_GAIN_Y = 1200.0

    def __init__(
        self,
        screen_w: int = 1920,
        screen_h: int = 1080,
        roi_x: Tuple[float, float] = (0.34, 0.66),
        roi_y: Tuple[float, float] = (0.28, 0.68),
        mirror_x: bool = True,
    ):
        self.screen_w = max(320, int(screen_w))
        self.screen_h = max(240, int(screen_h))
        self.roi_x = roi_x
        self.roi_y = roi_y
        self.mirror_x = bool(mirror_x)

        self._fx = OneEuroFilter(min_cutoff=2.10, beta=0.22, d_cutoff=1.0)
        self._fy = OneEuroFilter(min_cutoff=2.10, beta=0.22, d_cutoff=1.0)
        self._aim_fx = OneEuroFilter(min_cutoff=5.50, beta=0.45, d_cutoff=1.2)
        self._aim_fy = OneEuroFilter(min_cutoff=5.50, beta=0.45, d_cutoff=1.2)

        self._cursor: Tuple[int, int] = (self.screen_w // 2, self.screen_h // 2)
        self._cur_fx: float = float(self._cursor[0])
        self._cur_fy: float = float(self._cursor[1])
        self._cursor_hist: List[Tuple[float, int, int]] = []
        self._smooth_palm: Optional[float] = None
        self._last_palm_center: Optional[Tuple[float, float]] = None
        self._last_hand_seen_t: float = -10.0

        # Relative Point & Drag incremental anchors (works anywhere in camera view, zero jump!)
        self._prev_point_aim: Optional[Tuple[float, float]] = None
        self._point_confirm_frames: int = 0
        self._last_move_eval_t: float = 0.0
        self._pinching: bool = False
        self._pinch_start_t: float = 0.0
        self._dragging: bool = False
        self._prev_drag_pos: Optional[Tuple[float, float]] = None

        # Index air-tap tracking + cursor anchor lock
        self._dip_baseline: Optional[float] = None
        self._dip_prev: Optional[float] = None
        self._dip_prev_t: float = 0.0
        self._dip_active: bool = False
        self._dip_start_t: float = 0.0
        self._dip_peak_delta: float = 0.0
        self._tap_freeze_anchor: Optional[Tuple[int, int]] = None
        self._tap_freeze_until: float = 0.0
        self._post_click_freeze_until: float = 0.0
        self._last_click_t: float = -10.0
        self._last_move_t: float = -10.0
        self._fist_start_t: Optional[float] = None

        # Scroll / single-hand & two-hand zoom / 3-finger Windows swipe & right-click trackers
        self._scroll_prev_y: Optional[float] = None
        self._scroll_neutral_f: Optional[float] = None
        self._scroll_prev_f: Optional[float] = None
        self._scroll_prev_t: Optional[float] = None
        self._scroll_accum: float = 0.0
        self._scroll_dir: int = 0
        self._scroll_rev_accum: float = 0.0
        self._mid_zooming: bool = False
        self._mid_zoom_prev_span: Optional[float] = None
        self._mid_zoom_accum: float = 0.0
        self._mid_zoom_arm_frames: int = 0
        self._mid_tap_start_t: Optional[float] = None
        self._mid_tap_start_span: Optional[float] = None
        self._mid_tap_cursor: Optional[Tuple[int, int]] = None
        self._mid_tap_zoomed: bool = False
        self._mid_tap_last_click_t: float = -10.0
        self._zoom_prev_span: Optional[float] = None
        self._zoom_accum: float = 0.0
        self._zoom_arm_frames: int = 0
        self._three_start_t: Optional[float] = None
        self._three_anchor: Optional[Tuple[float, float]] = None
        self._three_swiped: bool = False
        self._last_swipe_t: float = -10.0
        self._last_rclick_t: float = -10.0

        self.current_state: str = "READY"

    def set_screen_size(self, w: int, h: int) -> None:
        self.screen_w = max(320, int(w))
        self.screen_h = max(240, int(h))

    def _reset_point_tracking(self) -> None:
        self._prev_point_aim = None
        self._point_confirm_frames = 0
        self._aim_fx.reset()
        self._aim_fy.reset()

    def _reset_mid_zoom(self) -> None:
        self._mid_zooming = False
        self._mid_zoom_prev_span = None
        self._mid_zoom_accum = 0.0
        self._mid_zoom_arm_frames = 0
        self._mid_tap_start_t = None
        self._mid_tap_start_span = None
        self._mid_tap_cursor = None
        self._mid_tap_zoomed = False

    def _reset_tap_and_scroll(self) -> None:
        self._dip_active = False
        self._dip_prev = None
        self._scroll_prev_y = None
        self._scroll_neutral_f = None
        self._scroll_prev_f = None
        self._scroll_prev_t = None
        self._scroll_accum = 0.0
        self._scroll_dir = 0
        self._scroll_rev_accum = 0.0
        self._three_start_t = None
        self._three_anchor = None
        self._three_swiped = False

    def _apply_relative_delta(
        self,
        dx_norm: float,
        dy_norm: float,
        gain_x: float,
        gain_y: float,
        t: float,
        deadband_norm: float = 0.0055,
    ) -> Tuple[bool, Tuple[int, int]]:
        """
        Integrates normalized relative delta with soft-knee deadband, FPS-independent velocity scaling,
        and 1-Euro smoothing so slow micro-aims glide without stutter and fast flicks sweep cleanly.
        """
        mag = math.hypot(dx_norm, dy_norm)
        if mag < deadband_norm:
            return False, self._cursor

        dt_eval = max(0.020, min(0.10, float(t) - self._last_move_eval_t)) if self._last_move_eval_t > 0 else 0.033
        self._last_move_eval_t = float(t)
        vel = mag / dt_eval  # palm_units per second

        # Smooth velocity-adaptive acceleration curve: 0.65x surgical aim -> 2.35x fast flick
        accel = 0.65 + 1.70 * min(1.0, max(0.0, (vel - 0.28) / 2.45))
        scale_x = gain_x * (self.screen_w / 1920.0)
        scale_y = gain_y * (self.screen_h / 1080.0)

        self._cur_fx = _clamp(self._cur_fx + dx_norm * scale_x * accel, 0.0, float(self.screen_w - 1))
        self._cur_fy = _clamp(self._cur_fy + dy_norm * scale_y * accel, 0.0, float(self.screen_h - 1))

        sx = self._fx.filter(self._cur_fx, t=t)
        sy = self._fy.filter(self._cur_fy, t=t)
        cx = int(round(_clamp(sx, 0, self.screen_w - 1)))
        cy = int(round(_clamp(sy, 0, self.screen_h - 1)))
        if math.hypot(cx - self._cursor[0], cy - self._cursor[1]) < 1.0:
            return True, self._cursor
        return True, (cx, cy)

    def _resolve_pose(
        self,
        feat: HandFeatures,
        ext_pose: Optional[Tuple[str, float]] = None,
    ) -> Tuple[str, float]:
        """
        Fuses HaGRID `GestureRecognizer` (`ext_pose`), `kinivi`-trained MLP (`feat.pose_label`),
        and geometric invariants without letting fragile 2D heuristics override high-confidence
        ML `POINT` or `FIST` predictions.
        """
        mlp_cls = feat.pose_label
        mlp_conf = feat.pose_conf
        probs = feat.pose_probs
        ext_cls, ext_score = ext_pose if ext_pose else ("", 0.0)

        pinch_thresh = self.PINCH_OFF_RATIO if self._pinching else self.PINCH_ON_RATIO
        strict_three_open = feat.middle_up and feat.ring_up and feat.pinky_up

        # High-confidence trained MLP / HaGRID FIST must NOT be hijacked by thumb touching curled fingers
        is_strong_fist = (
            (ext_cls == "Closed_Fist" and ext_score >= 0.55)
            or (mlp_cls == "FIST" and mlp_conf >= 0.68 and not feat.index_up and not feat.middle_up)
        )
        if is_strong_fist and not (self._pinching and feat.pinch_ratio < 0.22) and not self._mid_zooming:
            return ("FIST", max(ext_score, mlp_conf, 0.72))

        strict_single_index = feat.index_up and (not feat.middle_up) and (not feat.ring_up) and (not feat.pinky_up)
        # Single-hand Thumb + Middle Pinch (checked BEFORE POINT so pinching never hijacks into cursor move!):
        # - Quick 1x / 2x tap -> Left Click / Double Click at locked cursor (Option B)
        # - Hold & pull apart/together -> Smooth Zoom In / Zoom Out (Ctrl + Wheel)
        mid_span_ok = (
            self._mid_zooming
            and feat.mid_pinch_ratio < self.MID_ZOOM_OFF_RATIO
            and ext_cls not in ("Open_Palm", "Closed_Fist")
        ) or (
            (not self._mid_zooming)
            and feat.mid_pinch_ratio < self.MID_ZOOM_ON_RATIO
            and feat.pinch_ratio >= pinch_thresh
            and (not is_strong_fist)
            and (not feat.is_fist)
        )
        if (
            mid_span_ok
            and (self._mid_zooming or not feat.ring_up)
            and (not feat.pinky_up)
        ):
            return ("MID_ZOOM", 0.92)

        # High-confidence deliberate POINT (trusted across forward/side camera tilt unless tight pinch or HaGRID Open_Palm)
        if (
            (ext_cls == "Pointing_Up" and ext_score >= 0.48 and not (feat.middle_up and feat.ring_up))
            or (
                mlp_cls == "POINT"
                and mlp_conf >= 0.65
                and ext_cls not in ("Open_Palm", "Closed_Fist", "Victory")
                and not (feat.pinch_ratio < 0.16 and not feat.index_up)
            )
        ):
            if not (self._pinching and feat.pinch_ratio < pinch_thresh):
                return ("POINT", max(ext_score, mlp_conf, 0.75))

        # Pinch / Drag check (OK pose OR explicit thumb-index contact; guard away from FIST curl noise)
        fist_blocking_pinch = (
            (not self._pinching)
            and (
                (ext_cls in ("Closed_Fist", "Open_Palm") and ext_score >= 0.45)
                or (mlp_cls == "FIST" and mlp_conf >= 0.55 and feat.pinch_ratio >= 0.19)
            )
        )
        if not fist_blocking_pinch and (
            (mlp_cls == "PINCH" and mlp_conf >= 0.65 and feat.pinch_ratio < self.PINCH_OFF_RATIO)
            or (
                feat.pinch_ratio < pinch_thresh
                and not (strict_three_open and feat.pinch_ratio > 0.19)
            )
        ):
            return ("PINCH", max(0.85, probs.get("PINCH", 0.0)))

        # Closed Fist geometric fallback -> PAUSED clutch
        if feat.is_fist:
            return ("FIST", 0.70)

        # Open / Neutral Hand Gate (strictly blocks Open_Palm / Thumbs / casual open hand drift)
        is_explicit_open = (
            (ext_cls in ("Open_Palm", "Thumb_Up", "Thumb_Down", "ILoveYou") and ext_score >= 0.48)
            or (feat.middle_up and feat.pinky_up)
            or (mlp_cls == "OPEN" and mlp_conf >= 0.58 and (feat.middle_up or feat.ring_up or feat.pinky_up))
        )
        if feat.pinch_ratio > self.PINCH_OFF_RATIO and is_explicit_open and not strict_single_index:
            return ("OPEN", max(ext_score, probs.get("OPEN", 0.75)))

        # Peace / Victory -> SCROLL
        if (
            (ext_cls == "Victory" and ext_score >= 0.55 and not feat.ring_up and not feat.pinky_up)
            or (mlp_cls == "PEACE" and mlp_conf >= 0.65 and not feat.ring_up)
            or (feat.index_up and feat.middle_up and not feat.ring_up and not feat.pinky_up)
        ):
            return ("PEACE", max(ext_score, probs.get("PEACE", 0.75)))

        # Three fingers -> RIGHT_CLICK
        if (mlp_cls == "THREE" and mlp_conf >= 0.65 and not feat.pinky_up) or (
            feat.index_up and feat.middle_up and feat.ring_up and not feat.pinky_up
        ):
            return ("THREE", max(mlp_conf, 0.75))

        if strict_single_index or (mlp_cls == "POINT" and probs.get("POINT", 0.0) >= 0.50):
            return ("POINT", max(probs.get("POINT", 0.0), 0.78 if strict_single_index else 0.0))

        return ("OPEN", 0.60)

    def _select_primary_hand(
        self,
        feats: List[HandFeatures],
        external_poses: Optional[List[Tuple[str, float]]] = None,
    ) -> Tuple[int, HandFeatures, str, float]:
        """Selects the active control hand cleanly when 2 hands appear (prevents left/right jitter)."""
        best_idx = 0
        best_score = -1e9
        best_pose = ("OPEN", 0.0)
        for i, feat in enumerate(feats):
            ext = external_poses[i] if external_poses and i < len(external_poses) else None
            p_cls, p_conf = self._resolve_pose(feat, ext)
            # Prioritize actively gesturing hands (POINT / PINCH / PEACE / FIST) over idle OPEN hand
            score = (10.0 if p_cls in ("POINT", "PINCH", "MID_ZOOM", "PEACE", "THREE") else (2.0 if p_cls == "FIST" else 0.0)) + p_conf
            if self._last_palm_center is not None:
                dist_prev = math.hypot(
                    feat.palm_center[0] - self._last_palm_center[0],
                    feat.palm_center[1] - self._last_palm_center[1],
                )
                score -= dist_prev * 4.0
            if score > best_score:
                best_score = score
                best_idx = i
                best_pose = (p_cls, p_conf)
        self._last_palm_center = feats[best_idx].palm_center
        return best_idx, feats[best_idx], best_pose[0], best_pose[1]

    def release_drag_if_held(self) -> Optional[GestureAction]:
        if self._dragging or self._pinching:
            was_dragging = self._dragging
            self._dragging = False
            self._pinching = False
            self._prev_drag_pos = None
            self.current_state = "READY"
            if was_dragging:
                return GestureAction(state="READY", left_up=True)
        return None

    def step(
        self,
        hands_landmarks: List[List[Tuple[float, float, float]]],
        t: Optional[float] = None,
        external_poses: Optional[List[Tuple[str, float]]] = None,
    ) -> GestureAction:
        now = float(time.monotonic() if t is None else t)
        act = GestureAction(state="READY")

        if not hands_landmarks:
            grace = (
                self.HAND_DROP_HOLD_GRACE_SEC
                if (self._dragging or self._pinching or self._dip_active or self._mid_zooming)
                else self.HAND_DROP_GRACE_SEC
            )
            if self._last_hand_seen_t > 0 and (now - self._last_hand_seen_t) <= grace:
                hold_state = self.current_state if self.current_state in ("MOVE", "DRAG", "PINCH", "ZOOM", "SCROLL") else "READY"
                act.state = hold_state
                self.current_state = hold_state
                return act
            rel = self.release_drag_if_held()
            self._reset_point_tracking()
            self._reset_mid_zoom()
            self._reset_tap_and_scroll()
            self._last_palm_center = None
            self._zoom_prev_span = None
            self._zoom_accum = 0.0
            self.current_state = "READY"
            return rel if rel else act

        self._last_hand_seen_t = now
        feats = [extract_hand_features(hl) for hl in hands_landmarks]

        # 1. Strict Two-Hand Pinch In / Pinch Out -> Zoom (requires BOTH hands actively pinching thumb+index for 2+ frames)
        if len(feats) >= 2:
            h0, h1 = feats[0], feats[1]
            avg_palm = max(0.04, 0.5 * (h0.palm_size + h1.palm_size))
            both_pinched = (
                h0.pinch_ratio < 0.34
                and h1.pinch_ratio < 0.34
                and (not h0.middle_up)
                and (not h1.middle_up)
            )
            if both_pinched:
                if self._dragging:
                    act.left_up = True
                    self._dragging = False
                    self._pinching = False
                    self._prev_drag_pos = None
                self._reset_point_tracking()
                self._reset_mid_zoom()
                self._reset_tap_and_scroll()
                self._zoom_arm_frames += 1
                p0 = h0.pinch_mid
                p1 = h1.pinch_mid
                span = math.hypot(p0[0] - p1[0], p0[1] - p1[1]) / avg_palm
                if self._zoom_prev_span is None or self._zoom_arm_frames < 2:
                    self._zoom_prev_span = span
                    self._zoom_accum = 0.0
                    act.state = "ZOOM"
                    self.current_state = "ZOOM"
                    return act

                delta_span = span - self._zoom_prev_span
                self._zoom_prev_span = span
                if abs(delta_span) < 0.03:
                    delta_span = 0.0
                self._zoom_accum += delta_span * 4.2
                notches = int(self._zoom_accum)
                if notches != 0:
                    self._zoom_accum -= notches
                    act.zoom_notches = notches
                    act.state = "ZOOM_IN" if notches > 0 else "ZOOM_OUT"
                else:
                    act.state = "ZOOM"
                self.current_state = act.state
                return act

        self._zoom_prev_span = None
        self._zoom_accum = 0.0
        self._zoom_arm_frames = 0

        # Lock onto active control hand (never jitter between left and right hands)
        _pri_idx, feat, pose_cls, pose_conf = self._select_primary_hand(feats, external_poses)
        if self._smooth_palm is None:
            self._smooth_palm = feat.palm_size
        else:
            self._smooth_palm = 0.85 * self._smooth_palm + 0.15 * feat.palm_size
        palm = max(0.035, self._smooth_palm)

        # 1b. Single-Hand Thumb + Middle Pinch (Option B):
        # - Quick 1x / 2x tap (<0.28s, no spread) -> CLICK / DBL_CLICK at locked cursor (zero cursor jump)
        # - Hold (>=0.28s) or pull apart/together -> Smooth Zoom In / Zoom Out (Ctrl + Wheel)
        if pose_cls == "MID_ZOOM":
            if self._dragging:
                act.left_up = True
                self._dragging = False
                self._pinching = False
                self._prev_drag_pos = None
            self._reset_point_tracking()
            self._reset_tap_and_scroll()
            span = feat.mid_pinch_ratio
            if not self._mid_zooming:
                self._mid_zooming = True
                self._mid_zoom_arm_frames = 1
                self._mid_zoom_prev_span = span
                self._mid_zoom_accum = 0.0
                self._mid_tap_start_t = now
                self._mid_tap_start_span = span
                self._mid_tap_cursor = self._cursor
                self._mid_tap_zoomed = False
                act.state = "ZOOM"
                self.current_state = "ZOOM"
                return act

            self._mid_zoom_arm_frames += 1
            hold_sec = now - (self._mid_tap_start_t if self._mid_tap_start_t is not None else now)
            spread_from_start = abs(span - (self._mid_tap_start_span if self._mid_tap_start_span is not None else span))
            if not self._mid_tap_zoomed and hold_sec < 0.28 and spread_from_start < 0.14:
                self._mid_zoom_prev_span = span
                act.state = "ZOOM"
                self.current_state = "ZOOM"
                return act

            self._mid_tap_zoomed = True
            delta_span = span - (self._mid_zoom_prev_span if self._mid_zoom_prev_span is not None else span)
            self._mid_zoom_prev_span = span
            if abs(delta_span) < 0.025:
                delta_span = 0.0
            self._mid_zoom_accum += delta_span * 6.5
            notches = int(self._mid_zoom_accum)
            if notches != 0:
                self._mid_zoom_accum -= notches
                act.zoom_notches = notches
                act.state = "ZOOM_IN" if notches > 0 else "ZOOM_OUT"
            else:
                act.state = "ZOOM"
            self.current_state = act.state
            return act

        # Transitioning out of Thumb + Middle pinch: if it was a quick tap (no zoom), fire CLICK / DBL_CLICK!
        if self._mid_zooming:
            was_quick_tap = (
                (not self._mid_tap_zoomed)
                and self._mid_tap_start_t is not None
                and (now - self._mid_tap_start_t) <= 0.34
            )
            tap_pt = self._mid_tap_cursor or self._cursor
            self._reset_mid_zoom()
            if was_quick_tap:
                is_double = (now - self._mid_tap_last_click_t) <= self.DOUBLE_TAP_WINDOW
                if is_double:
                    self._mid_tap_last_click_t = -10.0
                    act.state = "DBL_CLICK"
                else:
                    self._mid_tap_last_click_t = now
                    act.state = "CLICK"
                act.click = tap_pt
                self.current_state = act.state
                return act
        else:
            self._reset_mid_zoom()

        # Pre-compute index tap velocity so fast downward clicks don't accidentally hijack into PINCH
        dip_vel_preview = 0.0
        if self._dip_prev is not None:
            dt_dip_p = max(0.015, now - self._dip_prev_t)
            dip_vel_preview = (feat.index_dip_metric - self._dip_prev) / dt_dip_p

        # 2. Pinch & Hold -> Seamless Drag & Drop (thumb + index pinch with hysteresis)
        pinch_blocked_by_tap = (
            (not self._pinching)
            and self.current_state in ("MOVE", "CLICK", "DBL_CLICK")
            and feat.pinch_ratio >= 0.21
            and (self._dip_active or dip_vel_preview >= 0.72)
        )
        if pose_cls == "PINCH" and not pinch_blocked_by_tap:
            self._reset_point_tracking()
            self._reset_tap_and_scroll()
            self._tap_freeze_anchor = None
            if not self._pinching:
                self._pinching = True
                self._pinch_start_t = now
                self._prev_drag_pos = feat.index_mcp
                self._fx.reset()
                self._fy.reset()
                self._fx.filter(self._cur_fx, t=now)
                self._fy.filter(self._cur_fy, t=now)

            if not self._dragging and (now - self._pinch_start_t) >= self.PINCH_DRAG_HOLD_SEC:
                self._dragging = True
                act.left_down = True

            if self._prev_drag_pos is not None:
                raw_dx = (self._prev_drag_pos[0] - feat.index_mcp[0]) if self.mirror_x else (feat.index_mcp[0] - self._prev_drag_pos[0])
                raw_dy = feat.index_mcp[1] - self._prev_drag_pos[1]
                moved, next_cur = self._apply_relative_delta(
                    raw_dx / palm,
                    raw_dy / palm,
                    self.DRAG_GAIN_X,
                    self.DRAG_GAIN_Y,
                    t=now,
                    deadband_norm=0.010,
                )
                if moved:
                    self._prev_drag_pos = feat.index_mcp
                    self._cursor = next_cur

            act.move_to = self._cursor
            act.state = "DRAG" if self._dragging else "PINCH"
            self.current_state = act.state
            return act

        # Transitioning out of pinch -> complete Drag & Drop cleanly (zero click on quick accidental brush)
        if self._pinching:
            self._pinching = False
            self._prev_drag_pos = None
            if self._dragging:
                self._dragging = False
                act.left_up = True
                act.state = "READY"
                self.current_state = "READY"
                return act

        # 3. Handle ongoing Index Air-Tap OR sharp tap impulse while pointing (before Fist Pause intercepts)
        if self._dip_baseline is None and feat.index_up:
            self._dip_baseline = feat.index_dip_metric

        dip_delta = (feat.index_dip_metric - self._dip_baseline) if self._dip_baseline is not None else 0.0
        dip_vel = 0.0
        if self._dip_prev is not None:
            dt_dip = max(0.015, now - self._dip_prev_t)
            dip_vel = (feat.index_dip_metric - self._dip_prev) / dt_dip
        self._dip_prev = feat.index_dip_metric
        self._dip_prev_t = now

        if not self._dip_active and pose_cls == "POINT":
            # Smoothly follow slow vertical pointing tilt so moving cursor down never triggers tap freeze
            if abs(dip_vel) < self.TAP_MIN_VEL and self._dip_baseline is not None:
                self._dip_baseline = 0.80 * self._dip_baseline + 0.20 * feat.index_dip_metric
                dip_delta = feat.index_dip_metric - self._dip_baseline

        recently_pointing = self.current_state in ("MOVE", "CLICK", "DBL_CLICK") and (
            (now - self._last_move_t) <= 0.45 or (now <= self._tap_freeze_until)
        )
        ext_top = (
            external_poses[_pri_idx]
            if external_poses and _pri_idx < len(external_poses)
            else ("", 0.0)
        )
        # Do not let an explicit Closed_Fist clutch trigger an accidental index click
        is_explicit_closed_fist = ext_top[0] == "Closed_Fist" and ext_top[1] >= 0.55
        if (
            (not self._dip_active)
            and recently_pointing
            and (not is_explicit_closed_fist)
            and pose_cls not in ("PEACE", "THREE", "OPEN")
            and (not feat.middle_up)
            and (not feat.ring_up)
            and (not feat.pinky_up)
            and dip_delta >= self.TAP_DIP_DELTA
            and dip_vel >= self.TAP_MIN_VEL
        ):
            self._dip_active = True
            self._dip_start_t = now
            self._dip_peak_delta = dip_delta
            self._fist_start_t = None
            self._reset_point_tracking()
            if self._tap_freeze_anchor is None or now > self._tap_freeze_until:
                rewound = self._cursor
                for ht, hx, hy in self._cursor_hist:
                    if ht <= (now - 0.13):
                        rewound = (hx, hy)
                self._tap_freeze_anchor = rewound
                self._cursor = rewound
                self._cur_fx, self._cur_fy = float(rewound[0]), float(rewound[1])
            self._tap_freeze_until = now + self.DOUBLE_TAP_WINDOW + 0.15
            act.state = "MOVE"
            self.current_state = "MOVE"
            return act

        if self._dip_active:
            self._dip_peak_delta = max(self._dip_peak_delta, dip_delta)
            elapsed = now - self._dip_start_t
            if elapsed > self.TAP_MAX_DURATION:
                self._dip_active = False
            elif feat.index_up and (dip_delta <= (self.TAP_DIP_DELTA * 0.55) or dip_delta <= (self._dip_peak_delta * 0.48)):
                self._dip_active = False
                if elapsed >= self.TAP_MIN_DURATION:
                    click_pt = self._tap_freeze_anchor or self._cursor
                    is_double = (now - self._last_click_t) <= self.DOUBLE_TAP_WINDOW
                    self._last_click_t = now
                    self._post_click_freeze_until = now + self.POST_CLICK_FREEZE_SEC
                    if is_double:
                        self._last_click_t = -10.0
                        self._tap_freeze_anchor = None
                        self._tap_freeze_until = 0.0
                        act.state = "DBL_CLICK"
                    else:
                        self._tap_freeze_until = now + self.DOUBLE_TAP_WINDOW
                        act.state = "CLICK"
                    act.click = click_pt
                    self.current_state = act.state
                    return act
            else:
                act.state = "MOVE"
                self.current_state = "MOVE"
                return act

        # 4. Closed Fist -> Pause / Freeze Cursor Clutch (only reset pointer anchor once hold engages!)
        if pose_cls == "FIST":
            self._scroll_prev_y = None
            self._scroll_accum = 0.0
            self._scroll_dir = 0
            self._scroll_rev_accum = 0.0
            self._three_start_t = None
            self._three_anchor = None
            self._three_swiped = False
            if self._fist_start_t is None:
                self._fist_start_t = now
            hold_needed = self.FIST_HOLD_SEC if (self.current_state == "MOVE" and recently_pointing) else 0.0
            if (now - self._fist_start_t) >= hold_needed:
                self._reset_point_tracking()
                act.state = "PAUSED"
                self.current_state = "PAUSED"
                return act
            act.state = self.current_state
            return act
        self._fist_start_t = None

        # 5. Two Fingers Up (Peace / Victory) -> Tilt-Invariant Finger Flick + Hold Auto-Scroll
        # - Move/cycle 2 fingers up & down (no need to wave whole arm) -> immediate proportional scroll
        # - Hold 2 fingers curled down past neutral -> smooth continuous auto-scroll down; return to neutral -> stops instantly
        # - Still accepts gentle whole-hand vertical motion when fingers stay neutral
        if pose_cls == "PEACE":
            self._reset_point_tracking()
            self._three_start_t = None
            self._three_anchor = None
            self._three_swiped = False
            cur_f = float(feat.two_finger_scroll_val)
            cur_y = feat.palm_center[1] / palm
            if self._scroll_neutral_f is None or self._scroll_prev_f is None or self._scroll_prev_t is None:
                self._scroll_neutral_f = cur_f
                self._scroll_prev_f = cur_f
                self._scroll_prev_y = cur_y
                self._scroll_prev_t = now
                self._scroll_accum = 0.0
                self._scroll_dir = 0
                self._scroll_rev_accum = 0.0
            else:
                dt_s = max(0.0, min(0.15, now - self._scroll_prev_t))
                self._scroll_prev_t = now
                # Slowly track higher extended peak as neutral so any tilt angle settles naturally
                if cur_f > self._scroll_neutral_f:
                    self._scroll_neutral_f = 0.85 * self._scroll_neutral_f + 0.15 * cur_f
                df = cur_f - self._scroll_prev_f
                self._scroll_prev_f = cur_f
                dy = cur_y - (self._scroll_prev_y if self._scroll_prev_y is not None else cur_y)
                self._scroll_prev_y = cur_y

                offset_from_neutral = cur_f - self._scroll_neutral_f  # negative = bent/curled down
                raw_scroll = 0.0
                if offset_from_neutral <= -0.18:
                    # Held down -> smooth continuous auto-scroll down (stops immediately when raised back to neutral)
                    strength = min(1.0, (abs(offset_from_neutral) - 0.18) / 0.30)
                    raw_scroll = -(5.0 + 7.0 * strength) * dt_s
                else:
                    # Finger flick/cycle + optional palm vertical fallback
                    finger_scroll = df * 12.0 if abs(df) >= 0.015 else 0.0
                    palm_scroll = (-dy) * 7.5 if abs(dy) >= 0.01 else 0.0
                    raw_scroll = finger_scroll if abs(finger_scroll) >= abs(palm_scroll) else palm_scroll

                if self._scroll_dir != 0 and (raw_scroll * self._scroll_dir) < 0 and offset_from_neutral > -0.18:
                    self._scroll_rev_accum += raw_scroll
                    if abs(self._scroll_rev_accum) >= 2.0:
                        excess = self._scroll_rev_accum - (2.0 if self._scroll_rev_accum > 0 else -2.0)
                        self._scroll_dir = 0
                        self._scroll_rev_accum = 0.0
                        self._scroll_accum = excess
                else:
                    self._scroll_rev_accum = 0.0
                    self._scroll_accum += raw_scroll

                notches = int(self._scroll_accum)
                if notches != 0:
                    self._scroll_accum -= notches
                    act.scroll_notches = notches
                    self._scroll_dir = 1 if notches > 0 else -1
            act.state = "SCROLL"
            self.current_state = "SCROLL"
            return act
        self._scroll_prev_y = None
        self._scroll_neutral_f = None
        self._scroll_prev_f = None
        self._scroll_prev_t = None
        self._scroll_accum = 0.0
        self._scroll_dir = 0
        self._scroll_rev_accum = 0.0

        # 6. Three Fingers Up -> Windows Touchpad Swipes (Up=Win+Tab, Down=Win+D, L/R=Alt+Tab) OR Stationary Right Click
        if pose_cls == "THREE":
            self._reset_point_tracking()
            if self._three_start_t is None or self._three_anchor is None:
                self._three_start_t = now
                self._three_anchor = feat.palm_center
                self._three_swiped = False
            else:
                dx_p = ((self._three_anchor[0] - feat.palm_center[0]) if self.mirror_x else (feat.palm_center[0] - self._three_anchor[0])) / palm
                dy_p = (feat.palm_center[1] - self._three_anchor[1]) / palm
                if (not self._three_swiped) and (now - self._last_swipe_t) >= self.SWIPE_COOLDOWN_SEC:
                    if dy_p <= -self.SWIPE_MIN_PALM and abs(dy_p) >= abs(dx_p):
                        self._three_swiped = True
                        self._last_swipe_t = now
                        act.hotkey = ("win", "tab")
                        act.state = "SWIPE_UP"
                        self.current_state = "SWIPE_UP"
                        return act
                    if dy_p >= self.SWIPE_MIN_PALM and abs(dy_p) >= abs(dx_p):
                        self._three_swiped = True
                        self._last_swipe_t = now
                        act.hotkey = ("win", "d")
                        act.state = "SWIPE_DOWN"
                        self.current_state = "SWIPE_DOWN"
                        return act
                    if dx_p >= self.SWIPE_MIN_PALM and abs(dx_p) > abs(dy_p):
                        self._three_swiped = True
                        self._last_swipe_t = now
                        act.hotkey = ("alt", "tab")
                        act.state = "SWIPE_RIGHT"
                        self.current_state = "SWIPE_RIGHT"
                        return act
                    if dx_p <= -self.SWIPE_MIN_PALM and abs(dx_p) > abs(dy_p):
                        self._three_swiped = True
                        self._last_swipe_t = now
                        act.hotkey = ("alt", "shift", "tab")
                        act.state = "SWIPE_LEFT"
                        self.current_state = "SWIPE_LEFT"
                        return act

                if (
                    (not self._three_swiped)
                    and math.hypot(dx_p, dy_p) < 0.22
                    and (now - self._three_start_t) >= self.RIGHT_CLICK_HOLD_SEC
                    and (now - self._last_rclick_t) >= self.RIGHT_CLICK_COOLDOWN_SEC
                ):
                    self._last_rclick_t = now
                    self._three_swiped = True
                    act.right_click = self._cursor
                    act.state = "RIGHT_CLICK"
                    self.current_state = "RIGHT_CLICK"
                    return act
            act.state = "READY"
            self.current_state = "READY"
            return act
        self._three_start_t = None
        self._three_anchor = None
        self._three_swiped = False

        # 7. Intentional Index Point ONLY -> Smooth Knuckle-Relative Finger Cursor (ignores whole-hand motion)
        if pose_cls == "POINT":
            self._point_confirm_frames += 1
            if pose_conf >= 0.72 or self._point_confirm_frames >= 2:
                self._last_move_t = now
                aim_now = (
                    self._aim_fx.filter(feat.pointer_anchor[0], t=now),
                    self._aim_fy.filter(feat.pointer_anchor[1], t=now),
                )
                if now <= self._post_click_freeze_until or (dip_vel >= 0.85 and dip_delta >= 0.075):
                    # Re-anchor smoothly during tap onset or rebound so clicking stays dead-on target
                    self._prev_point_aim = aim_now
                    act.state = "MOVE"
                    self.current_state = "MOVE"
                    return act

                if self._prev_point_aim is None:
                    self._prev_point_aim = aim_now
                    self._last_move_eval_t = now
                    self._fx.reset()
                    self._fy.reset()
                    self._fx.filter(self._cur_fx, t=now)
                    self._fy.filter(self._cur_fy, t=now)
                    candidate = self._cursor
                else:
                    raw_dx = (self._prev_point_aim[0] - aim_now[0]) if self.mirror_x else (aim_now[0] - self._prev_point_aim[0])
                    raw_dy = aim_now[1] - self._prev_point_aim[1]
                    moved, candidate = self._apply_relative_delta(
                        raw_dx,
                        raw_dy,
                        self.POINT_GAIN_X,
                        self.POINT_GAIN_Y,
                        t=now,
                        deadband_norm=0.0055,
                    )
                    if moved:
                        self._prev_point_aim = aim_now

                if self._tap_freeze_anchor is not None and now <= self._tap_freeze_until:
                    if math.hypot(candidate[0] - self._tap_freeze_anchor[0], candidate[1] - self._tap_freeze_anchor[1]) < 36:
                        act.state = "MOVE"
                        self.current_state = "MOVE"
                        return act
                    self._tap_freeze_anchor = None

                self._cursor = candidate
                self._cursor_hist.append((now, candidate[0], candidate[1]))
                cutoff_t = now - 0.40
                if len(self._cursor_hist) > 24:
                    self._cursor_hist = [it for it in self._cursor_hist if it[0] >= cutoff_t]
                act.move_to = self._cursor
                act.state = "MOVE"
                self.current_state = "MOVE"
                return act

        # Any non-POINT pose (Open Palm, relaxed hand, transitioning) -> reset clutch & stay still
        self._reset_point_tracking()
        self.current_state = "READY"
        return act


# ---------------------------------------------------------------------------
# Win32 SendInput Dispatcher (Reuses Unleash `gui_pilot` Native Structures)
# ---------------------------------------------------------------------------

def _get_screen_metrics() -> Tuple[int, int]:
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            try:
                u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                try:
                    u32.SetProcessDPIAware()
                except Exception:
                    pass
            w = int(u32.GetSystemMetrics(0) or 1920)
            h = int(u32.GetSystemMetrics(1) or 1080)
            return max(320, w), max(240, h)
        except Exception:
            pass
    return 1920, 1080


def _dispatch_action_os(act: GestureAction) -> None:
    """Dispatches cursor moves, clicks, drag holds, scroll, and Ctrl+Wheel zoom on Windows."""
    if os.name != "nt":
        return
    try:
        from backend.core import gui_pilot
        u32 = gui_pilot.user32
        if u32 is None:
            return

        if act.move_to is not None:
            u32.SetCursorPos(int(act.move_to[0]), int(act.move_to[1]))

        if act.left_down:
            u32.mouse_event(gui_pilot.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)

        if act.left_up:
            u32.mouse_event(gui_pilot.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

        if act.click is not None:
            cx, cy = act.click
            u32.SetCursorPos(int(cx), int(cy))
            u32.mouse_event(gui_pilot.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.012)
            u32.mouse_event(gui_pilot.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

        if act.right_click is not None:
            rx, ry = act.right_click
            u32.SetCursorPos(int(rx), int(ry))
            u32.mouse_event(gui_pilot.MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
            time.sleep(0.015)
            u32.mouse_event(gui_pilot.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)

        if act.scroll_notches != 0:
            u32.mouse_event(gui_pilot.MOUSEEVENTF_WHEEL, 0, 0, int(act.scroll_notches) * 120, 0)

        if act.zoom_notches != 0:
            vk_ctrl = gui_pilot.VK_MAP["ctrl"]
            gui_pilot._send_vk(vk_ctrl, keyup=False)
            time.sleep(0.008)
            u32.mouse_event(gui_pilot.MOUSEEVENTF_WHEEL, 0, 0, int(act.zoom_notches) * 120, 0)
            time.sleep(0.008)
            gui_pilot._send_vk(vk_ctrl, keyup=True)

        if act.hotkey:
            vk_codes: List[int] = []
            for key_name in act.hotkey:
                k_low = str(key_name).lower().strip()
                vk = gui_pilot.VK_MAP.get(k_low)
                if vk is None and len(k_low) == 1 and k_low.isalnum():
                    vk = ord(k_low.upper())
                if vk is not None:
                    vk_codes.append(vk)
            if vk_codes:
                for vk in vk_codes:
                    gui_pilot._send_vk(vk, keyup=False)
                    time.sleep(0.006)
                for vk in reversed(vk_codes):
                    gui_pilot._send_vk(vk, keyup=True)
                    time.sleep(0.006)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Background Webcam Service Singleton
# ---------------------------------------------------------------------------

def ensure_hand_landmarker_model(model_path: Optional[Path] = None) -> Path:
    target = Path(model_path or DEFAULT_MODEL_PATH)
    if target.exists() and target.stat().st_size > 100_000:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(MODEL_URL, str(target))
    return target


def ensure_gesture_recognizer_model(model_path: Optional[Path] = None) -> Path:
    target = Path(model_path or DEFAULT_GESTURE_MODEL_PATH)
    if target.exists() and target.stat().st_size > 500_000:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(GESTURE_MODEL_URL, str(target))
    return target


class GesturePilotService:
    """Thread-managed background webcam hand-tracking daemon with camera yield hooks."""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = False
        self._paused_for_external = False
        self._stop_evt = threading.Event()
        self._frame_ready_evt: Optional[threading.Event] = None
        self._cam_released_evt = threading.Event()
        self._cam_released_evt.set()
        self._thread: Optional[threading.Thread] = None
        self._last_state = "OFF"
        self._last_error: Optional[str] = None
        self._hands_detected = 0
        self._fps = 0.0
        self._last_pose = ""
        self._frames_processed = 0
        self._engine: Optional[GestureStateEngine] = None

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": bool(self._active),
                "gesture_state": self._last_state if self._active else "OFF",
                "hands_detected": self._hands_detected if self._active else 0,
                "fps": round(self._fps, 1) if self._active else 0.0,
                "last_pose": self._last_pose if self._active else "",
                "frames_processed": self._frames_processed if self._active else 0,
                "paused_for_camera": bool(self._paused_for_external),
                "error": self._last_error,
            }

    def start(self, camera_index: Optional[int] = None) -> Dict[str, Any]:
        prev_thread = None
        with self._lock:
            if self._active and self._thread and self._thread.is_alive():
                return {"status": "success", "active": True, "gesture_state": self._last_state, "message": "Gesture mode is already active."}
            if self._thread and self._thread.is_alive():
                prev_thread = self._thread
        if prev_thread is not None:
            self._stop_evt.set()
            if self._frame_ready_evt is not None:
                self._frame_ready_evt.set()
            prev_thread.join(timeout=2.5)
        with self._lock:
            self._stop_evt.clear()
            self._paused_for_external = False
            self._last_error = None
            self._last_state = "READY"
            self._active = True

        # Fail fast if cv2 / mediapipe unavailable before spawning
        try:
            import cv2  # noqa: F401
            import mediapipe as mp  # noqa: F401
        except ImportError as exc:
            with self._lock:
                self._active = False
                self._last_state = "OFF"
                self._last_error = f"Missing dependency: {exc}"
            return {"status": "error", "active": False, "error": self._last_error}

        idx = int(camera_index if camera_index is not None else os.environ.get("UNLEASH_CAMERA_INDEX", "0"))
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(idx,),
            daemon=True,
            name="GesturePilotWorker",
        )
        self._thread.start()
        return {
            "status": "success",
            "active": True,
            "gesture_state": "READY",
            "message": "Hand gesture mode enabled. Point to move, tap to click or double-click, pinch to drag, two hands to zoom.",
        }

    def stop(self) -> Dict[str, Any]:
        t_ref = None
        evt_ref = None
        with self._lock:
            was_active = self._active
            self._active = False
            self._paused_for_external = False
            self._stop_evt.set()
            t_ref = self._thread
            evt_ref = self._frame_ready_evt
        if evt_ref is not None:
            evt_ref.set()
        if t_ref and t_ref.is_alive():
            t_ref.join(timeout=2.5)
        if self._engine is not None:
            rel = self._engine.release_drag_if_held()
            if rel:
                _dispatch_action_os(rel)
        with self._lock:
            self._last_state = "OFF"
            self._hands_detected = 0
            self._fps = 0.0
            self._last_pose = ""
            self._frames_processed = 0
        return {
            "status": "success",
            "active": False,
            "gesture_state": "OFF",
            "message": "Hand gesture mode stopped and webcam released." if was_active else "Hand gesture mode was already off.",
        }

    def toggle(self, active: Optional[bool] = None) -> Dict[str, Any]:
        target = (not self._active) if active is None else bool(active)
        return self.start() if target else self.stop()

    def pause_camera_briefly(self, timeout: float = 2.0) -> bool:
        """Temporarily releases the webcam handle so `inspect_webcam` / photo snap can use it."""
        with self._lock:
            if not self._active:
                return False
            self._paused_for_external = True
        self._cam_released_evt.wait(timeout=timeout)
        return True

    def resume_camera(self) -> None:
        with self._lock:
            self._paused_for_external = False

    def _run_loop(self, camera_index: int) -> None:
        import cv2
        import mediapipe as mp
        from mediapipe.tasks import python as mp_python
        from mediapipe.tasks.python import vision as mp_vision

        sw, sh = _get_screen_metrics()
        self._engine = GestureStateEngine(screen_w=sw, screen_h=sh)
        init_cx, init_cy = sw * 0.5, sh * 0.5
        try:
            from backend.core import gui_pilot
            gui_pilot._ensure_desktop_station()
            if os.name == "nt" and gui_pilot.user32 is not None:
                class _PT(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                pt = _PT()
                if gui_pilot.user32.GetCursorPos(ctypes.byref(pt)):
                    init_cx = float(_clamp(pt.x, 0, sw - 1))
                    init_cy = float(_clamp(pt.y, 0, sh - 1))
                    self._engine._cursor = (int(init_cx), int(init_cy))
                    self._engine._cur_fx = init_cx
                    self._engine._cur_fy = init_cy
        except Exception:
            pass

        detector = None
        use_gesture_recognizer = False
        cap = None
        grab_lock = threading.Lock()
        latest_frame = [None]
        grab_stop = threading.Event()
        grab_thread = None

        glide_lock = threading.Lock()
        glide_state = {
            "tx": init_cx,
            "ty": init_cy,
            "cx": init_cx,
            "cy": init_cy,
            "active": False,
        }

        def _cursor_glide_loop():
            """120 Hz cursor interpolator so 30 FPS webcam motion renders silky-smooth across desktop."""
            try:
                from backend.core import gui_pilot
                gui_pilot._ensure_desktop_station()
                u32 = gui_pilot.user32
            except Exception:
                gui_pilot = None
                u32 = None
            if u32 is None or os.name != "nt":
                return
            logged_move_err = False
            while self._active and not self._stop_evt.is_set() and not grab_stop.is_set():
                if not self._paused_for_external:
                    do_move = None
                    with glide_lock:
                        if glide_state["active"]:
                            dx = glide_state["tx"] - glide_state["cx"]
                            dy = glide_state["ty"] - glide_state["cy"]
                            dist = math.hypot(dx, dy)
                            if dist >= 0.50:
                                # Continuous glide across ~33ms frame interval (avoids stop-start burst per frame)
                                alpha = 0.22 if dist < 45.0 else (0.30 if dist < 160.0 else 0.44)
                                glide_state["cx"] += dx * alpha
                                glide_state["cy"] += dy * alpha
                                do_move = (int(round(glide_state["cx"])), int(round(glide_state["cy"])))
                            else:
                                glide_state["cx"] = glide_state["tx"]
                                glide_state["cy"] = glide_state["ty"]
                    if do_move is not None:
                        try:
                            ok_mv = u32.SetCursorPos(do_move[0], do_move[1])
                            if not ok_mv and gui_pilot is not None:
                                gui_pilot._ensure_desktop_station()
                                ok_mv = u32.SetCursorPos(do_move[0], do_move[1])
                                if not ok_mv and not logged_move_err:
                                    logged_move_err = True
                                    print(f"[Gesture] SetCursorPos({do_move[0]}, {do_move[1]}) failed (err={ctypes.GetLastError()})", flush=True)
                        except Exception:
                            pass
                time.sleep(0.008)

        grab_state = {"fails": 0, "opened_at": 0.0, "frames": 0, "black_streak": 0}
        msmf_retried = False
        used_dshow = False
        frame_ready_evt = threading.Event()
        self._frame_ready_evt = frame_ready_evt
        winmm_period_set = False
        if sys.platform == "win32":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                winmm_period_set = True
            except Exception:
                pass

        def _grab_loop(cap_obj):
            while not grab_stop.is_set() and not self._stop_evt.is_set() and not self._paused_for_external:
                ok_g, f_g = cap_obj.read()
                if ok_g and f_g is not None:
                    grab_state["fails"] = 0
                    grab_state["frames"] += 1
                    with grab_lock:
                        latest_frame[0] = f_g
                    frame_ready_evt.set()
                else:
                    grab_state["fails"] += 1
                    time.sleep(0.01)

        glide_thread = threading.Thread(target=_cursor_glide_loop, daemon=True, name="GestureCursorGlide")
        glide_thread.start()

        try:
            # Use lightweight HandLandmarker (skips redundant GestureRecognizer CNN; kinivi MLP + geometry classify poses)
            # num_hands=1 cuts CPU inference in half; 0.50/0.45 confidence eliminates jitter leaking into OneEuroFilter.
            model_path = ensure_hand_landmarker_model()
            opts = mp_vision.HandLandmarkerOptions(
                base_options=mp_python.BaseOptions(model_asset_path=str(model_path)),
                running_mode=mp_vision.RunningMode.VIDEO,
                num_hands=1,
                min_hand_detection_confidence=0.50,
                min_hand_presence_confidence=0.45,
                min_tracking_confidence=0.45,
            )
            detector = mp_vision.HandLandmarker.create_from_options(opts)
            use_gesture_recognizer = False

            # Preload trained NumPy dataset pose classifier on worker startup
            _get_pose_classifier()

            # On Windows 11, Media Foundation (CAP_MSMF) delivers locked ~30 FPS whereas DirectShow
            # frequently throttles USB UVC webcams down to 1 FPS sample timeouts.
            backend_flag = cv2.CAP_MSMF if sys.platform == "win32" else cv2.CAP_ANY
            t0 = time.perf_counter()
            last_t = t0
            last_ts_ms = 0
            frames_processed = 0
            logged_first_frame = False
            prev_log_state = "READY"
            last_state_hold_until = 0.0
            held_flash_state = ""

            while not self._stop_evt.is_set():
                if self._paused_for_external:
                    grab_stop.set()
                    if grab_thread is not None and grab_thread.is_alive():
                        grab_thread.join(timeout=1.0)
                    grab_thread = None
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                    with grab_lock:
                        latest_frame[0] = None
                    self._cam_released_evt.set()
                    time.sleep(0.06)
                    continue

                if cap is None:
                    if not msmf_retried:
                        msmf_params = (
                            [cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_NONE]
                            if sys.platform == "win32"
                            and hasattr(cv2, "CAP_PROP_HW_ACCELERATION")
                            and hasattr(cv2, "VIDEO_ACCELERATION_NONE")
                            else None
                        )
                        cap = (
                            cv2.VideoCapture(camera_index, backend_flag, msmf_params)
                            if msmf_params
                            else cv2.VideoCapture(camera_index, backend_flag)
                        )
                        if (not cap or not cap.isOpened()) and sys.platform == "win32":
                            if cap:
                                cap.release()
                            time.sleep(0.85)
                            cap = cv2.VideoCapture(camera_index, backend_flag)
                        if not cap or not cap.isOpened():
                            if cap:
                                cap.release()
                            fallback_flag = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
                            cap = cv2.VideoCapture(camera_index, fallback_flag)
                            used_dshow = True
                        else:
                            used_dshow = (backend_flag == getattr(cv2, "CAP_DSHOW", -1))
                    else:
                        # CAP_MSMF previously opened but failed read() (e.g. 0xC00D3704); fall back to DSHOW
                        fallback_flag = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
                        cap = cv2.VideoCapture(camera_index, fallback_flag)
                        used_dshow = True

                    if not cap or not cap.isOpened():
                        with self._lock:
                            self._last_error = f"Could not open webcam index {camera_index}."
                            self._active = False
                            self._last_state = "OFF"
                        break
                    # Only override properties on DSHOW/V4L2; CAP_MSMF already defaults to native 640x480@30fps
                    # and calling CAP_PROP_BUFFERSIZE/FPS post-open stalls MediaFoundation's OnReadSample pipeline.
                    if used_dshow or sys.platform != "win32":
                        try:
                            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                            cap.set(cv2.CAP_PROP_FPS, 30)
                            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        except Exception:
                            pass
                    grab_state["fails"] = 0
                    grab_state["frames"] = 0
                    grab_state["black_streak"] = 0
                    grab_state["opened_at"] = time.monotonic()
                    self._cam_released_evt.clear()
                    grab_stop.clear()
                    grab_thread = threading.Thread(target=_grab_loop, args=(cap,), daemon=True, name="GestureCamGrab")
                    grab_thread.start()

                with grab_lock:
                    frame_bgr = latest_frame[0]
                    latest_frame[0] = None
                    frame_ready_evt.clear()
                if frame_bgr is None:
                    no_frame_age = time.monotonic() - grab_state["opened_at"]
                    # Recover immediately if CAP_MSMF isOpened()==True yet OnReadSample returns errors (0xC00D3704)
                    if (not used_dshow) and (grab_state["frames"] == 0) and (grab_state["fails"] >= 20 or no_frame_age >= 3.0):
                        grab_stop.set()
                        if grab_thread is not None and grab_thread.is_alive():
                            grab_thread.join(timeout=1.0)
                        grab_thread = None
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                        if not msmf_retried:
                            msmf_retried = True
                            time.sleep(0.25)
                            continue
                    if (used_dshow or msmf_retried) and grab_state["frames"] == 0 and no_frame_age >= 5.5:
                        with self._lock:
                            self._last_error = (
                                "Webcam stream stalled (0 frames received). Check physical webcam shutter/key "
                                "or close other apps using the camera."
                            )
                            self._active = False
                            self._last_state = "OFF"
                        break
                    frame_ready_evt.wait(timeout=0.05)
                    continue

                now = time.perf_counter()
                dt = max(0.001, now - last_t)
                last_t = now
                fps_inst = 1.0 / dt

                # Detect dead/shuttered sensor (nearly all-zero buffer frames + slow DSHOW timeout)
                if float(frame_bgr.mean()) < 0.65:
                    grab_state["black_streak"] += 1
                    if grab_state["black_streak"] >= 4 and used_dshow and fps_inst < 2.5:
                        with self._lock:
                            self._last_error = (
                                "Webcam hardware is returning empty frames (MSMF 0xC00D3704 / 0 video packets). "
                                "Check your HP camera shutter/keyboard toggle or open Windows Camera app once to reset the sensor."
                            )
                            self._active = False
                            self._last_state = "OFF"
                        break
                else:
                    grab_state["black_streak"] = 0

                if frame_bgr.shape[1] > 320:
                    frame_bgr = cv2.resize(frame_bgr, (320, 240), interpolation=cv2.INTER_LINEAR)

                # Automatic low-light gain + gamma LUT (<2ms) strictly when both scene mean and highlights are dark
                try:
                    import numpy as _np
                    if float(frame_bgr[::8, ::8].mean()) < 34.0:
                        hi_val = float(_np.percentile(frame_bgr[::4, ::4], 99.0))
                        if hi_val < 135.0:
                            gain_s = min(14.0, 210.0 / max(12.0, hi_val))
                            lut = _np.clip(
                                (_np.arange(256, dtype=_np.float32) * gain_s / 255.0) ** 0.72 * 255.0,
                                0,
                                255,
                            ).astype(_np.uint8)
                            frame_bgr = cv2.LUT(frame_bgr, lut)
                except Exception:
                    pass

                frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=frame_rgb)
                raw_ts_ms = max(1, int((now - t0) * 1000.0))
                ts_ms = raw_ts_ms if raw_ts_ms > last_ts_ms else (last_ts_ms + 1)
                last_ts_ms = ts_ms
                if use_gesture_recognizer:
                    res = detector.recognize_for_video(mp_img, ts_ms)
                    external_poses = [
                        (str(g[0].category_name), float(g[0].score)) if g else ("", 0.0)
                        for g in (getattr(res, "gestures", None) or [])
                    ]
                else:
                    res = detector.detect_for_video(mp_img, ts_ms)
                    external_poses = None

                hands_lms = [
                    normalize_landmarks(hl)
                    for hl in (getattr(res, "hand_landmarks", None) or [])
                ]
                act = self._engine.step(hands_lms, t=now, external_poses=external_poses)
                frames_processed += 1
                if not logged_first_frame:
                    logged_first_frame = True
                    print(
                        f"[Gesture] Stream active ({'DSHOW' if used_dshow else 'MSMF'}, "
                        f"{frame_bgr.shape[1]}x{frame_bgr.shape[0]}, "
                        f"detector={'GestureRecognizer' if use_gesture_recognizer else 'HandLandmarker'})",
                        flush=True,
                    )

                # Feed 120Hz cursor glide target smoothly; dispatch discrete clicks/drags/zoom immediately
                if act.move_to is not None:
                    with glide_lock:
                        if not glide_state["active"]:
                            glide_state["cx"] = float(act.move_to[0])
                            glide_state["cy"] = float(act.move_to[1])
                            glide_state["active"] = True
                        glide_state["tx"] = float(act.move_to[0])
                        glide_state["ty"] = float(act.move_to[1])
                elif act.click is not None or act.right_click is not None:
                    pt_lock = act.click or act.right_click
                    with glide_lock:
                        glide_state["cx"] = float(pt_lock[0])
                        glide_state["cy"] = float(pt_lock[1])
                        glide_state["tx"] = float(pt_lock[0])
                        glide_state["ty"] = float(pt_lock[1])

                discrete_act = GestureAction(
                    state=act.state,
                    move_to=None,
                    left_down=act.left_down,
                    left_up=act.left_up,
                    click=act.click,
                    right_click=act.right_click,
                    scroll_notches=act.scroll_notches,
                    zoom_notches=act.zoom_notches,
                    hotkey=act.hotkey,
                )
                _dispatch_action_os(discrete_act)

                if act.state in (
                    "CLICK",
                    "DBL_CLICK",
                    "RIGHT_CLICK",
                    "ZOOM_IN",
                    "ZOOM_OUT",
                    "SWIPE_UP",
                    "SWIPE_DOWN",
                    "SWIPE_LEFT",
                    "SWIPE_RIGHT",
                ):
                    held_flash_state = act.state
                    last_state_hold_until = now + 0.45

                vis_state = held_flash_state if now < last_state_hold_until else act.state
                pose_tag = (
                    f"{external_poses[0][0]}:{external_poses[0][1]:.2f}"
                    if external_poses and external_poses[0][0]
                    else ""
                )
                if act.state != prev_log_state:
                    prev_log_state = act.state
                    print(
                        f"[Gesture] state={act.state} hands={len(hands_lms)} ext={pose_tag or 'none'} move={act.move_to}",
                        flush=True,
                    )
                with self._lock:
                    self._hands_detected = len(hands_lms)
                    self._fps = 0.85 * self._fps + 0.15 * fps_inst if self._fps > 0 else fps_inst
                    self._last_state = vis_state
                    self._last_pose = pose_tag
                    self._frames_processed = frames_processed
        except Exception as exc:
            print(f"[Gesture] Worker stopped with error: {exc}", flush=True)
            with self._lock:
                self._last_error = str(exc)
                self._active = False
                self._last_state = "OFF"
        finally:
            grab_stop.set()
            frame_ready_evt.set()
            if winmm_period_set:
                try:
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass
            if grab_thread is not None and grab_thread.is_alive():
                grab_thread.join(timeout=1.0)
            if glide_thread is not None and glide_thread.is_alive():
                glide_thread.join(timeout=0.5)
            if self._engine is not None:
                rel = self._engine.release_drag_if_held()
                if rel:
                    _dispatch_action_os(rel)
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            self._cam_released_evt.set()
            if detector is not None:
                try:
                    detector.close()
                except Exception:
                    pass
            with self._lock:
                self._active = False
                if not self._last_error:
                    self._last_state = "OFF"


_GESTURE_SERVICE = GesturePilotService()


def start_gesture_mode(camera_index: Optional[int] = None) -> Dict[str, Any]:
    return _GESTURE_SERVICE.start(camera_index=camera_index)


def stop_gesture_mode() -> Dict[str, Any]:
    return _GESTURE_SERVICE.stop()


def toggle_gesture_mode(active: Optional[bool] = None) -> Dict[str, Any]:
    return _GESTURE_SERVICE.toggle(active=active)


def get_gesture_status() -> Dict[str, Any]:
    return _GESTURE_SERVICE.get_status()


def pause_gesture_camera_for_capture() -> bool:
    return _GESTURE_SERVICE.pause_camera_briefly()


def resume_gesture_camera_after_capture() -> None:
    _GESTURE_SERVICE.resume_camera()

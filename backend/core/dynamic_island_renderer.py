"""
Dynamic Island HUD Renderer (Optional Pill Mode with Animated White Eyes)

Renders a 2x-supersampled per-pixel RGBA obsidian pill (`PIL.Image`) for `unleash_desktop_hud.py`:
- IDLE / Sleep: Slim black notch with calm U-shaped resting white eyes (`◡  ◡`) & slow breathing pulse.
- WARMING_UP: Animated `-  -` horizontal white dash eyes pulsing smoothly until Whisper/VAD calibration completes.
- LISTENING / THINKING / SPEAKING: Bright open blinking white eyes reacting dynamically to live `mic_energy`, scan motion, or `speech_energy`.
- DROP_FLASH: Crisp emerald highlight when dragging files/photos/videos onto the Island.
"""

from __future__ import annotations

import math
from typing import Tuple

from PIL import Image, ImageDraw

from backend.core.gyro_sphere_renderer import SphereVisualState


class DynamicIslandRenderer:
    """2x supersampled RGBA renderer for the black Dynamic Island with white animated eyes."""

    def __init__(self, width: int = 220, height: int = 58):
        self.width = int(width)
        self.height = int(height)
        self.ss_w = self.width * 2
        self.ss_h = self.height * 2

        self._phase = 0.0
        self._mic_smooth = 0.0
        self._speech_smooth = 0.0
        self._expand_smooth = 0.0  # 0.0 = compact sleeping pill, 1.0 = active/hovered expanded pill
        self._blink_timer = 2.8
        self._blink_dur = 0.0
        self._drop_flash = 0.0
        self._click_pop = 0.0

    def trigger_click_impulse(self) -> None:
        self._click_pop = 1.0

    def trigger_drop_flash(self) -> None:
        self._drop_flash = 1.0

    def get_pill_bounds_px(self, state: SphereVisualState) -> Tuple[int, int, int, int]:
        """Returns 1x `(left, top, right, bottom)` pill bounds for hit testing."""
        expanded = (
            state.hovered
            or state.mode in ("LISTENING", "THINKING", "SPEAKING", "WARMING_UP")
            or state.gesture_active
            or state.active_tasks_count > 0
            or self._drop_flash > 0.05
        )
        t = self._expand_smooth if self._expand_smooth > 0.01 else (1.0 if expanded else 0.0)
        pw = int(round((116 + 58 * t) * (self.width / 220.0)))
        ph = int(round((28 + 11 * t) * (self.height / 58.0)))
        cx = self.width // 2
        top = 4
        return (cx - pw // 2, top, cx + pw // 2, top + ph)

    def _step_physics(self, state: SphereVisualState, dt: float) -> None:
        dt = max(0.004, min(0.05, float(dt)))

        raw_mic = max(0.0, min(1.0, float(getattr(state, "mic_energy", 0.0) or 0.0)))
        raw_sp = max(0.0, min(1.0, float(getattr(state, "speech_energy", 0.0) or 0.0)))
        if state.mode == "SPEAKING" or not (state.mic_active or state.mode == "LISTENING"):
            raw_mic = 0.0

        self._mic_smooth += (raw_mic - self._mic_smooth) * min(1.0, dt * (16.0 if raw_mic > self._mic_smooth else 8.0))
        self._speech_smooth += (raw_sp - self._speech_smooth) * min(1.0, dt * (18.0 if raw_sp > self._speech_smooth else 9.0))

        is_awake = (
            state.hovered
            or state.mode in ("LISTENING", "THINKING", "SPEAKING", "WARMING_UP")
            or state.gesture_active
            or state.active_tasks_count > 0
            or self._drop_flash > 0.05
        )
        target_exp = 1.0 if is_awake else 0.0
        self._expand_smooth += (target_exp - self._expand_smooth) * min(1.0, dt * 11.0)

        speed = 2.6 if state.mode in ("SPEAKING", "THINKING") else (1.6 if is_awake else 0.85)
        self._phase += dt * speed

        if self._drop_flash > 0.001:
            self._drop_flash *= math.exp(-dt * 4.5)
        else:
            self._drop_flash = 0.0

        if self._click_pop > 0.001:
            self._click_pop *= math.exp(-dt * 10.0)
        else:
            self._click_pop = 0.0

        # Natural blink every ~2.8-4.5s while awake
        if is_awake and state.mode != "IDLE":
            self._blink_timer -= dt
            if self._blink_timer <= 0.0:
                self._blink_dur = 0.14
                self._blink_timer = 3.2 + 1.1 * abs(math.sin(self._phase * 1.3))
        if self._blink_dur > 0.0:
            self._blink_dur = max(0.0, self._blink_dur - dt)

    def render_frame(self, state: SphereVisualState, dt: float = 1 / 30.0) -> Image.Image:
        self._step_physics(state, dt)

        img = Image.new("RGBA", (self.ss_w, self.ss_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        t = self._expand_smooth
        pop_px = 6.0 * self._click_pop + (6.0 * self._mic_smooth if state.mic_active else 0.0) + (8.0 * self._speech_smooth if state.mode == "SPEAKING" else 0.0)
        pw = int(round(232 + 116 * t + pop_px))
        ph = int(round(56 + 22 * t + pop_px * 0.35))
        pw = min(self.ss_w - 8, pw)
        ph = min(self.ss_h - 12, ph)

        cx = self.ss_w // 2
        top = 8
        left = cx - pw // 2
        right = cx + pw // 2
        bottom = top + ph
        radius = ph // 2

        # Soft ambient drop shadow
        draw.rounded_rectangle(
            [left - 3, top + 2, right + 3, bottom + 6],
            radius=radius + 3,
            fill=(0, 0, 0, 95),
        )

        # Obsidian black Dynamic Island body
        draw.rounded_rectangle(
            [left, top, right, bottom],
            radius=radius,
            fill=(9, 10, 13, 248),
        )

        # Hairline status rim
        g_state = str(getattr(state, "gesture_state", "OFF") or "OFF").upper()
        if self._drop_flash > 0.1 or state.mode == "SPEAKING":
            rim_col = (110, 247, 198, 175)
        elif state.mode == "WARMING_UP":
            pulse = int(110 + 95 * (0.5 + 0.5 * math.sin(self._phase * 2.8)))
            rim_col = (56, 189, 248, pulse)
        elif state.gesture_active:
            if g_state == "DRAG":
                rim_col = (251, 191, 36, 200)   # Amber while grabbing/dragging clip
            elif g_state.startswith("ZOOM"):
                rim_col = (167, 139, 250, 190)  # Violet while two-hand zooming
            elif g_state == "PAUSED":
                rim_col = (148, 163, 184, 130)  # Muted slate when fist-paused
            else:
                rim_col = (34, 211, 238, 185)   # Crisp cyan while tracking hand
        elif state.mode == "LISTENING":
            rim_col = (16, 185, 129, 155)
        elif state.mode == "THINKING":
            rim_col = (96, 165, 250, 165)
        elif state.mic_active:
            rim_col = (16, 185, 129, 75)
        else:
            rim_col = (255, 255, 255, 36)
        draw.rounded_rectangle(
            [left, top, right, bottom],
            radius=radius,
            outline=rim_col,
            width=2,
        )

        # Animated White Eyes centered inside the Island
        cy = (top + bottom) // 2
        eye_sep = int(round(24 + 10 * t))
        is_sleeping = (
            state.mode == "IDLE"
            and not state.gesture_active
            and state.active_tasks_count == 0
            and self._drop_flash < 0.08
        )

        blink_scale = 0.18 if self._blink_dur > 0.0 else 1.0

        def _draw_capped_arc(box, start_deg: float, end_deg: float, fill_col, width_px: int):
            draw.arc(box, start=start_deg, end=end_deg, fill=fill_col, width=width_px)
            x0, y0, x1, y1 = box
            rx = (x1 - x0) * 0.5 - width_px * 0.45
            ry = (y1 - y0) * 0.5 - width_px * 0.45
            mcx = (x0 + x1) * 0.5
            mcy = (y0 + y1) * 0.5
            cap_r = max(1.5, width_px * 0.48)
            for deg in (start_deg, end_deg):
                rad = math.radians(deg)
                px = mcx + rx * math.cos(rad)
                py = mcy + ry * math.sin(rad)
                draw.ellipse([px - cap_r, py - cap_r, px + cap_r, py + cap_r], fill=fill_col)

        if state.mode == "WARMING_UP":
            # Animated `-  -` horizontal dash eyes while models & mic calibrate
            for idx, sx in enumerate((-eye_sep, eye_sep)):
                wave = 0.5 + 0.5 * math.sin(self._phase * 3.4 - idx * 1.1)
                ex = cx + sx
                dw = int(round(12 + 3 * wave))
                dh = 3
                alpha = int(155 + 95 * wave)
                draw.rounded_rectangle(
                    [ex - dw, cy - dh, ex + dw, cy + dh],
                    radius=dh,
                    fill=(235, 245, 255, alpha),
                )
            # Subtle cyan warming dot on left
            dot_r = 6
            dx = left + 22
            dot_a = int(120 + 110 * (0.5 + 0.5 * math.sin(self._phase * 3.4)))
            draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(56, 189, 248, dot_a))

        elif is_sleeping and not state.hovered:
            # Calm U-shaped closed white eyes (gentle breathing) while not listening
            breathe = 1.2 * math.sin(self._phase * 1.4)
            arc_w = 13
            arc_h = 11
            for sx in (-eye_sep, eye_sep):
                ex = cx + sx
                ey = cy + int(round(breathe)) - 2
                _draw_capped_arc(
                    [ex - arc_w, ey - arc_h, ex + arc_w, ey + arc_h],
                    10,
                    170,
                    (235, 240, 248, 220),
                    4,
                )

            # Subtle status dot on left side of pill when Mic armed in standby
            if state.mic_active:
                dot_r = 4
                dx = left + 20
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(16, 185, 129, 145))

        else:
            # Awake open white eyes (LISTENING / THINKING / SPEAKING / HOVERED)
            look_x = 0.0
            look_y = 0.0
            tilt_y = 0.0
            eye_w = 13.0 + 2.0 * t
            eye_h = (15.0 + 3.0 * t) * blink_scale

            if state.mode == "THINKING":
                look_x = 6.5 * math.sin(self._phase * 2.3)
                eye_h *= 0.85
            elif state.mode == "SPEAKING":
                bounce = 5.5 * self._speech_smooth + 2.0 * math.sin(self._phase * 4.0)
                eye_w += 2.2 * self._speech_smooth
                eye_h += bounce
                look_y = -1.2 * self._speech_smooth
            elif state.mode == "LISTENING":
                # Lean slightly toward the right ear while actively listening
                lean_wave = 1.5 * math.sin(self._phase * 2.0)
                look_x = 12.0 + lean_wave
                tilt_y = 2.4
                mic_boost = 3.8 * self._mic_smooth + 1.0 * math.sin(self._phase * 2.2)
                eye_w += 1.2 * self._mic_smooth
                eye_h += mic_boost

            ew = max(6, int(round(eye_w)))
            eh = max(3, int(round(eye_h)))
            for idx_e, sx in enumerate((-eye_sep, eye_sep)):
                ex = cx + sx + int(round(look_x))
                ey = cy + int(round(look_y + (-tilt_y if idx_e == 0 else tilt_y)))
                draw.rounded_rectangle(
                    [ex - ew, ey - eh, ex + ew, ey + eh],
                    radius=min(ew, eh),
                    fill=(252, 253, 255, 250),
                )

            # Cute little cupped ear + small listening hand on the right side when LISTENING
            if state.mode == "LISTENING":
                ear_bob = int(round(1.2 * math.sin(self._phase * 2.6)))
                ear_x = cx + eye_sep + int(round(look_x)) + ew + 24
                ear_y = cy + ear_bob
                # Outer white cupped ear curve facing right `)`
                _draw_capped_arc(
                    [ear_x - 11, ear_y - 14, ear_x + 11, ear_y + 12],
                    -78,
                    78,
                    (246, 249, 255, 245),
                    5,
                )
                # Delicate inner ear fold
                _draw_capped_arc(
                    [ear_x - 5, ear_y - 7, ear_x + 5, ear_y + 5],
                    -60,
                    65,
                    (210, 224, 245, 210),
                    3,
                )
                # Tiny cupped white hand tucked behind/under the right ear
                hx = ear_x + 7
                hy = ear_y + 11
                draw.ellipse([hx - 7, hy - 5, hx + 6, hy + 6], fill=(242, 247, 255, 240))
                # Small fingertips curving up toward ear rim
                for fx, fy, fr in ((4, -7, 3), (7, -3, 3), (8, 2, 2.5)):
                    draw.ellipse(
                        [hx + fx - fr, hy + fy - fr, hx + fx + fr, hy + fy + fr],
                        fill=(242, 247, 255, 240),
                    )
                if self._mic_smooth > 0.06:
                    wave_a = int(120 + 110 * self._mic_smooth)
                    _draw_capped_arc(
                        [ear_x + 8, ear_y - 18, ear_x + 24, ear_y + 14],
                        -45,
                        45,
                        (110, 247, 198, wave_a),
                        3,
                    )

            # Subtle status dot on left side of pill when Mic ON, Thinking, or Speaking
            if state.mode == "SPEAKING" or self._drop_flash > 0.25:
                dot_r = 7
                dx = left + 24
                dot_a = int(195 + 60 * (0.5 + 0.5 * math.sin(self._phase * 4.0)))
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(110, 247, 198, dot_a))
            elif state.mic_active or state.mode == "LISTENING":
                dot_r = 7
                dx = left + 24
                dot_a = int(190 + 65 * (0.5 + 0.5 * math.sin(self._phase * 3.0)))
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(16, 185, 129, dot_a))
            elif state.mode == "THINKING":
                dot_r = 7
                dx = left + 24
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(96, 165, 250, 235))

            # Right-side hand-tracking indicator dot when Gesture Mode is active
            if state.gesture_active and state.mode != "LISTENING":
                gx = right - 24
                g_col = (
                    (251, 191, 36, 240) if g_state == "DRAG"
                    else (167, 139, 250, 235) if g_state.startswith("ZOOM")
                    else (148, 163, 184, 190) if g_state == "PAUSED"
                    else (34, 211, 238, 235)
                )
                draw.ellipse([gx - 6, cy - 6, gx + 6, cy + 6], fill=g_col)
                draw.ellipse([gx - 10, cy - 10, gx + 10, cy + 10], outline=(g_col[0], g_col[1], g_col[2], 105), width=2)

        # Subtle amber proposal dot when Cognitive Core has pending proposals (visible in sleep & awake modes)
        if int(getattr(state, "pending_proposals_count", 0) or 0) > 0:
            px = right - 18
            py = top + 14
            pulse_a = int(190 + 65 * (0.5 + 0.5 * math.sin(self._phase * 2.6)))
            draw.ellipse([px - 7, py - 7, px + 7, py + 7], fill=(251, 191, 36, pulse_a))
            draw.ellipse([px - 10, py - 10, px + 10, py + 10], outline=(245, 158, 11, 120), width=2)

        resample = getattr(Image, "Resampling", Image).LANCZOS
        return img.resize((self.width, self.height), resample)

"""
Dynamic Island HUD Renderer (Optional Pill Mode with Animated White Eyes)

Renders a 2x-supersampled per-pixel RGBA obsidian pill (`PIL.Image`) for `jarvis_desktop_hud.py`:
- IDLE / Sleep: Slim black notch with gently closed sleeping white eyes (`︶  ︶`) & slow breathing pulse.
- WARMING_UP: Animated `-  -` horizontal white dash eyes pulsing smoothly until Whisper/VAD calibration completes.
- LISTENING: Expands smoothly with wide blinking white eyes reactive to live `mic_energy` + emerald dot.
- THINKING: Open eyes scan smoothly left-right with sapphire border shimmer.
- SPEAKING: Expressive upside-down rounded U happy eyes (`◠  ◠`) bouncing dynamically with live `speech_energy`.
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
            or state.mic_active
            or state.mode in ("LISTENING", "THINKING", "SPEAKING")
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
            or state.mic_active
            or state.mode in ("LISTENING", "THINKING", "SPEAKING", "WARMING_UP")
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
        if self._drop_flash > 0.1 or state.mode == "SPEAKING":
            rim_col = (110, 247, 198, 175)
        elif state.mode == "WARMING_UP":
            pulse = int(110 + 95 * (0.5 + 0.5 * math.sin(self._phase * 2.8)))
            rim_col = (56, 189, 248, pulse)
        elif state.mic_active or state.mode == "LISTENING":
            rim_col = (16, 185, 129, 155)
        elif state.mode == "THINKING":
            rim_col = (96, 165, 250, 165)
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
            and not state.mic_active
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

        if state.mode == "WARMING_UP" and not state.mic_active:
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
            # Sleeping closed white arcs (gentle breathing)
            breathe = 1.2 * math.sin(self._phase * 1.4)
            arc_w = 15
            arc_h = 8
            for sx in (-eye_sep, eye_sep):
                ex = cx + sx
                ey = cy + int(round(breathe))
                _draw_capped_arc(
                    [ex - arc_w, ey - arc_h, ex + arc_w, ey + arc_h],
                    15,
                    165,
                    (235, 240, 248, 210),
                    4,
                )

        elif state.mode == "SPEAKING" or self._drop_flash > 0.25:
            # Happy rotated upside-down U-shaped eyes (`◠  ◠`) — smooth rounded arches, not sharp `^`
            bounce = 5.0 * self._speech_smooth + 2.0 * abs(math.sin(self._phase * 3.6))
            uw = 16
            uh = int(round(12 + bounce))
            y_shift = -int(round(bounce * 0.25)) + 4
            for sx in (-eye_sep, eye_sep):
                ex = cx + sx
                ey = cy + y_shift
                _draw_capped_arc(
                    [ex - uw, ey - uh, ex + uw, ey + uh],
                    192,
                    348,
                    (252, 253, 255, 252),
                    6,
                )
            dot_r = 7
            dx = left + 24
            dot_a = int(190 + 65 * (0.5 + 0.5 * math.sin(self._phase * 4.0)))
            draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(110, 247, 198, dot_a))

        else:
            # Awake open white eyes (LISTENING / THINKING / HOVERED)
            look_x = 0.0
            look_y = 0.0
            eye_w = 13.0 + 2.0 * t
            eye_h = (15.0 + 3.0 * t) * blink_scale

            if state.mode == "THINKING":
                look_x = 6.5 * math.sin(self._phase * 2.3)
                eye_h *= 0.85
            elif state.mic_active or state.mode == "LISTENING":
                mic_boost = 4.2 * self._mic_smooth + 1.2 * math.sin(self._phase * 2.2)
                eye_w += 1.5 * self._mic_smooth
                eye_h += mic_boost

            ew = max(6, int(round(eye_w)))
            eh = max(3, int(round(eye_h)))
            for sx in (-eye_sep, eye_sep):
                ex = cx + sx + int(round(look_x))
                ey = cy + int(round(look_y))
                draw.rounded_rectangle(
                    [ex - ew, ey - eh, ex + ew, ey + eh],
                    radius=min(ew, eh),
                    fill=(252, 253, 255, 250),
                )

            # Subtle status dot on left side of pill when Mic ON or Thinking
            if state.mic_active or state.mode == "LISTENING":
                dot_r = 7
                dx = left + 24
                dot_a = int(190 + 65 * (0.5 + 0.5 * math.sin(self._phase * 3.0)))
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(16, 185, 129, dot_a))
            elif state.mode == "THINKING":
                dot_r = 7
                dx = left + 24
                draw.ellipse([dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r], fill=(96, 165, 250, 235))

        resample = getattr(Image, "Resampling", Image).LANCZOS
        return img.resize((self.width, self.height), resample)

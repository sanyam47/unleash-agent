"""
On-Demand Click-Through Screen Pointer Overlay (Milestone A).

Only appears when the user explicitly asks to locate / highlight something on screen
(e.g. "where is X?", "show me where to click"). Stays 100% hidden during normal clicks.

Features:
- Pure Pillow RGBA renderer (`render_pointer_overlay_image`) testable headless on any OS.
- Native Win32 `UpdateLayeredWindow` overlay with `WS_EX_LAYERED | WS_EX_TRANSPARENT |
  WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` (100% click-through, zero focus theft).
- Smooth fade-in -> subtle pulse -> fade-out lifecycle; auto-clears GDI resources cleanly.
- Semantic UIA target lookup reusing `gui_pilot.get_ui_state_snapshot()` and
  `gui_pilot._match_uia_element_semantic()` (inherits dotted acronym & emoji matching).
"""

from __future__ import annotations

import math
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

_POINTER_LOCK = threading.RLock()
_ACTIVE_STOP = threading.Event()
_ACTIVE_STATE: Dict[str, Any] = {
    "active": False,
    "label": "",
    "target_x": 0,
    "target_y": 0,
    "started_at": 0.0,
    "duration_sec": 0.0,
}


def get_pointer_status() -> Dict[str, Any]:
    with _POINTER_LOCK:
        return dict(_ACTIVE_STATE)


def dismiss_screen_pointer() -> Dict[str, Any]:
    _ACTIVE_STOP.set()
    with _POINTER_LOCK:
        _ACTIVE_STATE["active"] = False
    return {"status": "dismissed"}


def _clamp_alpha(value: float) -> int:
    return max(0, min(255, int(round(value))))


def render_pointer_overlay_image(
    width: int,
    height: int,
    target_x: int,
    target_y: int,
    label: str = "",
    *,
    alpha_scale: float = 1.0,
    pulse_phase: float = 0.0,
    box_rect: Optional[Tuple[int, int, int, int]] = None,
) -> Image.Image:
    """
    Renders a sleek, transparent RGBA pointer overlay image (`width x height`)
    with a glowing target highlight, directional arrow, and clamped dark pill tooltip.
    Coordinates `(target_x, target_y)` and `box_rect=(left, top, right, bottom)` are
    local to the overlay image.
    """
    w = max(64, int(width))
    h = max(64, int(height))
    a_scale = max(0.0, min(1.0, float(alpha_scale)))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if a_scale <= 0.01:
        return img

    draw = ImageDraw.Draw(img)
    tx = max(8, min(w - 8, int(target_x)))
    ty = max(8, min(h - 8, int(target_y)))

    accent_rgb = (56, 189, 248)  # Crisp sky-blue signal accent
    glow_rgb = (125, 211, 252)
    pulse = 0.5 + 0.5 * math.sin(pulse_phase * 4.5)

    # 1. Target bounding box (if UIA rect provided) or concentric glowing ring
    if box_rect and len(box_rect) == 4:
        bl, bt, br, bb = [int(v) for v in box_rect]
        bl = max(4, min(w - 8, bl - 4))
        bt = max(4, min(h - 8, bt - 4))
        br = max(bl + 12, min(w - 4, br + 4))
        bb = max(bt + 12, min(h - 4, bb + 4))
        draw.rounded_rectangle(
            [bl - 3, bt - 3, br + 3, bb + 3],
            radius=10,
            outline=(*glow_rgb, _clamp_alpha((70 + 60 * pulse) * a_scale)),
            width=4,
        )
        draw.rounded_rectangle(
            [bl, bt, br, bb],
            radius=8,
            outline=(*accent_rgb, _clamp_alpha(235 * a_scale)),
            width=2,
        )
    else:
        outer_r = int(round(20 + 6 * pulse))
        draw.ellipse(
            [tx - outer_r, ty - outer_r, tx + outer_r, ty + outer_r],
            outline=(*glow_rgb, _clamp_alpha((95 + 75 * pulse) * a_scale)),
            width=4,
        )
        draw.ellipse(
            [tx - 12, ty - 12, tx + 12, ty + 12],
            outline=(*accent_rgb, _clamp_alpha(240 * a_scale)),
            width=3,
        )
    draw.ellipse(
        [tx - 4, ty - 4, tx + 4, ty + 4],
        fill=(255, 255, 255, _clamp_alpha(250 * a_scale)),
    )

    # 2. Smart arrow origin (stays safely inside overlay bounds)
    dx = -110 if tx > w * 0.62 else 110
    dy = -85 if ty > h * 0.35 else 85
    sx = max(24, min(w - 24, tx + dx))
    sy = max(24, min(h - 24, ty + dy))

    # Stop shaft slightly short of target center so the arrowhead lands cleanly on rim
    vx, vy = tx - sx, ty - sy
    dist = math.hypot(vx, vy) or 1.0
    ux, uy = vx / dist, vy / dist
    end_x = tx - ux * 16.0
    end_y = ty - uy * 16.0

    # Soft glow under shaft + crisp main shaft
    draw.line([(sx, sy), (end_x, end_y)], fill=(*glow_rgb, _clamp_alpha(85 * a_scale)), width=8)
    draw.line([(sx, sy), (end_x, end_y)], fill=(*accent_rgb, _clamp_alpha(245 * a_scale)), width=3)

    # Arrowhead triangle
    px, py = -uy, ux
    head_len = 14.0
    head_half = 7.0
    tip = (end_x + ux * 6.0, end_y + uy * 6.0)
    left_pt = (end_x - ux * head_len + px * head_half, end_y - uy * head_len + py * head_half)
    right_pt = (end_x - ux * head_len - px * head_half, end_y - uy * head_len - py * head_half)
    draw.polygon([tip, left_pt, right_pt], fill=(*accent_rgb, _clamp_alpha(250 * a_scale)))

    # 3. Clean dark pill tooltip near shaft origin
    clean_lbl = str(label or "").strip()[:64]
    if clean_lbl:
        font = ImageFont.load_default()
        try:
            bbox = draw.textbbox((0, 0), clean_lbl, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
        except Exception:
            tw, th = len(clean_lbl) * 6, 12
        pad_x, pad_y = 12, 8
        pill_w = tw + pad_x * 2
        pill_h = th + pad_y * 2
        pl = int(max(6, min(w - pill_w - 6, sx - pill_w // 2)))
        pt = int(max(6, min(h - pill_h - 6, sy - pill_h - 6 if dy < 0 else sy + 6)))
        draw.rounded_rectangle(
            [pl, pt, pl + pill_w, pt + pill_h],
            radius=pill_h // 2,
            fill=(15, 18, 24, _clamp_alpha(238 * a_scale)),
            outline=(*accent_rgb, _clamp_alpha(180 * a_scale)),
            width=1,
        )
        draw.text(
            (pl + pad_x, pt + pad_y),
            clean_lbl,
            font=font,
            fill=(244, 244, 245, _clamp_alpha(255 * a_scale)),
        )

    return img


def _run_win32_overlay(
    target_x: int,
    target_y: int,
    label: str,
    duration_sec: float,
    box_rect: Optional[Tuple[int, int, int, int]],
    stop_event: threading.Event,
) -> None:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    WS_POPUP = 0x80000000
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOPMOST = 0x00000008
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TOOLWINDOW = 0x00000080
    ULW_ALPHA = 0x02
    AC_SRC_OVER = 0x00
    AC_SRC_ALPHA = 0x01
    SW_SHOWNOACTIVATE = 4

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    # Small bounded overlay centered around target keeps rendering <4ms & avoids giant full-screen DIBs
    ow, oh = 440, 320
    ox = int(target_x) - ow // 2
    oy = int(target_y) - oh // 2
    local_box = None
    if box_rect and len(box_rect) == 4:
        local_box = (box_rect[0] - ox, box_rect[1] - oy, box_rect[2] - ox, box_rect[3] - oy)

    hinst = kernel32.GetModuleHandleW(None)
    hwnd = user32.CreateWindowExW(
        WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        "STATIC",
        "UnleashScreenPointer",
        WS_POPUP,
        ox,
        oy,
        ow,
        oh,
        0,
        0,
        hinst,
        None,
    )
    if not hwnd:
        return

    screen_dc = user32.GetDC(0)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    hbmp = None
    try:
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = ow
        bmi.biHeight = -oh  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        old_bmp = gdi32.SelectObject(mem_dc, hbmp)

        pt_dst = POINT(ox, oy)
        sz = SIZE(ow, oh)
        pt_src = POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        t_start = time.monotonic()
        dur = max(0.8, min(30.0, float(duration_sec)))
        while not stop_event.is_set():
            elapsed = time.monotonic() - t_start
            if elapsed >= dur:
                break
            if elapsed < 0.25:
                a_scale = elapsed / 0.25
            elif elapsed > dur - 0.6:
                a_scale = max(0.0, (dur - elapsed) / 0.6)
            else:
                a_scale = 1.0

            pil_img = render_pointer_overlay_image(
                ow, oh, ow // 2, oh // 2, label=label,
                alpha_scale=a_scale, pulse_phase=elapsed, box_rect=local_box,
            )
            # Convert RGBA -> premultiplied BGRA for UpdateLayeredWindow (AC_SRC_ALPHA)
            pre = pil_img.convert("RGBa")
            r, g, b, a = pre.split()
            raw = Image.merge("RGBA", (b, g, r, a)).tobytes()
            ctypes.memmove(bits, raw, len(raw))
            user32.UpdateLayeredWindow(
                hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
                mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA,
            )
            stop_event.wait(0.04)

        gdi32.SelectObject(mem_dc, old_bmp)
    finally:
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if screen_dc:
            user32.ReleaseDC(0, screen_dc)
        if hwnd:
            user32.DestroyWindow(hwnd)
        with _POINTER_LOCK:
            _ACTIVE_STATE["active"] = False


def show_screen_pointer(
    target_x: int,
    target_y: int,
    label: str = "",
    duration_sec: float = 6.0,
    box_rect: Optional[Tuple[int, int, int, int]] = None,
) -> Dict[str, Any]:
    """Displays a click-through glowing arrow + tooltip pointing to `(target_x, target_y)`."""
    if os.name != "nt":
        return {
            "status": "unsupported_os",
            "target_x": int(target_x),
            "target_y": int(target_y),
            "label": label,
        }

    # Cancel any previous overlay cleanly before showing a new one
    _ACTIVE_STOP.set()
    stop_ev = threading.Event()
    globals()["_ACTIVE_STOP"] = stop_ev

    with _POINTER_LOCK:
        _ACTIVE_STATE.update({
            "active": True,
            "label": str(label or ""),
            "target_x": int(target_x),
            "target_y": int(target_y),
            "started_at": time.time(),
            "duration_sec": float(duration_sec),
        })

    t = threading.Thread(
        target=_run_win32_overlay,
        args=(int(target_x), int(target_y), str(label or ""), float(duration_sec), box_rect, stop_ev),
        daemon=True,
        name="UnleashScreenPointer",
    )
    t.start()
    return {
        "status": "showing",
        "target_x": int(target_x),
        "target_y": int(target_y),
        "label": str(label or ""),
        "duration_sec": float(duration_sec),
    }


def locate_and_point_ui_target(
    target_desc: str,
    label: str = "",
    window_title: Optional[str] = None,
    duration_sec: float = 6.0,
) -> Dict[str, Any]:
    """
    Finds a visible UI element semantically via Windows UIA (`gui_pilot`) and draws
    the click-through glowing pointer arrow directly onto it without clicking anything.
    """
    query = str(target_desc or "").strip()
    if not query:
        return {"status": "error", "error": "No target description provided."}

    try:
        from backend.core.gui_pilot import get_ui_state_snapshot, _match_uia_element_semantic
        snap = get_ui_state_snapshot(window_title=window_title, limit=60) or {}
        elements = snap.get("elements") or []
        el, score, strategy = _match_uia_element_semantic(query, elements)
    except Exception as exc:
        return {"status": "error", "error": f"UIA lookup failed: {exc}"}

    if not el or el.get("x") is None or el.get("y") is None:
        return {
            "status": "not_found",
            "target": query,
            "window": snap.get("window_title", ""),
            "elements_scanned": len(elements),
        }

    tx, ty = int(el["x"]), int(el["y"])
    disp = str(label or el.get("name") or query).strip()[:64]
    rect = None
    if all(el.get(k) is not None for k in ("left", "top", "right", "bottom")):
        rect = (int(el["left"]), int(el["top"]), int(el["right"]), int(el["bottom"]))

    show_res = show_screen_pointer(tx, ty, label=disp, duration_sec=duration_sec, box_rect=rect)
    return {
        "status": "found",
        "target": query,
        "matched_name": str(el.get("name") or ""),
        "score": round(float(score), 3),
        "strategy": strategy,
        "x": tx,
        "y": ty,
        "overlay": show_res,
    }

"""
Unified Morphing Expanded Pill for the Dynamic Island HUD (2x-Supersampled PIL Pill UI).

UX Rules:
- Single rounded obsidian Dynamic Island (`372px` wide, `radius=26`) expanding in-place at top-center.
- Zero square Tkinter buttons/borders: outer pill rim, `Studio` / `Mic ON` chips, chat input capsule,
  dropped photo/file card, and circular `↑` send button are all rendered smoothly with PIL + Canvas.
- Bare tap expands minimally (`108px` tall) to reveal the sleek silent chat bar.
- Drag & Drop ANY file/photo onto EITHER compact or expanded pill (`WM_DROPFILES` hooked on both):
  * Renders an inline photo thumbnail or file chip inside the expanded pill.
  * Docs/Photos -> Hybrid Memory (`/api/memory/vector-kv/ingest_file`)
  * Video/Audio -> attaches path for deterministic `media_edit`.
- Typed prompt -> calls `/api/chat/send` with `speak_reply=False` (silent text reply inside pill!).
"""

from __future__ import annotations

import json
import math
import mimetypes
import os
from pathlib import Path
import queue
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid

DOC_PHOTO_EXTS = {
    ".pdf", ".docx", ".pptx", ".txt", ".md", ".csv", ".json",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp",
}
PHOTO_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
MEDIA_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".mp3", ".wav", ".m4a"}


def _multipart_upload(url: str, field_name: str, file_path: Path, timeout: float = 35.0) -> Dict[str, Any]:
    boundary = f"----UnleashHUD{uuid.uuid4().hex}"
    mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    file_bytes = file_path.read_bytes()
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = head + file_bytes + tail
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class IslandChatDrawer:
    """Thread-isolated rounded obsidian Dynamic Island expanded pill anchored at top-center."""

    def __init__(
        self,
        backend_url: str = "http://127.0.0.1:8001",
        on_toggle_mic: Optional[Callable[[], None]] = None,
        on_toggle_gesture: Optional[Callable[[], None]] = None,
        on_open_studio: Optional[Callable[[], None]] = None,
        on_expand_change: Optional[Callable[[bool], None]] = None,
    ):
        self.backend_url = backend_url.rstrip("/")
        self.on_toggle_mic = on_toggle_mic
        self.on_toggle_gesture = on_toggle_gesture
        self.on_open_studio = on_open_studio
        self.on_expand_change = on_expand_change

        self._q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._visible = False
        self._anchor = (500, 4)
        self._attached_file: Optional[str] = None
        self._has_ingested_docs = False
        self._messages: List[Dict[str, str]] = []
        self._display_count = 0
        self._busy = False
        self._thinking = False
        self._mic_active = False
        self._gesture_active = False
        self._gesture_state = "OFF"
        self._mode = "IDLE"
        self._thumb_photo = None
        self._bg_photo = None
        self._wndproc_ref = None
        self._orig_wndproc = None

        self._thread = threading.Thread(target=self._tk_main, daemon=True, name="IslandChatDrawer")
        self._thread.start()

    @property
    def visible(self) -> bool:
        return self._visible

    def set_anchor(self, center_x: int, top_y: int) -> None:
        self._anchor = (int(center_x), int(top_y))
        self._q.put(("anchor", self._anchor))

    def set_mic_state(self, active: bool) -> None:
        val = bool(active)
        if val != self._mic_active:
            self._mic_active = val
            self._q.put(("mic", val))

    def set_visual_mode(self, mode: str) -> None:
        norm = str(mode or "IDLE").upper()
        if norm != self._mode:
            self._mode = norm
            self._q.put(("mode", norm))

    def set_gesture_state(self, active: bool, state: str = "OFF") -> None:
        act = bool(active)
        st = str(state or ("READY" if act else "OFF")).upper()
        if act != self._gesture_active or st != self._gesture_state:
            self._gesture_active = act
            self._gesture_state = st
            self._q.put(("gesture", (act, st)))

    def show(self) -> None:
        self._visible = True
        if self.on_expand_change:
            try:
                self.on_expand_change(True)
            except Exception:
                pass
        self._q.put(("show", None))

    def hide(self) -> None:
        if not self._visible:
            return
        self._visible = False
        self._q.put(("hide", None))
        if self.on_expand_change:
            try:
                self.on_expand_change(False)
            except Exception:
                pass

    def toggle(self) -> None:
        if self._visible:
            self.hide()
        else:
            self.show()

    def handle_dropped_files(self, paths: List[str]) -> None:
        if not paths:
            return
        self.show()
        threading.Thread(target=self._process_drops_worker, args=(list(paths),), daemon=True).start()

    def _process_drops_worker(self, paths: List[str]) -> None:
        for raw_p in paths:
            p = Path(raw_p)
            if not p.exists() or not p.is_file():
                continue
            ext = p.suffix.lower()
            is_photo = ext in PHOTO_EXTS
            if is_photo:
                self._attached_file = str(p)
                self._q.put(("drop_preview", {"path": str(p), "name": p.name, "kind": "photo", "badge": "Indexing photo..."}))
            elif ext in DOC_PHOTO_EXTS:
                self._q.put(("drop_preview", {"path": str(p), "name": p.name, "kind": "doc", "badge": "Indexing -> Memory..."}))
            elif ext in MEDIA_EXTS:
                self._attached_file = str(p)
                self._q.put(("drop_preview", {"path": str(p), "name": p.name, "kind": "media", "badge": "Attached for edit"}))
            else:
                self._attached_file = str(p)
                self._q.put(("drop_preview", {"path": str(p), "name": p.name, "kind": "file", "badge": "Attached file"}))

            if ext in DOC_PHOTO_EXTS:
                try:
                    t_req = urllib.request.Request(
                        f"{self.backend_url}/api/memory/vector-kv/toggle",
                        data=json.dumps({"enabled": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(t_req, timeout=8.0).read()
                    res = _multipart_upload(f"{self.backend_url}/api/memory/vector-kv/ingest_file", "file", p)
                    slots = res.get("added_chunks", 0)
                    self._has_ingested_docs = True
                    badge = f"In Hybrid Memory (+{slots} slots)"
                    self._q.put(("drop_badge", badge))
                    self._append_msg("assistant", f"Loaded {p.name} (+{slots} memory slots). Ask silently anytime!")
                except Exception as exc:
                    self._q.put(("drop_badge", "Drop failed"))
                    self._append_msg("system", f"Could not ingest {p.name}: {exc}")
            elif ext in MEDIA_EXTS:
                self._q.put(("attach", p.name))
                self._append_msg("assistant", f"Ready: {p.name}. Ask e.g. 'trim 0-15s' or 'crop 9:16 vertical'.")
            else:
                self._q.put(("attach", p.name))
                self._append_msg("assistant", f"Attached {p.name}. Ask anything about it silently.")

    def _append_msg(self, role: str, text: str) -> None:
        self._display_count += 1
        self._q.put(("msg", (role, text)))

    def _send_prompt_worker(self, text: str) -> None:
        if self._busy:
            return
        self._busy = True
        self._thinking = True
        self._q.put(("busy", True))
        try:
            prompt_to_send = text
            if self._attached_file:
                prompt_to_send = f"{text}\n\n[Attached file path: {self._attached_file}]"
            self._messages.append({"role": "user", "content": prompt_to_send})
            payload = {
                "model": "unleash-qlora:latest",
                "messages": self._messages[-8:],
                "use_rag": False,
                "use_vector_kv": bool(self._has_ingested_docs),
                "memory_mode": "hybrid" if self._has_ingested_docs else "rag",
                "agentic": bool(self._attached_file),
                "speak_reply": False,  # Typed input -> silent text reply inside expanded pill!
                "is_voice": False,
            }
            try:
                req = urllib.request.Request(
                    f"{self.backend_url}/api/chat/send",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=90.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                reply = str(data.get("reply") or "").strip() or "(Done)"
                if data.get("dashboard_url"):
                    full_u = data["dashboard_url"] if str(data["dashboard_url"]).startswith("http") else f"{self.backend_url}{data['dashboard_url']}"
                    try:
                        import webbrowser
                        webbrowser.open(full_u)
                    except Exception:
                        pass
                    reply += f"\n[Dashboard opened: {full_u}]"
            except urllib.error.URLError:
                # Server/Ollama wasn't online yet -> auto-start silently in background & answer directly now
                threading.Thread(
                    target=lambda: __import__("backend.scripts.launch_app_silent", fromlist=["ensure_backend_running"]).ensure_backend_running(),
                    daemon=True,
                ).start()
                reply = self._local_offline_fallback(prompt_to_send)
            self._messages.append({"role": "assistant", "content": reply})
            self._append_msg("assistant", reply)
        except Exception as exc:
            self._append_msg("system", f"Error: {exc}")
        finally:
            self._busy = False
            self._thinking = False
            self._q.put(("busy", False))

    def _local_offline_fallback(self, prompt_text: str) -> str:
        """Handles direct OS commands & local LLM chat even before port 8001 finishes booting."""
        try:
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            fast_res = try_fast_path_os_dispatch(prompt_text)
            if isinstance(fast_res, dict) and fast_res.get("reply"):
                return str(fast_res["reply"])
        except Exception:
            pass
        try:
            from backend.core.wake_word_listener import _fallback_voice_reply
            return _fallback_voice_reply(prompt_text)
        except Exception:
            return "Starting local engine — please try again in a moment."

    def _install_win32_drop_hook(self, root) -> None:
        """Hooks WM_DROPFILES directly onto the expanded pill window so drag-and-drop works expanded too."""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            raw_hwnd = root.winfo_id()
            parent = user32.GetParent(raw_hwnd)
            hwnd = parent if parent else raw_hwnd
            if not hwnd:
                return

            shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
            shell32.DragAcceptFiles(hwnd, True)

            GWLP_WNDPROC = -4
            WM_DROPFILES = 0x0233
            WNDPROC_T = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
            shell32.DragQueryFileW.restype = wintypes.UINT
            shell32.DragFinish.argtypes = [wintypes.HANDLE]

            set_ptr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            set_ptr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_ptr.restype = ctypes.c_ssize_t
            user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallWindowProcW.restype = ctypes.c_ssize_t

            def _proc(h, msg, wp, lp):
                if msg == WM_DROPFILES:
                    paths: List[str] = []
                    try:
                        cnt = shell32.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                        for i in range(cnt):
                            sz = shell32.DragQueryFileW(wp, i, None, 0) + 1
                            buf = ctypes.create_unicode_buffer(sz)
                            shell32.DragQueryFileW(wp, i, buf, sz)
                            if buf.value:
                                paths.append(buf.value)
                    finally:
                        shell32.DragFinish(wp)
                    if paths:
                        self.handle_dropped_files(paths)
                    return 0
                return user32.CallWindowProcW(self._orig_wndproc, h, msg, wp, lp)

            self._wndproc_ref = WNDPROC_T(_proc)
            cb_addr = ctypes.cast(self._wndproc_ref, ctypes.c_void_p).value
            self._orig_wndproc = set_ptr(hwnd, GWLP_WNDPROC, cb_addr)
        except Exception:
            pass

    def _apply_rounded_region(self, root, w: int, h: int, radius: int = 26) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
            raw_hwnd = root.winfo_id()
            parent = user32.GetParent(raw_hwnd)
            hwnd = parent if parent else raw_hwnd
            if not hwnd:
                return
            rgn = gdi32.CreateRoundRectRgn(0, 0, int(w) + 1, int(h) + 1, int(radius * 2), int(radius * 2))
            if rgn:
                ok = user32.SetWindowRgn(hwnd, rgn, True)
                if not ok:
                    gdi32.DeleteObject(rgn)
        except Exception:
            pass

    def _tk_main(self) -> None:
        try:
            import tkinter as tk
            from PIL import Image, ImageDraw, ImageTk
        except Exception:
            return

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#090a0d")
        root.withdraw()
        root.update_idletasks()
        self._install_win32_drop_hook(root)

        pill_w = 388
        pill_r = 26
        has_preview = False
        has_chat_rows = False
        last_geom = (0, 0)
        anim_step = [0.0]
        hover_zone = [None]
        ui_boxes: Dict[str, Tuple[int, int, int, int]] = {}

        cv = tk.Canvas(root, width=pill_w, height=108, bg="#090a0d", highlightthickness=0, bd=0)
        cv.pack(fill="both", expand=True)

        def _target_height() -> int:
            h = 108
            if has_preview:
                h += 56
            if has_chat_rows:
                rows = min(len(self._messages) + (1 if self._display_count > len(self._messages) else 0), 4)
                h += max(62, min(116, 36 + rows * 20))
            return min(280, h)

        def _rim_color_rgb() -> Tuple[int, int, int]:
            m = self._mode
            if m == "WARMING_UP":
                return (56, 189, 248)
            if m == "SPEAKING":
                return (110, 247, 198)
            if self._mic_active or m == "LISTENING":
                return (16, 185, 129)
            if m == "THINKING":
                return (96, 165, 250)
            return (46, 52, 66)

        def _paint_pill_chrome(w: int, h: int) -> None:
            """Paints a 2x-supersampled obsidian pill backdrop, rounded chips, drop card, & input capsule."""
            ss_w, ss_h = w * 2, h * 2
            im = Image.new("RGBA", (ss_w, ss_h), (9, 10, 13, 255))
            d = ImageDraw.Draw(im)

            rim = _rim_color_rgb()
            # Smooth anti-aliased pill border inset slightly inside CreateRoundRectRgn so corners match cleanly
            d.rounded_rectangle(
                [3, 3, ss_w - 4, ss_h - 4],
                radius=(pill_r - 1) * 2,
                fill=(9, 10, 13, 255),
                outline=(*rim, 175),
                width=2,
            )

            # Top-right sleek rounded pills: Close `×`, `Mic ON/OFF`, `Studio`
            cx_close = w - 24
            cy_hdr = 25
            r_close = 11
            ui_boxes["close"] = (cx_close - r_close, cy_hdr - r_close, cx_close + r_close, cy_hdr + r_close)
            close_fill = (32, 37, 48, 255) if hover_zone[0] == "close" else (21, 25, 34, 255)
            d.ellipse(
                [(cx_close - r_close) * 2, (cy_hdr - r_close) * 2, (cx_close + r_close) * 2, (cy_hdr + r_close) * 2],
                fill=close_fill,
            )

            mic_w, mic_h = 66, 22
            mx1 = cx_close - r_close - 7
            mx0 = mx1 - mic_w
            my0, my1 = cy_hdr - mic_h // 2, cy_hdr + mic_h // 2
            ui_boxes["mic"] = (mx0, my0, mx1, my1)
            if self._mic_active:
                m_fill = (16, 54, 42, 255) if hover_zone[0] == "mic" else (12, 42, 33, 255)
                m_out = (16, 185, 129, 190)
            else:
                m_fill = (30, 35, 46, 255) if hover_zone[0] == "mic" else (21, 25, 34, 255)
                m_out = (52, 59, 74, 150)
            d.rounded_rectangle([mx0 * 2, my0 * 2, mx1 * 2, my1 * 2], radius=mic_h, fill=m_fill, outline=m_out, width=2)

            if self.on_open_studio:
                st_w = 56
                sx1 = mx0 - 7
                sx0 = sx1 - st_w
                ui_boxes["studio"] = (sx0, my0, sx1, my1)
                s_fill = (30, 35, 46, 255) if hover_zone[0] == "studio" else (21, 25, 34, 255)
                d.rounded_rectangle(
                    [sx0 * 2, my0 * 2, sx1 * 2, my1 * 2],
                    radius=mic_h,
                    fill=s_fill,
                    outline=(52, 59, 74, 140),
                    width=2,
                )
                right_anchor_x = sx0 - 7
            else:
                right_anchor_x = mx0 - 7

            if self.on_toggle_gesture:
                gw = 54
                gx1 = right_anchor_x
                gx0 = gx1 - gw
                ui_boxes["gesture"] = (gx0, my0, gx1, my1)
                if self._gesture_active:
                    g_fill = (16, 48, 58, 255) if hover_zone[0] == "gesture" else (12, 38, 47, 255)
                    g_out = (251, 191, 36, 200) if self._gesture_state == "DRAG" else (34, 211, 238, 190)
                else:
                    g_fill = (30, 35, 46, 255) if hover_zone[0] == "gesture" else (21, 25, 34, 255)
                    g_out = (52, 59, 74, 140)
                d.rounded_rectangle(
                    [gx0 * 2, my0 * 2, gx1 * 2, my1 * 2],
                    radius=mic_h,
                    fill=g_fill,
                    outline=g_out,
                    width=2,
                )

            # Optional dropped photo/file rounded card
            if has_preview:
                cy_card0, cy_card1 = 48, 96
                d.rounded_rectangle(
                    [16 * 2, cy_card0 * 2, (w - 16) * 2, cy_card1 * 2],
                    radius=28,
                    fill=(18, 22, 31, 255),
                    outline=(42, 49, 64, 180),
                    width=2,
                )

            # Bottom rounded input capsule (`y = h - 54 .. h - 12`)
            iy0, iy1 = h - 54, h - 12
            ix0, ix1 = 14, w - 14
            d.rounded_rectangle(
                [ix0 * 2, iy0 * 2, ix1 * 2, iy1 * 2],
                radius=(iy1 - iy0),
                fill=(19, 23, 33, 255),
                outline=(44, 51, 66, 175),
                width=2,
            )

            # Circular Send button (`↑`) tucked inside right side of input capsule
            scx = ix1 - 21
            scy = (iy0 + iy1) // 2
            sr = 14
            ui_boxes["send"] = (scx - sr, scy - sr, scx + sr, scy + sr)
            if self._busy:
                s_col = (56, 189, 248, 255)
            elif hover_zone[0] == "send":
                s_col = (255, 255, 255, 255)
            else:
                s_col = (232, 236, 244, 255)
            d.ellipse(
                [(scx - sr) * 2, (scy - sr) * 2, (scx + sr) * 2, (scy + sr) * 2],
                fill=s_col,
            )

            resample = getattr(Image, "Resampling", Image).LANCZOS
            out_rgb = im.resize((w, h), resample).convert("RGB")
            self._bg_photo = ImageTk.PhotoImage(out_rgb)
            cv.configure(width=w, height=h)
            cv.delete("chrome")
            cv.create_image(0, 0, anchor="nw", image=self._bg_photo, tags=("chrome",))
            cv.tag_lower("chrome")

            # Redraw static button labels crisp over the PIL pills
            cv.delete("chrome_lbl")
            cv.create_text(cx_close, cy_hdr - 1, text="×", fill="#b4bccb", font=("Segoe UI", 11, "bold"), tags=("chrome_lbl",))
            mic_txt = "Mic ON" if self._mic_active else "Mic OFF"
            mic_fg = "#34d399" if self._mic_active else "#9ca3af"
            cv.create_text((mx0 + mx1) // 2, cy_hdr, text=mic_txt, fill=mic_fg, font=("Segoe UI", 8, "bold"), tags=("chrome_lbl",))
            if self.on_open_studio and "studio" in ui_boxes:
                sx0_u, _, sx1_u, _ = ui_boxes["studio"]
                cv.create_text((sx0_u + sx1_u) // 2, cy_hdr, text="Studio", fill="#d1d5db", font=("Segoe UI", 8), tags=("chrome_lbl",))
            if self.on_toggle_gesture and "gesture" in ui_boxes:
                gx0_u, _, gx1_u, _ = ui_boxes["gesture"]
                g_txt = "Hand ON" if self._gesture_active else "Hand"
                g_fg = "#fbbf24" if (self._gesture_active and self._gesture_state == "DRAG") else ("#22d3ee" if self._gesture_active else "#9ca3af")
                cv.create_text((gx0_u + gx1_u) // 2, cy_hdr, text=g_txt, fill=g_fg, font=("Segoe UI", 8, "bold" if self._gesture_active else "normal"), tags=("chrome_lbl",))

            send_txt = "·" if self._busy else "↑"
            cv.create_text(scx, scy - 1, text=send_txt, fill="#090a0d", font=("Segoe UI", 11, "bold"), tags=("chrome_lbl",))

            # Clean header brand title without overlapping the right-side pill chips
            cv.create_text(72, 25, anchor="w", text="Unleash", fill="#f3f4f6", font=("Segoe UI", 9, "bold"), tags=("chrome_lbl",))

        def _layout_inner_widgets(w: int, h: int) -> None:
            # Position dropped preview strip cleanly inside rounded card (`y=52..92`)
            if has_preview:
                cv.coords(drop_win, 22, 52)
                drop_card.configure(width=w - 44, height=40)
                cv.itemconfigure(drop_win, state="normal", width=w - 44, height=40)
            else:
                cv.itemconfigure(drop_win, state="hidden")

            # Position transcript cleanly above input bar (`y = 104` or `50` down to `h - 60`)
            if has_chat_rows:
                top_log = 102 if has_preview else 48
                log_h = max(36, (h - 60) - top_log)
                cv.coords(log_win, 18, top_log)
                cv.itemconfigure(log_win, state="normal", width=w - 36, height=log_h)
            else:
                cv.itemconfigure(log_win, state="hidden")

            # Position borderless Entry inside the painted bottom input capsule
            iy_mid = h - 33
            cv.coords(entry_win, 28, iy_mid)
            cv.itemconfigure(entry_win, width=max(120, w - 88))

        def _place(w: int, h: int) -> None:
            nonlocal last_geom
            cx, top_y = self._anchor
            sw = root.winfo_screenwidth()
            x = max(8, min(sw - w - 8, int(cx - w // 2)))
            y = max(4, int(top_y))
            root.geometry(f"{w}x{h}+{x}+{y}")
            _paint_pill_chrome(w, h)
            _layout_inner_widgets(w, h)
            if (w, h) != last_geom:
                last_geom = (w, h)
                root.update_idletasks()
                self._apply_rounded_region(root, w, h, radius=pill_r)

        # Dropped Photo / File Card inner widget (transparent-feeling matching `#12161f`)
        drop_card = tk.Frame(cv, bg="#12161f", bd=0)
        drop_thumb_lbl = tk.Label(drop_card, bg="#12161f", bd=0)
        drop_thumb_lbl.pack(side="left", padx=(2, 8))
        drop_info_col = tk.Frame(drop_card, bg="#12161f", bd=0)
        drop_info_col.pack(side="left", fill="both", expand=True)
        drop_name_lbl = tk.Label(drop_info_col, text="", bg="#12161f", fg="#f3f4f6", font=("Segoe UI", 8, "bold"), anchor="w")
        drop_name_lbl.pack(fill="x", pady=(3, 0))
        drop_badge_lbl = tk.Label(drop_info_col, text="", bg="#12161f", fg="#34d399", font=("Segoe UI", 8), anchor="w")
        drop_badge_lbl.pack(fill="x")

        def _clear_attachment():
            nonlocal has_preview
            self._attached_file = None
            has_preview = False
            _refresh_size()

        tk.Button(
            drop_card,
            text="×",
            command=_clear_attachment,
            bg="#12161f",
            fg="#9ca3af",
            activebackground="#12161f",
            activeforeground="#ffffff",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=4,
        ).pack(side="right")
        drop_win = cv.create_window(22, 52, anchor="nw", window=drop_card, state="hidden")

        # Silent chat log inner widget (matching `#090a0d`)
        log = tk.Text(
            cv,
            bg="#090a0d",
            fg="#e5e7eb",
            font=("Segoe UI", 9),
            wrap="word",
            bd=0,
            highlightthickness=0,
            padx=4,
            pady=2,
            state="disabled",
        )
        log.tag_configure("user", foreground="#60a5fa", font=("Segoe UI", 9, "bold"))
        log.tag_configure("assistant", foreground="#f3f4f6", font=("Segoe UI", 9))
        log.tag_configure("system", foreground="#34d399", font=("Segoe UI", 8, "italic"))
        log_win = cv.create_window(18, 48, anchor="nw", window=log, state="hidden")

        # Borderless silent text entry centered inside painted capsule (`#131721`)
        placeholder = "Ask silently or drop a file / photo..."
        entry = tk.Entry(
            cv,
            bg="#131721",
            fg="#6b7280",
            insertbackground="#f9fafb",
            bd=0,
            highlightthickness=0,
            font=("Segoe UI", 9),
        )
        entry.insert(0, placeholder)
        entry_win = cv.create_window(28, 75, anchor="w", window=entry)

        def _on_focus_in(_e):
            if entry.get() == placeholder:
                entry.delete(0, "end")
                entry.configure(fg="#f9fafb")

        def _on_focus_out(_e):
            if not entry.get().strip():
                entry.configure(fg="#6b7280")
                entry.insert(0, placeholder)

        entry.bind("<FocusIn>", _on_focus_in)
        entry.bind("<FocusOut>", _on_focus_out)

        def _refresh_size():
            th = _target_height()
            if self._visible:
                _place(pill_w, th)

        def _clear_typing_indicator():
            try:
                ranges = log.tag_ranges("typing_line")
                if ranges:
                    log.configure(state="normal")
                    log.delete(ranges[0], ranges[1])
                    log.configure(state="disabled")
            except Exception:
                pass

        def _update_typing_indicator(frame_idx: int = 0):
            if not self._busy:
                _clear_typing_indicator()
                return
            dots_frames = ("● ○ ○", "○ ● ○", "○ ○ ●")
            dots = dots_frames[frame_idx % len(dots_frames)]
            _clear_typing_indicator()
            log.configure(state="normal")
            log.insert("end", f"Unleash: {dots}\n", ("system", "typing_line"))
            log.see("end")
            log.configure(state="disabled")

        def _write_log(role: str, content: str):
            nonlocal has_chat_rows
            if not has_chat_rows:
                has_chat_rows = True
            _clear_typing_indicator()
            log.configure(state="normal")
            prefix = "You: " if role == "user" else ("Unleash: " if role == "assistant" else "• ")
            tag = role if role in ("user", "assistant", "system") else "system"
            log.insert("end", prefix + content + "\n", tag)
            log.see("end")
            log.configure(state="disabled")
            _refresh_size()

        def _submit(event=None):
            txt = entry.get().strip()
            if not txt or txt == placeholder or self._busy:
                return
            entry.delete(0, "end")
            self._display_count += 1
            _write_log("user", txt)
            threading.Thread(target=self._send_prompt_worker, args=(txt,), daemon=True).start()

        entry.bind("<Return>", _submit)
        root.bind("<Escape>", lambda _e: self.hide())

        # Canvas hit-testing for PIL-painted rounded pills & collapse header
        def _hit_zone(x: int, y: int) -> Optional[str]:
            for k, (x0, y0, x1, y1) in ui_boxes.items():
                if x0 <= x <= x1 and y0 <= y <= y1:
                    return k
            if y <= 44:
                return "collapse"
            return None

        def _on_canvas_motion(ev):
            hz = _hit_zone(ev.x, ev.y)
            cv.configure(cursor=("hand2" if hz else ""))
            if hz in ("close", "mic", "studio", "gesture", "send") or hover_zone[0] in ("close", "mic", "studio", "gesture", "send"):
                if hz != hover_zone[0]:
                    hover_zone[0] = hz
                    if self._visible:
                        _paint_pill_chrome(last_geom[0] or pill_w, last_geom[1] or _target_height())

        def _on_canvas_click(ev):
            hz = _hit_zone(ev.x, ev.y)
            if hz in ("close", "collapse"):
                self.hide()
            elif hz == "mic" and self.on_toggle_mic:
                self.on_toggle_mic()
            elif hz == "gesture" and self.on_toggle_gesture:
                self.on_toggle_gesture()
            elif hz == "studio" and self.on_open_studio:
                self.on_open_studio()
            elif hz == "send":
                _submit()
            elif (last_geom[1] - 58) <= ev.y <= (last_geom[1] - 10):
                entry.focus_set()

        cv.bind("<Motion>", _on_canvas_motion)
        cv.bind("<Leave>", lambda _e: _on_canvas_motion(type("E", (), {"x": -1, "y": 999})()))
        cv.bind("<Button-1>", _on_canvas_click)

        def _animate_show():
            th = _target_height()
            steps = [(248, 56), (312, min(th, 82)), (pill_w, th)]
            root.deiconify()
            root.lift()
            for idx, (sw_i, sh_i) in enumerate(steps):
                root.after(idx * 22, lambda wi=sw_i, hi=sh_i: _place(wi, hi) if self._visible else None)
            root.after(75, lambda: entry.focus_set() if self._visible else None)

        def _draw_mini_eyes():
            anim_step[0] += 0.14
            t_p = anim_step[0]
            cv.delete("mini_eyes")
            m = self._mode
            # Left eyes around x = 22..64, y = 25
            if m == "WARMING_UP":
                cv.create_oval(16, 22, 22, 28, fill="#38bdf8", outline="", tags=("mini_eyes",))
                cv.create_line(30, 25, 40, 25, fill="#e2f2ff", width=2.4, capstyle="round", tags=("mini_eyes",))
                cv.create_line(47, 25, 57, 25, fill="#e2f2ff", width=2.4, capstyle="round", tags=("mini_eyes",))
            elif self._thinking or m == "THINKING":
                lx = 2.4 * math.sin(t_p * 2.6)
                cv.create_oval(16, 22, 22, 28, fill="#60a5fa", outline="", tags=("mini_eyes",))
                cv.create_oval(30 + lx, 20, 38 + lx, 30, fill="#fcfdff", outline="", tags=("mini_eyes",))
                cv.create_oval(46 + lx, 20, 54 + lx, 30, fill="#fcfdff", outline="", tags=("mini_eyes",))
            elif m == "IDLE":
                if self._mic_active:
                    cv.create_oval(16, 22, 21, 27, fill="#10b981", outline="", tags=("mini_eyes",))
                cv.create_arc(28, 18, 40, 29, start=188, extent=164, style="arc", outline="#e5e7eb", width=2.3, tags=("mini_eyes",))
                cv.create_arc(45, 18, 57, 29, start=188, extent=164, style="arc", outline="#e5e7eb", width=2.3, tags=("mini_eyes",))
            elif m == "LISTENING":
                # Eyes lean right + tiny right ear & cupped hand
                cv.create_oval(15, 22, 21, 28, fill="#10b981", outline="", tags=("mini_eyes",))
                cv.create_oval(32, 18, 39, 29, fill="#fcfdff", outline="", tags=("mini_eyes",))
                cv.create_oval(45, 20, 52, 31, fill="#fcfdff", outline="", tags=("mini_eyes",))
                cv.create_arc(52, 18, 61, 29, start=-72, extent=144, style="arc", outline="#f3f4f6", width=2.0, tags=("mini_eyes",))
                cv.create_oval(58, 26, 63, 31, fill="#f3f4f6", outline="", tags=("mini_eyes",))
            else:
                dot_c = "#6ef7c6" if m == "SPEAKING" else ("#10b981" if self._mic_active else "#60a5fa")
                cv.create_oval(16, 22, 22, 28, fill=dot_c, outline="", tags=("mini_eyes",))
                cv.create_oval(30, 19, 39, 31, fill="#fcfdff", outline="", tags=("mini_eyes",))
                cv.create_oval(46, 19, 55, 31, fill="#fcfdff", outline="", tags=("mini_eyes",))

        def _make_photo_thumb(path_str: str):
            try:
                im = Image.open(path_str).convert("RGBA")
                resample = getattr(Image, "Resampling", Image).LANCZOS
                im.thumbnail((36, 36), resample)
                w_t, h_t = im.size
                mask = Image.new("L", (w_t, h_t), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, w_t, h_t], radius=9, fill=255)
                out = Image.new("RGBA", (w_t, h_t), (18, 22, 31, 255))
                out.paste(im, (0, 0), mask)
                self._thumb_photo = ImageTk.PhotoImage(out)
                return self._thumb_photo
            except Exception:
                return None

        def _pump():
            nonlocal has_preview
            dirty_chrome = False
            try:
                while True:
                    kind, val = self._q.get_nowait()
                    if kind == "show":
                        _animate_show()
                    elif kind == "hide":
                        root.withdraw()
                    elif kind == "anchor":
                        if self._visible:
                            _refresh_size()
                    elif kind in ("mode", "mic", "gesture"):
                        dirty_chrome = True
                    elif kind == "msg":
                        _write_log(val[0], val[1])
                    elif kind == "drop_preview":
                        has_preview = True
                        p_kind = val.get("kind", "file")
                        if p_kind == "photo":
                            tk_img = _make_photo_thumb(val["path"])
                            if tk_img is not None:
                                drop_thumb_lbl.configure(image=tk_img, text="")
                            else:
                                drop_thumb_lbl.configure(image="", text="🖼", fg="#f3f4f6", font=("Segoe UI", 14))
                        elif p_kind == "media":
                            drop_thumb_lbl.configure(image="", text="🎬", fg="#60a5fa", font=("Segoe UI", 14))
                        else:
                            drop_thumb_lbl.configure(image="", text="📄", fg="#34d399", font=("Segoe UI", 14))
                        drop_name_lbl.configure(text=val.get("name", "File"))
                        drop_badge_lbl.configure(text=val.get("badge", "Attached"), fg="#34d399")
                        _refresh_size()
                    elif kind == "drop_badge":
                        drop_badge_lbl.configure(text=str(val))
                    elif kind == "attach":
                        if not has_preview:
                            has_preview = True
                            drop_thumb_lbl.configure(image="", text="📎", fg="#60a5fa", font=("Segoe UI", 13))
                            drop_name_lbl.configure(text=str(val))
                            drop_badge_lbl.configure(text="Attached")
                            _refresh_size()
                    elif kind == "busy":
                        dirty_chrome = True
                        if val:
                            _update_typing_indicator(0)
                        else:
                            _clear_typing_indicator()
            except queue.Empty:
                pass

            if self._busy and self._visible:
                if int(anim_step[0] * 10) % 4 == 0:
                    _update_typing_indicator(int(anim_step[0] * 2.5))
            if dirty_chrome and self._visible:
                _paint_pill_chrome(last_geom[0] or pill_w, last_geom[1] or _target_height())
            if self._visible:
                _draw_mini_eyes()
            root.after(55, _pump)

        root.after(55, _pump)
        root.mainloop()

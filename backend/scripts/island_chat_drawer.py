"""
Unified Morphing Expanded Pill for the Dynamic Island HUD.

UX Rules:
- Not a separate square popup below: expands the Dynamic Island pill itself in-place
  at top-center (`356px` rounded obsidian pill with live mini white eyes in the header).
- Bare tap expands minimally (`~106px` height) just to reveal the silent chat input bar.
- Drag & Drop ANY file/photo directly onto EITHER the compact pill OR expanded pill:
  * Immediately expands & renders the photo thumbnail or file chip inside the pill.
  * Docs/Photos -> uploads to Hybrid Memory (`/api/memory/vector-kv/ingest_file`)
  * Video/Audio -> attaches file path for deterministic `media_edit` (`trim`, `crop_vertical`, `speed`, etc.)
- Typed prompt -> calls `/api/chat/send` with `speak_reply=False` (silent text reply in pill; safe during meetings!).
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
import time
from typing import Any, Callable, Dict, List, Optional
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
        on_open_studio: Optional[Callable[[], None]] = None,
        on_expand_change: Optional[Callable[[bool], None]] = None,
    ):
        self.backend_url = backend_url.rstrip("/")
        self.on_toggle_mic = on_toggle_mic
        self.on_open_studio = on_open_studio
        self.on_expand_change = on_expand_change

        self._q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._visible = False
        self._anchor = (500, 4)
        self._attached_file: Optional[str] = None
        self._messages: List[Dict[str, str]] = []
        self._display_count = 0
        self._busy = False
        self._mic_active = False
        self._mode = "IDLE"
        self._thumb_photo = None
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
                    badge = f"In Hybrid Memory (+{slots} slots)"
                    self._q.put(("drop_badge", badge))
                    self._append_msg("assistant", f"Loaded {p.name} (+{slots} memory slots). Ask me about it silently!")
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
        self._q.put(("busy", True))
        try:
            prompt_to_send = text
            if self._attached_file:
                prompt_to_send = f"{text}\n\n[Attached file path: {self._attached_file}]"
            self._messages.append({"role": "user", "content": prompt_to_send})
            payload = {
                "model": "jarvis-qlora:latest",
                "messages": self._messages[-8:],
                "use_vector_kv": True,
                "memory_mode": "hybrid",
                "agentic": bool(self._attached_file),
                "speak_reply": False,  # Typed input -> silent text reply inside expanded pill!
                "is_voice": False,
            }
            req = urllib.request.Request(
                f"{self.backend_url}/api/chat/send",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            reply = str(data.get("reply") or "").strip() or "(Done)"
            self._messages.append({"role": "assistant", "content": reply})
            self._append_msg("assistant", reply)
        except Exception as exc:
            self._append_msg("system", f"Error: {exc}")
        finally:
            self._busy = False
            self._q.put(("busy", False))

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

    def _apply_rounded_region(self, root, w: int, h: int, radius: int = 24) -> None:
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

        pill_w = 356
        curr_h = 104
        has_preview = False
        has_chat_rows = False
        last_geom = (0, 0)
        anim_step = [0.0]

        def _target_height() -> int:
            h = 104
            if has_preview:
                h += 54
            if has_chat_rows:
                rows = min(len(self._messages) + (1 if self._display_count > len(self._messages) else 0), 4)
                h += max(56, min(112, 34 + rows * 20))
            return min(268, h)

        def _place(w: int, h: int):
            nonlocal last_geom
            cx, top_y = self._anchor
            sw = root.winfo_screenwidth()
            x = max(8, min(sw - w - 8, int(cx - w // 2)))
            y = max(4, int(top_y))
            root.geometry(f"{w}x{h}+{x}+{y}")
            if (w, h) != last_geom:
                last_geom = (w, h)
                root.update_idletasks()
                self._apply_rounded_region(root, w, h, radius=24)

        # Hairline outer rim canvas effect via padding + obsidian card
        shell = tk.Frame(root, bg="#090a0d", highlightbackground="#262a34", highlightthickness=1)
        shell.pack(fill="both", expand=True)

        # Top header bar inside the expanded pill (tapping empty bar or × collapses back to compact eyes!)
        hdr = tk.Frame(shell, bg="#090a0d", height=36)
        hdr.pack(fill="x", side="top", padx=12, pady=(7, 2))

        eye_canvas = tk.Canvas(hdr, width=54, height=22, bg="#090a0d", highlightthickness=0, cursor="hand2")
        eye_canvas.pack(side="left", padx=(2, 6))
        eye_canvas.bind("<Button-1>", lambda _e: self.hide())

        title_lbl = tk.Label(
            hdr,
            text="Silent Island",
            bg="#090a0d",
            fg="#d1d5db",
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        title_lbl.pack(side="left")
        title_lbl.bind("<Button-1>", lambda _e: self.hide())
        hdr.bind("<Button-1>", lambda _e: self.hide())

        close_btn = tk.Button(
            hdr,
            text="×",
            command=self.hide,
            bg="#090a0d",
            fg="#9ca3af",
            activebackground="#171921",
            activeforeground="#ffffff",
            bd=0,
            font=("Segoe UI", 11, "bold"),
            cursor="hand2",
            padx=4,
        )
        close_btn.pack(side="right", padx=(2, 0))

        mic_btn = tk.Button(
            hdr,
            text="Mic OFF",
            command=lambda: self.on_toggle_mic and self.on_toggle_mic(),
            bg="#141720",
            fg="#9ca3af",
            activebackground="#1c202b",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            padx=9,
            pady=2,
            cursor="hand2",
        )
        mic_btn.pack(side="right", padx=3)

        if self.on_open_studio:
            tk.Button(
                hdr,
                text="Studio",
                command=self.on_open_studio,
                bg="#141720",
                fg="#d1d5db",
                activebackground="#1c202b",
                bd=0,
                font=("Segoe UI", 8),
                padx=8,
                pady=2,
                cursor="hand2",
            ).pack(side="right", padx=3)

        # Dropped Photo / File Preview Strip (hidden until a file/photo is dropped!)
        drop_card = tk.Frame(shell, bg="#13161f", highlightbackground="#252a36", highlightthickness=1)
        drop_thumb_lbl = tk.Label(drop_card, bg="#13161f")
        drop_thumb_lbl.pack(side="left", padx=(8, 6), pady=5)
        drop_info_col = tk.Frame(drop_card, bg="#13161f")
        drop_info_col.pack(side="left", fill="both", expand=True, pady=4)
        drop_name_lbl = tk.Label(drop_info_col, text="", bg="#13161f", fg="#f3f4f6", font=("Segoe UI", 8, "bold"), anchor="w")
        drop_name_lbl.pack(fill="x")
        drop_badge_lbl = tk.Label(drop_info_col, text="", bg="#13161f", fg="#10b981", font=("Segoe UI", 8), anchor="w")
        drop_badge_lbl.pack(fill="x")

        def _clear_attachment():
            nonlocal has_preview
            self._attached_file = None
            has_preview = False
            drop_card.pack_forget()
            _refresh_size()

        tk.Button(
            drop_card,
            text="×",
            command=_clear_attachment,
            bg="#13161f",
            fg="#9ca3af",
            bd=0,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
            padx=6,
        ).pack(side="right")

        # Compact Silent Chat Transcript (only packed once messages arrive!)
        log = tk.Text(
            shell,
            bg="#090a0d",
            fg="#e5e7eb",
            font=("Segoe UI", 9),
            wrap="word",
            bd=0,
            padx=14,
            pady=4,
            state="disabled",
            height=4,
        )
        log.tag_configure("user", foreground="#60a5fa", font=("Segoe UI", 9, "bold"))
        log.tag_configure("assistant", foreground="#f3f4f6", font=("Segoe UI", 9))
        log.tag_configure("system", foreground="#10b981", font=("Segoe UI", 8, "italic"))

        def _refresh_size():
            nonlocal curr_h
            th = _target_height()
            curr_h = th
            if self._visible:
                _place(pill_w, th)

        def _write_log(role: str, content: str):
            nonlocal has_chat_rows
            if not has_chat_rows:
                has_chat_rows = True
                log.pack(fill="both", expand=True, padx=4, pady=(0, 2), before=inp_outer)
            log.configure(state="normal")
            prefix = "You: " if role == "user" else ("Unleash: " if role == "assistant" else "• ")
            tag = role if role in ("user", "assistant", "system") else "system"
            log.insert("end", prefix + content + "\n", tag)
            log.see("end")
            log.configure(state="disabled")
            _refresh_size()

        # Sleek rounded-feeling bottom silent chat input bar
        inp_outer = tk.Frame(shell, bg="#141720", height=40)
        inp_outer.pack(fill="x", side="bottom", padx=12, pady=(4, 11))

        placeholder = "Ask silently or drop a file / photo..."
        entry = tk.Entry(
            inp_outer,
            bg="#141720",
            fg="#6b7280",
            insertbackground="#f9fafb",
            bd=0,
            font=("Segoe UI", 9),
        )
        entry.insert(0, placeholder)
        entry.pack(side="left", fill="both", expand=True, padx=(12, 6), pady=7)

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

        send_btn = tk.Button(
            inp_outer,
            text="↑",
            command=_submit,
            bg="#f3f4f6",
            fg="#090a0d",
            bd=0,
            font=("Segoe UI", 9, "bold"),
            width=3,
            pady=2,
            cursor="hand2",
        )
        send_btn.pack(side="right", padx=6, pady=5)

        def _animate_show():
            th = _target_height()
            steps = [(236, 52), (296, min(th, 78)), (pill_w, th)]
            root.deiconify()
            root.lift()
            for idx, (sw_i, sh_i) in enumerate(steps):
                root.after(idx * 22, lambda wi=sw_i, hi=sh_i: _place(wi, hi) if self._visible else None)
            root.after(75, lambda: entry.focus_set() if self._visible else None)

        def _draw_mini_eyes():
            anim_step[0] += 0.14
            t_p = anim_step[0]
            eye_canvas.delete("all")
            m = self._mode
            if m == "WARMING_UP" and not self._mic_active:
                # `- -` dash eyes
                eye_canvas.create_line(11, 11, 21, 11, fill="#e2f2ff", width=2.4, capstyle="round")
                eye_canvas.create_line(31, 11, 41, 11, fill="#e2f2ff", width=2.4, capstyle="round")
                shell.configure(highlightbackground="#38bdf8")
            elif m == "SPEAKING":
                # Smooth upside-down U happy eyes (`◠  ◠`)
                by = -1.5 * abs(math.sin(t_p * 2.2))
                eye_canvas.create_arc(10, 6 + by, 23, 18 + by, start=10, extent=160, style="arc", outline="#fcfdff", width=2.6)
                eye_canvas.create_arc(30, 6 + by, 43, 18 + by, start=10, extent=160, style="arc", outline="#fcfdff", width=2.6)
                shell.configure(highlightbackground="#6ef7c6")
            elif m == "IDLE" and not self._mic_active:
                # Sleeping downward curves (`︶  ︶`)
                eye_canvas.create_arc(10, 6, 23, 15, start=190, extent=160, style="arc", outline="#d1d5db", width=2.2)
                eye_canvas.create_arc(30, 6, 43, 15, start=190, extent=160, style="arc", outline="#d1d5db", width=2.2)
                shell.configure(highlightbackground="#262a34")
            else:
                # Open reactive eyes + green dot
                eye_canvas.create_oval(1, 8, 7, 14, fill=("#10b981" if self._mic_active else "#60a5fa"), outline="")
                eye_canvas.create_oval(13, 5, 22, 17, fill="#fcfdff", outline="")
                eye_canvas.create_oval(30, 5, 39, 17, fill="#fcfdff", outline="")
                shell.configure(highlightbackground=("#10b981" if self._mic_active else "#60a5fa"))

        def _make_photo_thumb(path_str: str):
            try:
                im = Image.open(path_str).convert("RGBA")
                resample = getattr(Image, "Resampling", Image).LANCZOS
                im.thumbnail((36, 36), resample)
                # Rounded corners on thumbnail
                w_t, h_t = im.size
                mask = Image.new("L", (w_t, h_t), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, w_t, h_t], radius=8, fill=255)
                out = Image.new("RGBA", (w_t, h_t), (19, 22, 31, 255))
                out.paste(im, (0, 0), mask)
                self._thumb_photo = ImageTk.PhotoImage(out)
                return self._thumb_photo
            except Exception:
                return None

        def _pump():
            nonlocal has_preview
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
                    elif kind == "mode":
                        pass
                    elif kind == "msg":
                        _write_log(val[0], val[1])
                    elif kind == "mic":
                        mic_btn.configure(
                            text=("Mic ON" if val else "Mic OFF"),
                            fg=("#10b981" if val else "#9ca3af"),
                        )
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
                            drop_thumb_lbl.configure(image="", text="📄", fg="#10b981", font=("Segoe UI", 14))
                        drop_name_lbl.configure(text=val.get("name", "File"))
                        drop_badge_lbl.configure(text=val.get("badge", "Attached"), fg="#10b981")
                        if not drop_card.winfo_ismapped():
                            before_w = log if has_chat_rows else inp_outer
                            drop_card.pack(fill="x", padx=12, pady=(2, 4), before=before_w)
                        _refresh_size()
                    elif kind == "drop_badge":
                        drop_badge_lbl.configure(text=str(val))
                    elif kind == "attach":
                        if not has_preview:
                            has_preview = True
                            drop_thumb_lbl.configure(image="", text="📎", fg="#60a5fa", font=("Segoe UI", 13))
                            drop_name_lbl.configure(text=str(val))
                            drop_badge_lbl.configure(text="Attached")
                            before_w = log if has_chat_rows else inp_outer
                            drop_card.pack(fill="x", padx=12, pady=(2, 4), before=before_w)
                            _refresh_size()
                    elif kind == "busy":
                        send_btn.configure(text=("..." if val else "↑"))
            except queue.Empty:
                pass

            if self._visible:
                _draw_mini_eyes()
            root.after(55, _pump)

        root.after(55, _pump)
        root.mainloop()

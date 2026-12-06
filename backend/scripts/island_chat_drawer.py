"""
Expandable Mini Chat Drawer for the Dynamic Island HUD.

Design rules:
- Typed prompt -> calls `/api/chat/send` with `speak_reply=False` (silent text reply in drawer; safe for Google Meet!).
- Voice prompt -> syncs transcript/reply cleanly into drawer & speaks aloud via voice pipeline unless forced muted.
- Drag & Drop ANY file:
  * Docs/Photos -> uploads to Hybrid Memory (`/api/memory/vector-kv/ingest_file`)
  * Video/Audio -> attaches file path for deterministic `media_edit` (`trim`, `crop_vertical`, `speed`, etc.)
"""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
import queue
import threading
from typing import Any, Callable, Dict, List, Optional
import urllib.request
import uuid

DOC_PHOTO_EXTS = {
    ".pdf", ".docx", ".pptx", ".txt", ".md", ".csv", ".json",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp",
}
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
    """Thread-isolated dark borderless Tkinter chat card anchored below the Dynamic Island."""

    def __init__(
        self,
        backend_url: str = "http://127.0.0.1:8001",
        on_toggle_mic: Optional[Callable[[], None]] = None,
        on_open_studio: Optional[Callable[[], None]] = None,
    ):
        self.backend_url = backend_url.rstrip("/")
        self.on_toggle_mic = on_toggle_mic
        self.on_open_studio = on_open_studio

        self._q: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._visible = False
        self._anchor = (500, 56)
        self._attached_file: Optional[str] = None
        self._messages: List[Dict[str, str]] = []
        self._busy = False
        self._mic_active = False

        self._thread = threading.Thread(target=self._tk_main, daemon=True, name="IslandChatDrawer")
        self._thread.start()

    @property
    def visible(self) -> bool:
        return self._visible

    def set_anchor(self, center_x: int, bottom_y: int) -> None:
        self._anchor = (int(center_x), int(bottom_y))
        self._q.put(("anchor", self._anchor))

    def set_mic_state(self, active: bool) -> None:
        self._mic_active = bool(active)
        self._q.put(("mic", self._mic_active))

    def show(self) -> None:
        self._visible = True
        self._q.put(("show", None))

    def hide(self) -> None:
        self._visible = False
        self._q.put(("hide", None))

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
            if ext in DOC_PHOTO_EXTS:
                self._append_msg("system", f"Indexing {p.name} into Hybrid Memory...")
                try:
                    # Ensure Hybrid Memory is ON
                    t_req = urllib.request.Request(
                        f"{self.backend_url}/api/memory/vector-kv/toggle",
                        data=json.dumps({"enabled": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(t_req, timeout=8.0).read()
                    res = _multipart_upload(f"{self.backend_url}/api/memory/vector-kv/ingest_file", "file", p)
                    slots = res.get("added_chunks", 0)
                    self._append_msg("assistant", f"Loaded {p.name} into Hybrid Memory (+{slots} slots). Ask me anything about it silently here!")
                except Exception as exc:
                    self._append_msg("system", f"Could not ingest {p.name}: {exc}")
            elif ext in MEDIA_EXTS:
                self._attached_file = str(p)
                self._q.put(("attach", p.name))
                self._append_msg("assistant", f"Attached media: {p.name}. Tell me what edit you want (e.g. 'trim 0-15s', 'crop 9:16 vertical', or 'speed 1.5x').")
            else:
                self._attached_file = str(p)
                self._q.put(("attach", p.name))
                self._append_msg("assistant", f"Attached path: {p}. Ask a question or instruction about this file.")

    def _append_msg(self, role: str, text: str) -> None:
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
                "speak_reply": False,  # Typed input -> silent text reply in Island drawer!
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

    def _tk_main(self) -> None:
        try:
            import tkinter as tk
        except Exception:
            return

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.configure(bg="#111216")
        root.withdraw()

        card_w, card_h = 380, 290
        outer = tk.Frame(root, bg="#111216", highlightbackground="#2a2d36", highlightthickness=1)
        outer.pack(fill="both", expand=True)

        # Header
        hdr = tk.Frame(outer, bg="#16181e", height=32)
        hdr.pack(fill="x", side="top")
        tk.Label(hdr, text="Unleash Island  •  Silent Chat", bg="#16181e", fg="#e5e7eb", font=("Segoe UI", 9, "bold")).pack(side="left", padx=10, pady=5)

        def _close():
            self._visible = False
            root.withdraw()

        tk.Button(hdr, text="×", command=_close, bg="#16181e", fg="#9ca3af", bd=0, font=("Segoe UI", 11, "bold"), cursor="hand2").pack(side="right", padx=6)
        mic_btn = tk.Button(
            hdr,
            text="Mic OFF",
            command=lambda: self.on_toggle_mic and self.on_toggle_mic(),
            bg="#1f232b",
            fg="#9ca3af",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            cursor="hand2",
        )
        mic_btn.pack(side="right", padx=3, pady=4)
        if self.on_open_studio:
            tk.Button(
                hdr,
                text="Studio",
                command=self.on_open_studio,
                bg="#1f232b",
                fg="#d1d5db",
                bd=0,
                font=("Segoe UI", 8),
                padx=8,
                pady=2,
                cursor="hand2",
            ).pack(side="right", padx=3, pady=4)

        # Chat log
        log = tk.Text(
            outer,
            bg="#0e1014",
            fg="#e5e7eb",
            font=("Segoe UI", 9),
            wrap="word",
            bd=0,
            padx=10,
            pady=8,
            state="disabled",
            height=11,
        )
        log.pack(fill="both", expand=True, padx=6, pady=(6, 4))
        log.tag_configure("user", foreground="#60a5fa", font=("Segoe UI", 9, "bold"))
        log.tag_configure("assistant", foreground="#f3f4f6", font=("Segoe UI", 9))
        log.tag_configure("system", foreground="#10b981", font=("Segoe UI", 8, "italic"))

        def _write_log(role: str, content: str):
            log.configure(state="normal")
            prefix = "You: " if role == "user" else ("Unleash: " if role == "assistant" else "• ")
            tag = role if role in ("user", "assistant", "system") else "system"
            log.insert("end", prefix + content + "\n\n", tag)
            log.see("end")
            log.configure(state="disabled")

        _write_log("system", "Drag & drop any Doc, Photo, or Video onto the Island, or type silently here.")

        # Attachment banner
        attach_lbl = tk.Label(outer, text="", bg="#111216", fg="#10b981", font=("Segoe UI", 8), anchor="w")

        # Bottom input bar
        inp_frame = tk.Frame(outer, bg="#16181e", height=38)
        inp_frame.pack(fill="x", side="bottom", padx=6, pady=6)
        entry = tk.Entry(
            inp_frame,
            bg="#0b0c10",
            fg="#f9fafb",
            insertbackground="#f9fafb",
            bd=0,
            font=("Segoe UI", 9),
        )
        entry.pack(side="left", fill="both", expand=True, padx=(8, 6), pady=6)

        def _submit(event=None):
            txt = entry.get().strip()
            if not txt or self._busy:
                return
            entry.delete(0, "end")
            _write_log("user", txt)
            threading.Thread(target=self._send_prompt_worker, args=(txt,), daemon=True).start()

        entry.bind("<Return>", _submit)
        send_btn = tk.Button(
            inp_frame,
            text="Send",
            command=_submit,
            bg="#ffffff",
            fg="#000000",
            bd=0,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
        )
        send_btn.pack(side="right", padx=6, pady=5)

        def _place():
            cx, top_y = self._anchor
            sw = root.winfo_screenwidth()
            x = max(8, min(sw - card_w - 8, int(cx - card_w // 2)))
            y = max(42, int(top_y))
            root.geometry(f"{card_w}x{card_h}+{x}+{y}")

        def _pump():
            try:
                while True:
                    kind, val = self._q.get_nowait()
                    if kind == "show":
                        _place()
                        root.deiconify()
                        root.lift()
                        entry.focus_set()
                    elif kind == "hide":
                        root.withdraw()
                    elif kind == "anchor":
                        if self._visible:
                            _place()
                    elif kind == "msg":
                        _write_log(val[0], val[1])
                    elif kind == "mic":
                        mic_btn.configure(
                            text=("Mic ON" if val else "Mic OFF"),
                            fg=("#10b981" if val else "#9ca3af"),
                        )
                    elif kind == "attach":
                        attach_lbl.configure(text=f"Attached: {val}")
                        attach_lbl.pack(fill="x", padx=10, pady=(0, 2))
                    elif kind == "busy":
                        send_btn.configure(text=("..." if val else "Send"))
            except queue.Empty:
                pass
            root.after(45, _pump)

        root.after(45, _pump)
        root.mainloop()

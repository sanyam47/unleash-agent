"""
Vision Pilot - Phase 3: Multi-Modal Vision & Screen Perception for Unleash AI Assistant.

Enables Unleash to:
1. Capture high-resolution desktop and application screenshots (Win32 GDI / PIL / DirectX).
2. Perceive active open GUI application windows and their titles in <10ms (WinSta0 Win32 Enum).
3. Focus / bring windows to the foreground via native SwitchToThisWindow and SetForegroundWindow.
4. Analyze screen content, terminal traces, UI layouts, diagrams, and live apps
   using Cloud Gemini Vision (gemini-3.5-flash-lite / gemini-3.8-flash / flash-latest)
   or local Moondream VLM.
"""

import os
import sys
import time
import json
import base64
import subprocess
import csv
import io
import ctypes
from ctypes import wintypes
from datetime import datetime
from typing import Dict, Any, List, Optional
from pathlib import Path

# Paths
SCREENSHOT_DIR = Path("backend/data/browser_screenshots")
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)


def _ensure_desktop_station():
    """Attaches current thread to interactive desktop WinSta0\\Default if running in subshell."""
    try:
        user32 = ctypes.windll.user32
        WINSTA_ALL = 0x37F
        DESKTOP_ALL = 0x1FF
        hwinsta = user32.OpenWindowStationW("WinSta0", False, WINSTA_ALL)
        if hwinsta:
            user32.SetProcessWindowStation(hwinsta)
            hdesk = user32.OpenDesktopW("Default", 0, False, DESKTOP_ALL)
            if hdesk:
                user32.SetThreadDesktop(hdesk)
    except Exception:
        pass


def capture_desktop(output_filename: Optional[str] = None, region: Optional[List[int]] = None) -> Dict[str, Any]:
    """
    Captures the primary desktop screen using high-speed Win32 GDI / PIL ImageGrab.
    
    Args:
        output_filename: Optional custom filename (e.g. 'my_screen.png').
        region: Optional [left, top, width, height] bounding box.
        
    Returns:
        dict with success, path, width, height, and timestamp.
    """
    _ensure_desktop_station()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = output_filename or f"desktop_{ts}.png"
    if not fname.lower().endswith((".png", ".jpg", ".jpeg")):
        fname += ".png"
    target_path = SCREENSHOT_DIR / fname
    abs_path = str(target_path.resolve())

    width = 1920
    height = 1080
    captured = False
    err_notes = []

    # Attempt 1: Win32 GDI Capture (ultra-fast sub-100ms)
    try:
        from PIL import Image

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

        width = user32.GetSystemMetrics(0)   # SM_CXSCREEN
        height = user32.GetSystemMetrics(1)  # SM_CYSCREEN

        hdesktop = user32.GetDesktopWindow()
        hdesktop_dc = user32.GetWindowDC(hdesktop)
        hmem_dc = gdi32.CreateCompatibleDC(hdesktop_dc)
        hbitmap = gdi32.CreateCompatibleBitmap(hdesktop_dc, width, height)

        gdi32.SelectObject(hmem_dc, hbitmap)
        SRCCOPY = 0x00CC0020
        CAPTUREBLT = 0x40000000
        gdi32.BitBlt(hmem_dc, 0, 0, width, height, hdesktop_dc, 0, 0, SRCCOPY | CAPTUREBLT)

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = width
        bi.biHeight = -height
        bi.biPlanes = 1
        bi.biBitCount = 32
        bi.biCompression = 0

        buffer_size = width * height * 4
        buf = (ctypes.c_char * buffer_size)()
        gdi32.GetDIBits(hdesktop_dc, hbitmap, 0, height, buf, ctypes.byref(bi), 0)

        gdi32.DeleteObject(hbitmap)
        gdi32.DeleteDC(hmem_dc)
        user32.ReleaseDC(hdesktop, hdesktop_dc)

        img = Image.frombytes("RGBA", (width, height), buf, "raw", "BGRA")
        img = img.convert("RGB")

        if region and len(region) == 4:
            rx, ry, rw, rh = region
            img = img.crop((rx, ry, rx + rw, ry + rh))
            width, height = img.size

        img.save(abs_path)
        captured = True
    except Exception as e:
        err_notes.append(f"GDI: {e}")

    # Attempt 2: PIL ImageGrab fallback
    if not captured:
        try:
            from PIL import ImageGrab
            bbox = (region[0], region[1], region[0] + region[2], region[1] + region[3]) if region else None
            img = ImageGrab.grab(bbox=bbox, all_screens=True)
            img.save(abs_path)
            width, height = img.size
            captured = True
        except Exception as e:
            err_notes.append(f"ImageGrab: {e}")

    if not captured or not os.path.exists(abs_path):
        return {
            "success": False,
            "error": f"Failed to capture screen: {'; '.join(err_notes)}",
            "path": None
        }

    return {
        "success": True,
        "path": abs_path,
        "filename": fname,
        "width": width,
        "height": height,
        "timestamp": ts,
        "message": f"Desktop screen captured successfully ({width}x{height}) to {fname}"
    }


def capture_camera_photo(
    output_filename: Optional[str] = None,
    camera_index: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Captures a single photo from the local webcam using OpenCV (cv2) and saves it locally.
    Camera index and output directory are configurable via UNLEASH_CAMERA_INDEX / UNLEASH_PHOTOS_DIR.
    """
    try:
        import cv2
    except ImportError:
        from backend.core.runtime_diagnostics import record_diagnostic
        record_diagnostic(
            "OpenCV Webcam Capture",
            "blocked",
            "opencv-python (cv2) is not installed.",
            fallback="Webcam photo capture refused.",
            fix_hint="pip install opencv-python",
        )
        return {"success": False, "error": "opencv-python (cv2) is not installed."}

    idx = int(camera_index if camera_index is not None else os.environ.get("UNLEASH_CAMERA_INDEX", "0"))
    photos_dir = Path(os.environ.get("UNLEASH_PHOTOS_DIR") or (Path(__file__).resolve().parent.parent / "data" / "photos"))
    photos_dir.mkdir(parents=True, exist_ok=True)

    ts = int(time.time())
    fname = output_filename or f"camera_photo_{ts}.jpg"
    if not fname.lower().endswith((".jpg", ".jpeg", ".png")):
        fname += ".jpg"
    abs_path = str((photos_dir / fname).resolve())

    paused_gestures = False
    try:
        from backend.core.gesture_pilot import pause_gesture_camera_for_capture
        paused_gestures = pause_gesture_camera_for_capture()
    except Exception:
        pass

    cap = None
    try:
        backend_flag = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
        cap = cv2.VideoCapture(idx, backend_flag)
        if not cap or not cap.isOpened():
            if cap:
                cap.release()
            cap = cv2.VideoCapture(idx)
        if not cap or not cap.isOpened():
            return {"success": False, "error": f"Could not open camera index {idx}."}

        # Warm up a few frames so auto-exposure settles
        frame = None
        for _ in range(5):
            ok, f = cap.read()
            if ok and f is not None:
                frame = f
            time.sleep(0.05)

        if frame is None:
            return {"success": False, "error": "Camera opened but returned no frames."}

        cv2.imwrite(abs_path, frame)
        height, width = frame.shape[:2]
        return {
            "success": True,
            "path": abs_path,
            "filename": fname,
            "width": int(width),
            "height": int(height),
            "camera_index": idx,
            "timestamp": ts,
            "message": f"Photo captured ({width}x{height}) and saved to {abs_path}",
        }
    except Exception as e:
        return {"success": False, "error": f"Camera capture failed: {e}"}
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
        if paused_gestures:
            try:
                from backend.core.gesture_pilot import resume_gesture_camera_after_capture
                resume_gesture_camera_after_capture()
            except Exception:
                pass


def list_open_windows(force_refresh: bool = False) -> Dict[str, Any]:
    """
    Perceives all currently open interactive GUI application windows on the desktop.
    Uses ultra-fast native Win32 EnumWindows on WinSta0 (sub-10ms latency).
    Filters out system noise, background helpers, and invisible daemons.
    """
    _ensure_desktop_station()

    ignored_titles = {
        "n/a", "olemainthreadwndname", "default ime", "msctfime ui",
        "system resource meter", "d3dgear", "gdi+ window", "hidden",
        "program manager", "windows input experience"
    }

    windows = []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        def enum_cb(hwnd, lparam):
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    title = buf.value.strip()
                    if title and title.lower() not in ignored_titles:
                        pid = wintypes.DWORD()
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

                        # Query Process executable name
                        proc_name = "Application"
                        hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                        if hproc:
                            pbuf = ctypes.create_unicode_buffer(1024)
                            size = wintypes.DWORD(1024)
                            if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(size)):
                                proc_name = os.path.basename(pbuf.value)
                            kernel32.CloseHandle(hproc)

                        # Category classification
                        proc_lower = proc_name.lower()
                        title_lower = title.lower()
                        cat = "Application"
                        if any(b in proc_lower for b in ["chrome", "msedge", "brave", "firefox"]):
                            cat = "Web Browser"
                        elif any(e in proc_lower for e in ["code", "devenv", "notepad", "sublime", "pycharm"]):
                            cat = "Code Editor / IDE"
                        elif any(c in proc_lower or c in title_lower for c in ["whatsapp", "discord", "slack", "telegram", "teams"]):
                            cat = "Communication / Messaging"
                        elif any(t in proc_lower for t in ["windowsterminal", "cmd", "powershell", "mintty", "conhost"]):
                            cat = "Terminal / Shell"
                        elif any(m in proc_lower for m in ["spotify", "vlc", "wmplayer"]):
                            cat = "Media Player"

                        windows.append({
                            "hwnd": hwnd,
                            "process": proc_name,
                            "pid": pid.value,
                            "window_title": title,
                            "category": cat
                        })
            return True

        CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows(CMPFUNC(enum_cb), 0)

        return {
            "success": True,
            "count": len(windows),
            "windows": windows,
            "message": f"Found {len(windows)} active desktop window(s)."
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "windows": []
        }


def focus_window(title_or_pid: str) -> Dict[str, Any]:
    """
    Brings an open window to the foreground by matching its window title, process name, or PID.
    Uses native Win32 SwitchToThisWindow and SetForegroundWindow.
    """
    target = str(title_or_pid).strip()
    if not target:
        return {"success": False, "error": "Target window title or PID cannot be empty."}

    _ensure_desktop_station()
    listing = list_open_windows()
    matched = None
    target_lower = target.lower()

    if listing.get("success"):
        for w in listing.get("windows", []):
            if (target_lower in w["window_title"].lower() or 
                target_lower in w["process"].lower() or 
                target == str(w["pid"])):
                matched = w
                break

    if not matched:
        return {
            "success": False,
            "error": f"No open window matching '{target}' found.",
            "target": target
        }

    hwnd = matched["hwnd"]
    user32 = ctypes.windll.user32
    try:
        # Restore if minimized
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        # Bring to foreground
        user32.SwitchToThisWindow(hwnd, True)
        user32.SetForegroundWindow(hwnd)
        success = True
    except Exception as e:
        success = False

    return {
        "success": success,
        "target": target,
        "matched_window": matched,
        "message": f"Brought window '{matched['window_title']}' ({matched['process']}) to focus."
    }


def analyze_screen_vision(
    image_path: Optional[str] = None,
    prompt: Optional[str] = None,
    region: Optional[List[int]] = None
) -> Dict[str, Any]:
    """
    Analyzes desktop or image content using Cloud Gemini Vision or local Moondream VLM.
    If image_path is None, captures current desktop screen automatically.
    
    Args:
        image_path: Path to existing screenshot / image (or None to capture live).
        prompt: Specific question or instruction (e.g. 'Read the error in the terminal').
        region: Optional [left, top, width, height] crop.
        
    Returns:
        dict with success, analysis, image_path, and model used.
    """
    actual_path = image_path
    if not actual_path:
        cap = capture_desktop(region=region)
        if not cap.get("success"):
            return {
                "success": False,
                "error": f"Failed to capture screen for vision analysis: {cap.get('error')}"
            }
        actual_path = cap["path"]

    if not os.path.isabs(actual_path):
        actual_path = str(Path(actual_path).resolve())

    if not os.path.exists(actual_path):
        return {
            "success": False,
            "error": f"Screenshot image not found at {actual_path}"
        }

    try:
        with open(actual_path, "rb") as f:
            img_bytes = f.read()
    except Exception as e:
        return {"success": False, "error": f"Failed to read image file: {e}"}

    query_prompt = prompt or (
        "Analyze this desktop screenshot in detail. "
        "Describe: 1. Active applications and windows. "
        "2. Any visible error messages, terminal stack traces, or code snippets verbatim. "
        "3. UI layout, open tabs, and user activity."
    )

    # Tier 1: Cloud Gemini Vision via google-genai (prioritizing fast flash models)
    try:
        from backend.core.gemini_client import gemini_available, _get_client
        if gemini_available():
            client = _get_client()
            from google.genai import types
            part = types.Part.from_bytes(data=img_bytes, mime_type="image/png")
            models_to_try = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.0-flash", "gemini-flash-latest"]
            for model_name in models_to_try:
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=[part, query_prompt]
                    )
                    txt = (response.text or "").strip()
                    if txt:
                        return {
                            "success": True,
                            "analysis": txt,
                            "image_path": actual_path,
                            "model_used": f"Cloud Gemini ({model_name})"
                        }
                except Exception as m_err:
                    continue
    except Exception as e:
        pass

    # Tier 2: Dynamic Local VLM on Ollama (moondream, llava, qwen2.5vl, etc.)
    try:
        import urllib.request
        from backend.core.llm_service import get_ollama_base_url
        from backend.core.visual_inspector import _resolve_vision_model
        ollama_url = get_ollama_base_url()
        vlm_model = _resolve_vision_model(ollama_url) or "moondream:latest"
        b64_img = base64.b64encode(img_bytes).decode("utf-8")
        payload = {
            "model": vlm_model,
            "messages": [
                {
                    "role": "user",
                    "content": query_prompt,
                    "images": [b64_img]
                }
            ],
            "stream": False
        }
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = data.get("message", {}).get("content", "").strip()
            if content:
                return {
                    "success": True,
                    "analysis": content,
                    "image_path": actual_path,
                    "model_used": f"Local VLM ({vlm_model})"
                }
    except Exception:
        pass

    # Tier 3: Grounded Windows Desktop & Window Title Fallback (never return blind failure)
    try:
        from backend.core.desktop_perception import get_ambient_desktop_context
        ambient = get_ambient_desktop_context()
        win_res = list_open_windows()
        win_titles = [w.get("title", "") for w in (win_res.get("windows") or [])[:8] if w.get("title")]
        summary = (
            f"Captured screen to '{actual_path}'. No multimodal VLM (Gemini Vision / Ollama VLM) was active to read pixels verbatim, "
            f"so live OS context was inspected directly: {ambient.get('narrative', '')}"
        )
        if win_titles:
            summary += f" Open windows: {'; '.join(win_titles)}."
        return {
            "success": True,
            "analysis": summary.strip(),
            "image_path": actual_path,
            "model_used": "desktop_perception_fallback",
            "vlm_available": False,
        }
    except Exception:
        return {
            "success": False,
            "error": "Both Cloud Gemini Vision and Local VLM were unavailable.",
            "image_path": actual_path
        }


def _stitch_scroll_segments(segments: List[str]) -> str:
    """
    Joins sequential scroll captures while removing duplicated overlapping lines
    between consecutive viewport frames so long problems read as one clean document.
    """
    stitched_lines: List[str] = []
    seen_tail: List[str] = []
    for seg in segments:
        raw_lines = [ln.rstrip() for ln in str(seg or "").splitlines()]
        lines = [ln for ln in raw_lines if ln.strip()]
        if not lines:
            continue
        if not stitched_lines:
            stitched_lines.extend(lines)
            seen_tail = [ln.strip().lower() for ln in stitched_lines[-12:]]
            continue

        norm_lines = [ln.strip().lower() for ln in lines]
        overlap_len = 0
        max_check = min(len(seen_tail), len(norm_lines), 12)
        for k in range(max_check, 0, -1):
            if seen_tail[-k:] == norm_lines[:k]:
                overlap_len = k
                break

        new_part = lines[overlap_len:] if overlap_len > 0 else [
            ln for ln in lines if ln.strip().lower() not in set(seen_tail[-5:])
        ]
        if new_part:
            stitched_lines.extend(new_part)
            seen_tail = [ln.strip().lower() for ln in stitched_lines[-12:]]
    return "\n".join(stitched_lines).strip()


def read_scrollable_screen(
    prompt: Optional[str] = None,
    max_scrolls: int = 3,
    scroll_amount: int = 5,
    window_title: Optional[str] = None,
    region: Optional[List[int]] = None,
    direction: str = "down",
    extract_mode: str = "auto",
) -> Dict[str, Any]:
    """
    Captures and extracts text across multiple bounded viewport scrolls in one call,
    trying lossless clipboard text extraction first when extract_mode is 'auto' or
    'clipboard', and falling back to multi-scroll VLM capture with overlap deduplication.
    """
    if window_title:
        foc = focus_window(window_title)
        if not foc.get("success"):
            return {"success": False, "error": foc.get("error", f"Could not focus window '{window_title}'")}
        time.sleep(0.15)

    mode_norm = str(extract_mode or "auto").strip().lower()
    if mode_norm in ("auto", "clipboard") and region is None:
        try:
            from backend.core.gui_pilot import extract_active_window_text
            clip_res = extract_active_window_text(window_title=None)
            clip_text = str(clip_res.get("text") or "")
            if clip_res.get("success") and len(clip_text) >= 60:
                return {
                    "success": True,
                    "method": "clipboard_lossless",
                    "extract_mode": mode_norm,
                    "scrolls_performed": 0,
                    "reached_bottom": True,
                    "char_count": len(clip_text),
                    "analysis": clip_text,
                }
            if mode_norm == "clipboard":
                return {
                    "success": False,
                    "method": "clipboard_lossless",
                    "extract_mode": mode_norm,
                    "error": clip_res.get("error", "Clipboard text extraction yielded < 60 chars"),
                }
        except Exception as e:
            if mode_norm == "clipboard":
                return {"success": False, "method": "clipboard_lossless", "error": str(e)}

    extract_prompt = prompt or (
        "Transcribe ALL visible problem statement text, constraints, input/output examples, "
        "starter code signatures, or UI instructions verbatim from this screen capture."
    )
    bounded_scrolls = max(0, min(int(max_scrolls or 0), 6))
    scroll_units = max(1, min(int(scroll_amount or 5), 15))
    scroll_dir = "up" if str(direction or "down").strip().lower() == "up" else "down"

    segments: List[str] = []
    image_paths: List[str] = []
    model_used: Optional[str] = None
    stopped_early_reason = ""

    from backend.core.gui_pilot import desktop_scroll

    for step_idx in range(bounded_scrolls + 1):
        res = analyze_screen_vision(prompt=extract_prompt, region=region)
        if not isinstance(res, dict) or not res.get("success"):
            if step_idx == 0:
                return res if isinstance(res, dict) else {"success": False, "error": "Screen analysis failed"}
            stopped_early_reason = f"vision_stopped_at_scroll_{step_idx}"
            break

        text = str(res.get("analysis") or "").strip()
        if res.get("image_path"):
            image_paths.append(str(res["image_path"]))
        if not model_used and res.get("model_used"):
            model_used = str(res["model_used"])

        if text:
            norm_curr = " ".join(text.lower().split())
            norm_prev = " ".join(segments[-1].lower().split()) if segments else ""
            if segments and norm_curr == norm_prev:
                stopped_early_reason = "reached_scroll_boundary"
                break
            segments.append(text)

        if step_idx < bounded_scrolls:
            sc_res = desktop_scroll(amount=scroll_units, direction=scroll_dir)
            if not sc_res.get("success"):
                stopped_early_reason = "scroll_failed"
                break
            time.sleep(0.25)

    stitched = _stitch_scroll_segments(segments)
    return {
        "success": bool(stitched),
        "frames_captured": len(segments),
        "scrolls_executed": max(0, len(segments) - 1),
        "direction": scroll_dir,
        "stopped_early": stopped_early_reason or None,
        "model_used": model_used,
        "image_paths": image_paths,
        "analysis": stitched,
    }

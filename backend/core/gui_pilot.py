"""
GUI Pilot - Phase 4: Desktop Mouse, Keyboard & GUI Automation for Unleash AI Assistant.

Enables Unleash to:
1. Click anywhere on desktop or within application windows (left, right, double-click).
2. Type arbitrary Unicode text into focused desktop inputs (e.g. WhatsApp, VS Code, Notepad, Terminal).
3. Trigger native Windows keyboard shortcuts and hotkeys (Ctrl+C, Ctrl+V, Win+D, Alt+Tab, Enter, Esc).
4. Move cursor and scroll desktop content.
5. Inspect cursor coordinates and screen metrics in real time.

Built on pure native Win32 API (SendInput, SetCursorPos, WinSta0) for zero-dependency,
sub-millisecond execution and complete Windows 11 compatibility.
"""

import os
import sys
import time
import json
import ctypes
import threading
import subprocess
from typing import Dict, Any, List, Optional, Tuple

_UI_HOT_CACHE_LOCK = threading.RLock()
_UI_HOT_CACHE: Dict[Tuple[int, str], Dict[str, Any]] = {}
_UI_HOT_CACHE_MAX = 128
_UI_HOT_CACHE_TTL_SEC = 120.0
_UI_HOT_CACHE_STATS: Dict[str, int] = {"hits": 0, "misses": 0, "evictions": 0, "heals": 0}


def get_uia_cache_stats() -> Dict[str, int]:
    """Returns live hit/miss/eviction/self-heal counters for the UIA Hot Cache."""
    with _UI_HOT_CACHE_LOCK:
        return {"size": len(_UI_HOT_CACHE), **_UI_HOT_CACHE_STATS}


def clear_uia_hot_cache(hwnd: Optional[int] = None) -> int:
    """Clears all cached UIA button shortcuts (or just entries for one closed/stale hwnd)."""
    with _UI_HOT_CACHE_LOCK:
        if hwnd is None:
            n = len(_UI_HOT_CACHE)
            _UI_HOT_CACHE.clear()
            _UI_HOT_CACHE_STATS["evictions"] += n
            return n
        stale = [k for k in _UI_HOT_CACHE if k[0] == int(hwnd)]
        for k in stale:
            _UI_HOT_CACHE.pop(k, None)
        _UI_HOT_CACHE_STATS["evictions"] += len(stale)
        return len(stale)


def _get_foreground_hwnd() -> int:
    if os.name != "nt" or user32 is None:
        return 0
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _get_live_window_meta(hwnd: int) -> Optional[Dict[str, Any]]:
    """Fast (~0.3ms) Win32 check: window alive, title unchanged, screen bounds."""
    if os.name != "nt" or user32 is None or not hwnd:
        return None
    try:
        if not user32.IsWindow(int(hwnd)):
            return None
        length = user32.GetWindowTextLengthW(int(hwnd))
        buf = ctypes.create_unicode_buffer(max(1, length + 1))
        user32.GetWindowTextW(int(hwnd), buf, length + 1)
        rect = wintypes.RECT()
        ok_rect = bool(user32.GetWindowRect(int(hwnd), ctypes.byref(rect)))
        bounds = (rect.left, rect.top, rect.right, rect.bottom) if ok_rect else None
        return {"hwnd": int(hwnd), "title": buf.value, "rect": bounds}
    except Exception:
        return None


def _lookup_uia_hot_cache(hwnd: int, target_desc: str) -> Optional[Dict[str, Any]]:
    """
    Self-healing lookup (~1ms):
    1. Checks (hwnd, normalized_target) exists & is within TTL.
    2. Verifies window is still open, title matches, and window bounds haven't shifted/resized.
    3. Evicts stale entries immediately so caller re-scans once.
    """
    key = (int(hwnd), _norm_ui_key(target_desc))
    if not key[0] or not key[1]:
        return None
    with _UI_HOT_CACHE_LOCK:
        entry = _UI_HOT_CACHE.get(key)
        if not entry:
            _UI_HOT_CACHE_STATS["misses"] += 1
            return None
        if (time.monotonic() - float(entry.get("cached_at", 0.0))) > _UI_HOT_CACHE_TTL_SEC:
            _UI_HOT_CACHE.pop(key, None)
            _UI_HOT_CACHE_STATS["evictions"] += 1
            _UI_HOT_CACHE_STATS["misses"] += 1
            return None

    meta = _get_live_window_meta(hwnd)
    if not meta or meta["title"] != entry.get("window_title"):
        clear_uia_hot_cache(hwnd)
        with _UI_HOT_CACHE_LOCK:
            _UI_HOT_CACHE_STATS["misses"] += 1
        return None
    bounds = meta.get("rect")
    cx, cy = int(entry["x"]), int(entry["y"])
    if bounds and not (bounds[0] <= cx <= bounds[2] and bounds[1] <= cy <= bounds[3]):
        with _UI_HOT_CACHE_LOCK:
            _UI_HOT_CACHE.pop(key, None)
            _UI_HOT_CACHE_STATS["evictions"] += 1
            _UI_HOT_CACHE_STATS["misses"] += 1
        return None
    if entry.get("window_rect") and bounds and entry["window_rect"] != bounds:
        clear_uia_hot_cache(hwnd)
        with _UI_HOT_CACHE_LOCK:
            _UI_HOT_CACHE_STATS["misses"] += 1
        return None

    with _UI_HOT_CACHE_LOCK:
        entry["hits"] = int(entry.get("hits", 0)) + 1
        _UI_HOT_CACHE_STATS["hits"] += 1
        return dict(entry)


def _store_uia_hot_cache(hwnd: int, window_title: str, target_desc: str, el: Dict[str, Any], window_rect: Any = None) -> None:
    key = (int(hwnd), _norm_ui_key(target_desc))
    if not key[0] or not key[1] or el.get("x") is None or el.get("y") is None:
        return
    with _UI_HOT_CACHE_LOCK:
        if len(_UI_HOT_CACHE) >= _UI_HOT_CACHE_MAX and key not in _UI_HOT_CACHE:
            oldest = next(iter(_UI_HOT_CACHE))
            _UI_HOT_CACHE.pop(oldest, None)
        _UI_HOT_CACHE[key] = {
            "hwnd": key[0],
            "window_title": str(window_title or ""),
            "window_rect": window_rect,
            "name": str(el.get("name") or ""),
            "type": str(el.get("type") or ""),
            "x": int(el["x"]),
            "y": int(el["y"]),
            "cached_at": time.monotonic(),
            "hits": 0,
        }

if os.name == "nt":
    from ctypes import wintypes
    user32 = ctypes.windll.user32
else:
    wintypes = None
    user32 = None

def _ensure_desktop_station():
    """Attaches current thread to interactive desktop WinSta0\\Default if running in subshell."""
    if os.name != "nt" or user32 is None:
        return
    try:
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


if os.name == "nt":
    # Win32 INPUT Structures
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("u", _INPUT_UNION),
        ]

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800

# Virtual Key Mappings
VK_MAP = {
    # Modifiers
    "ctrl": 0x11, "control": 0x11, "lctrl": 0xA2, "rctrl": 0xA3,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1,
    "alt": 0x12, "lalt": 0xA4, "ralt": 0xA5,
    "win": 0x5B, "windows": 0x5B, "cmd": 0x5B, "lwin": 0x5B, "rwin": 0x5C,

    # Control Keys
    "enter": 0x0D, "return": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "spacebar": 0x20,
    "tab": 0x09,
    "backspace": 0x08, "bs": 0x08,
    "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21,
    "pagedown": 0x22, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "capslock": 0x14,

    # Function Keys
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def _send_vk(vk_code: int, keyup: bool = False):
    """Sends a single virtual key event."""
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki.wVk = vk_code
    inp.u.ki.wScan = 0
    inp.u.ki.dwFlags = KEYEVENTF_KEYUP if keyup else 0
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _send_unicode_char(ch: str):
    """Sends a Unicode character keystroke (press + release)."""
    code = ord(ch)
    # Key down
    inp_down = INPUT()
    inp_down.type = INPUT_KEYBOARD
    inp_down.u.ki.wVk = 0
    inp_down.u.ki.wScan = code
    inp_down.u.ki.dwFlags = KEYEVENTF_UNICODE

    # Key up
    inp_up = INPUT()
    inp_up.type = INPUT_KEYBOARD
    inp_up.u.ki.wVk = 0
    inp_up.u.ki.wScan = code
    inp_up.u.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP

    inputs = (INPUT * 2)(inp_down, inp_up)
    user32.SendInput(2, inputs, ctypes.sizeof(INPUT))


def desktop_cursor_pos() -> Dict[str, Any]:
    """Returns the current mouse cursor coordinates and screen resolution."""
    _ensure_desktop_station()
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    w = user32.GetSystemMetrics(0)
    h = user32.GetSystemMetrics(1)
    return {
        "success": True,
        "x": pt.x,
        "y": pt.y,
        "screen_width": w,
        "screen_height": h,
        "message": f"Cursor at ({pt.x}, {pt.y}) on {w}x{h} screen"
    }


def desktop_move(x: int, y: int) -> Dict[str, Any]:
    """Moves the mouse cursor to absolute coordinates (x, y)."""
    _ensure_desktop_station()
    user32.SetCursorPos(int(x), int(y))
    return {
        "success": True,
        "x": int(x),
        "y": int(y),
        "message": f"Mouse cursor moved to ({x}, {y})"
    }


def desktop_click(
    x: Optional[int] = None,
    y: Optional[int] = None,
    button: str = "left",
    clicks: int = 1
) -> Dict[str, Any]:
    """
    Clicks at the specified desktop coordinates (or at current cursor position).
    
    Args:
        x: Optional target X coordinate (None uses current cursor pos).
        y: Optional target Y coordinate (None uses current cursor pos).
        button: 'left' (default), 'right', or 'middle'.
        clicks: 1 for single click, 2 for double click.
    """
    _ensure_desktop_station()
    if x is not None and y is not None:
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.02)

    # Get current pos for reporting
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    curr_x, curr_y = pt.x, pt.y

    b_lower = button.lower().strip()
    if b_lower == "right":
        down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif b_lower == "middle":
        down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    for i in range(max(1, int(clicks))):
        user32.mouse_event(down_flag, 0, 0, 0, 0)
        time.sleep(0.02)
        user32.mouse_event(up_flag, 0, 0, 0, 0)
        if clicks > 1 and i < clicks - 1:
            time.sleep(0.06)

    action_name = "double-click" if clicks == 2 else f"{button}-click"
    return {
        "success": True,
        "action": action_name,
        "button": button,
        "clicks": clicks,
        "x": curr_x,
        "y": curr_y,
        "message": f"Performed {action_name} at ({curr_x}, {curr_y})"
    }


def desktop_type(
    text: str,
    press_enter: bool = False,
    interval_ms: int = 5
) -> Dict[str, Any]:
    """
    Types text into the active desktop window with full Unicode support.
    
    Args:
        text: String of text to type.
        press_enter: Whether to press Enter after typing.
        interval_ms: Milliseconds delay between keystrokes.
    """
    _ensure_desktop_station()
    if not text and not press_enter:
        return {"success": False, "error": "No text or action specified."}

    for ch in text:
        if ch == "\n":
            _send_vk(0x0D, keyup=False)
            _send_vk(0x0D, keyup=True)
        else:
            _send_unicode_char(ch)
        if interval_ms > 0:
            time.sleep(interval_ms / 1000.0)

    if press_enter:
        time.sleep(0.05)
        _send_vk(0x0D, keyup=False)
        _send_vk(0x0D, keyup=True)

    preview = (text[:40] + "...") if len(text) > 40 else text
    return {
        "success": True,
        "typed_chars": len(text),
        "pressed_enter": press_enter,
        "message": f"Typed '{preview}' into active window{' [with Enter]' if press_enter else ''}"
    }


def desktop_hotkey(keys: str) -> Dict[str, Any]:
    """
    Executes a keyboard shortcut (e.g. 'ctrl+c', 'ctrl+v', 'alt+tab', 'win+d', 'ctrl+shift+p', 'enter').
    
    Args:
        keys: Plus- or space-separated key combinations (e.g. 'ctrl+s', 'alt+f4', 'win+d').
    """
    _ensure_desktop_station()
    key_str = keys.strip().lower()
    if not key_str:
        return {"success": False, "error": "No hotkey combination specified."}

    # Normalize tokens
    tokens = [t.strip() for t in key_str.replace("+", " ").split() if t.strip()]
    if not tokens:
        return {"success": False, "error": f"Invalid hotkey '{keys}'"}

    vk_codes = []
    for token in tokens:
        if token in VK_MAP:
            vk_codes.append(VK_MAP[token])
        elif len(token) == 1 and token.isalnum():
            # Win32 alphanumeric VK code is uppercase ASCII code
            vk_codes.append(ord(token.upper()))
        else:
            return {"success": False, "error": f"Unrecognized key token '{token}' in '{keys}'"}

    # Press keys in forward sequence
    for vk in vk_codes:
        _send_vk(vk, keyup=False)
        time.sleep(0.01)

    time.sleep(0.03)

    # Release keys in reverse sequence
    for vk in reversed(vk_codes):
        _send_vk(vk, keyup=True)
        time.sleep(0.01)

    return {
        "success": True,
        "hotkey": keys,
        "keys_pressed": tokens,
        "message": f"Executed hotkey '{keys}' successfully."
    }


def desktop_scroll(amount: int = 3, direction: str = "down") -> Dict[str, Any]:
    """
    Scrolls the mouse wheel at current cursor position.
    
    Args:
        amount: Number of scroll notches (default 3).
        direction: 'down' (default) or 'up'.
    """
    _ensure_desktop_station()
    clicks = max(1, int(amount))
    delta = clicks * 120
    if direction.lower().strip() == "down":
        delta = -delta

    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
    return {
        "success": True,
        "direction": direction,
        "amount": clicks,
        "message": f"Scrolled mouse wheel {direction} ({clicks} units)."
    }


def _configure_win32_clipboard_fns():
    if os.name != "nt" or user32 is None:
        return None, None
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    return kernel32, user32


def get_desktop_clipboard() -> Optional[str]:
    """Reads current CF_UNICODETEXT clipboard string safely on Windows (or None)."""
    if os.name != "nt":
        return None
    kernel32, u32 = _configure_win32_clipboard_fns()
    if not kernel32 or not u32:
        return None
    CF_UNICODETEXT = 13
    for _ in range(3):
        if u32.OpenClipboard(None):
            try:
                handle = u32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return None
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return None
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                u32.CloseClipboard()
        time.sleep(0.025)
    return None


def set_desktop_clipboard(text: str) -> Dict[str, Any]:
    """Sets Unicode text into the Windows clipboard safely without keystroke mangling."""
    if os.name != "nt":
        return {"success": False, "error": "Clipboard paste requires Windows desktop runtime."}
    _ensure_desktop_station()
    normalized = str(text or "").replace("\r\n", "\n").replace("\n", "\r\n")
    kernel32, u32 = _configure_win32_clipboard_fns()
    if kernel32 and u32:
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        encoded = normalized.encode("utf-16-le") + b"\x00\x00"
        for _ in range(6):
            if u32.OpenClipboard(None):
                hmem = None
                try:
                    u32.EmptyClipboard()
                    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
                    if not hmem:
                        raise MemoryError("GlobalAlloc failed")
                    ptr = kernel32.GlobalLock(hmem)
                    if not ptr:
                        raise RuntimeError("GlobalLock failed")
                    try:
                        ctypes.memmove(ptr, encoded, len(encoded))
                    finally:
                        kernel32.GlobalUnlock(hmem)
                    if not u32.SetClipboardData(CF_UNICODETEXT, hmem):
                        raise RuntimeError("SetClipboardData failed")
                    hmem = None  # Owned by Windows after SetClipboardData succeeds
                    return {"success": True, "chars": len(text)}
                except Exception as exc:
                    if hmem:
                        kernel32.GlobalFree(hmem)
                    last_err = str(exc)
                finally:
                    u32.CloseClipboard()
            else:
                last_err = "OpenClipboard busy"
            time.sleep(0.04)
    else:
        last_err = "Win32 clipboard unavailable"

    # Fallback via PowerShell stdin (zero shell quoting issues)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "$raw = [Console]::In.ReadToEnd(); Set-Clipboard -Value $raw"],
            input=normalized,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return {"success": True, "chars": len(text)}
        return {"success": False, "error": proc.stderr.strip() or last_err}
    except Exception as exc:
        return {"success": False, "error": f"{last_err}; PowerShell fallback failed: {exc}"}


def desktop_paste(
    text: str,
    clear_existing: bool = False,
    press_enter: bool = False,
    restore_clipboard: bool = True,
) -> Dict[str, Any]:
    """
    Pastes multi-line text or code cleanly into the focused window via Clipboard + Ctrl+V,
    avoiding web-IDE auto-closing brackets and auto-indentation corruption.
    """
    _ensure_desktop_station()
    if text is None or (text == "" and not clear_existing):
        return {"success": False, "error": "No text provided to paste."}

    prev_clip = get_desktop_clipboard() if restore_clipboard else None
    clip_res = set_desktop_clipboard(text)
    if not clip_res.get("success"):
        return {"success": False, "error": clip_res.get("error", "Failed to set clipboard")}

    try:
        if clear_existing:
            desktop_hotkey("ctrl+a")
            time.sleep(0.04)
        hotkey_res = desktop_hotkey("ctrl+v")
        if not hotkey_res.get("success"):
            return {"success": False, "error": hotkey_res.get("error", "Ctrl+V failed")}
        time.sleep(0.06)
        if press_enter:
            desktop_hotkey("enter")
        preview = (text[:40] + "...") if len(text) > 40 else text
        return {
            "success": True,
            "pasted_chars": len(text),
            "cleared_existing": bool(clear_existing),
            "pressed_enter": bool(press_enter),
            "message": f"Pasted '{preview}' via clipboard{' (replaced existing)' if clear_existing else ''}",
        }
    finally:
        if restore_clipboard and prev_clip is not None:
            time.sleep(0.05)
            set_desktop_clipboard(prev_clip)


_CLIPBOARD_PROBE_SENTINEL = "__UNLEASH_CLIP_PROBE_7f3a__"


def extract_active_window_text(
    window_title: Optional[str] = None,
    max_chars: int = 8000,
) -> Dict[str, Any]:
    """
    Losslessly extracts text from the active (or titled) desktop/browser window via
    Select-All + Copy into the OS clipboard, using a sentinel guard and restoring
    the user's prior clipboard contents in a finally block.
    """
    if window_title:
        try:
            from backend.core.vision_pilot import focus_window
            foc = focus_window(window_title)
            if not foc.get("success"):
                return {"success": False, "error": foc.get("error", f"Could not focus '{window_title}'")}
            time.sleep(0.15)
        except Exception as e:
            return {"success": False, "error": str(e)}

    prev_clip = get_desktop_clipboard()
    select_key = "command+a" if sys.platform == "darwin" else "ctrl+a"
    copy_key = "command+c" if sys.platform == "darwin" else "ctrl+c"

    try:
        probe = set_desktop_clipboard(_CLIPBOARD_PROBE_SENTINEL)
        if not probe.get("success"):
            return {"success": False, "error": probe.get("error", "Clipboard write failed")}
        time.sleep(0.04)

        sel_res = desktop_hotkey(select_key)
        if not sel_res.get("success"):
            return {"success": False, "error": sel_res.get("error", "Select-All hotkey failed")}
        time.sleep(0.08)

        copy_res = desktop_hotkey(copy_key)
        if not copy_res.get("success"):
            return {"success": False, "error": copy_res.get("error", "Copy hotkey failed")}
        time.sleep(0.12)

        extracted = get_desktop_clipboard()
        try:
            desktop_hotkey("right")
        except Exception:
            pass

        if not extracted or extracted == _CLIPBOARD_PROBE_SENTINEL:
            return {"success": False, "error": "Selection copy produced no selectable text"}

        cleaned = extracted.strip()
        if not cleaned:
            return {"success": False, "error": "Extracted window text was empty"}

        limit = max(256, min(int(max_chars or 8000), 32000))
        truncated = len(cleaned) > limit
        text_out = cleaned[:limit]
        return {
            "success": True,
            "method": "clipboard_select_all",
            "char_count": len(text_out),
            "truncated": truncated,
            "text": text_out,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        if prev_clip is not None:
            time.sleep(0.04)
            set_desktop_clipboard(prev_clip)
        else:
            try:
                set_desktop_clipboard("")
            except Exception:
                pass


def list_ui_elements(window_title: Optional[str] = None, limit: int = 35) -> Dict[str, Any]:
    """
    Inspects real native desktop UI controls via Windows UI Automation:
    returns window metadata, focused element, modal dialogs, and control bounds
    (name, type, automation_id, is_enabled, has_focus, x, y, w, h).
    """
    if os.name != "nt":
        return {"status": "error", "error": "Native UI Automation currently supported on Windows hosts only."}

    safe_limit = max(1, min(int(limit or 35), 80))
    title_filter = str(window_title or "").replace("'", "''").strip()

    ps_script = f"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::RootElement
$target = $null
if ('{title_filter}' -ne '') {{
    $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($w in $wins) {{
        if ($w.Current.Name -like '*{title_filter}*') {{ $target = $w; break }}
    }}
}}
$focused = [System.Windows.Automation.AutomationElement]::FocusedElement
if ($null -eq $target -and $null -ne $focused) {{
    $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
    $curr = $focused
    while ($null -ne $curr -and $walker.GetParent($curr) -ne $root) {{
        $curr = $walker.GetParent($curr)
    }}
    $target = $curr
}}
if ($null -eq $target) {{
    try {{
        $fgType = Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();' -Name 'Win32FgUia' -Namespace 'UnleashUia' -PassThru -ErrorAction SilentlyContinue
        $fgHwnd = $fgType::GetForegroundWindow()
        if ($fgHwnd -ne [IntPtr]::Zero) {{
            $target = [System.Windows.Automation.AutomationElement]::FromHandle($fgHwnd)
        }}
    }} catch {{}}
}}
if ($null -eq $target) {{ Write-Output '{{"window_name":"","focused":null,"dialogs":[],"elements":[]}}'; exit 0 }}

$focusedInfo = $null
if ($null -ne $focused) {{
    try {{
        $focusedInfo = [PSCustomObject]@{{
            name = ($focused.Current.Name -replace '\\s+', ' ').Trim()
            type = ($focused.Current.ControlType.ProgrammaticName -replace '^ControlType\\.','')
            automation_id = [string]$focused.Current.AutomationId
        }}
    }} catch {{}}
}}

$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::MenuItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::CheckBox)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ComboBox)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Hyperlink)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TreeItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::RadioButton))
)
$els = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$out = @()
foreach ($el in $els) {{
    if ($out.Count -ge {safe_limit}) {{ break }}
    $r = $el.Current.BoundingRectangle
    if ($r.Width -lt 4 -or $r.Height -lt 4 -or [double]::IsInfinity($r.X)) {{ continue }}
    $name = ($el.Current.Name -replace '\\s+', ' ').Trim()
    $aid = ([string]$el.Current.AutomationId -replace '\\s+', ' ').Trim()
    if ($name -eq '' -and $aid -eq '') {{ continue }}
    $cx = [int]($r.X + ($r.Width / 2))
    $cy = [int]($r.Y + ($r.Height / 2))
    $out += [PSCustomObject]@{{
        name = $name.Substring(0, [Math]::Min(60, $name.Length))
        type = $el.Current.ControlType.ProgrammaticName -replace '^ControlType\\.',''
        automation_id = $aid.Substring(0, [Math]::Min(50, $aid.Length))
        is_enabled = [bool]$el.Current.IsEnabled
        has_focus = [bool]$el.Current.HasKeyboardFocus
        x = $cx
        y = $cy
        w = [int]$r.Width
        h = [int]$r.Height
    }}
}}
$dlgCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Window)
$subWins = $target.FindAll([System.Windows.Automation.TreeScope]::Children, $dlgCond)
$dlgs = @()
foreach ($dw in $subWins) {{
    $dn = ($dw.Current.Name -replace '\\s+', ' ').Trim()
    if ($dn -ne '') {{ $dlgs += $dn }}
}}
$payload = [PSCustomObject]@{{
    window_name = ($target.Current.Name -replace '\\s+', ' ').Trim()
    focused = $focusedInfo
    dialogs = $dlgs
    elements = $out
}}
$payload | ConvertTo-Json -Depth 4 -Compress
"""
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=7,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return {"status": "success", "window_filter": title_filter or "focused", "window_name": "", "focused": None, "dialogs": [], "count": 0, "elements": []}
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            elements = parsed
            w_name = ""
            focused = None
            dialogs = []
        elif isinstance(parsed, dict) and "elements" in parsed:
            elements = parsed.get("elements") or []
            if isinstance(elements, dict):
                elements = [elements]
            w_name = str(parsed.get("window_name") or "")
            focused = parsed.get("focused")
            dialogs = parsed.get("dialogs") or []
            if isinstance(dialogs, str):
                dialogs = [dialogs]
        else:
            elements = [parsed] if isinstance(parsed, dict) else []
            w_name = ""
            focused = None
            dialogs = []

        return {
            "status": "success",
            "window_filter": title_filter or "focused",
            "window_name": w_name,
            "focused": focused,
            "dialogs": dialogs,
            "count": len(elements),
            "elements": elements,
        }
    except Exception as e:
        return {"status": "error", "error": f"UI Automation inspection failed: {str(e)}"}


def get_ui_state_snapshot(window_title: Optional[str] = None, limit: int = 30) -> Dict[str, Any]:
    """Captures lightweight foreground window + UIA focused/dialog/element signature for before/after verification."""
    import hashlib
    win_meta = {"title": "", "process": ""}
    try:
        from backend.core.workstation_sensors import get_live_active_window
        w = get_live_active_window()
        if isinstance(w, dict):
            win_meta["title"] = str(w.get("title") or "")
            win_meta["process"] = str(w.get("process") or "")
    except Exception:
        pass

    uia = list_ui_elements(window_title=window_title, limit=limit)
    elements = uia.get("elements", []) if isinstance(uia, dict) else []
    focused = uia.get("focused") if isinstance(uia, dict) else None
    dialogs = [str(d) for d in (uia.get("dialogs") or [])] if isinstance(uia, dict) else []
    w_name = str(uia.get("window_name") or win_meta["title"]) if isinstance(uia, dict) else win_meta["title"]

    sig_parts = [
        win_meta["title"],
        w_name,
        json.dumps(focused or {}, sort_keys=True),
        json.dumps(dialogs, sort_keys=True),
        "|".join(f"{e.get('type')}:{e.get('name')}:{e.get('automation_id')}:{e.get('has_focus')}" for e in elements[:15]),
    ]
    ui_sig = hashlib.sha1("\n".join(sig_parts).encode("utf-8", errors="ignore")).hexdigest()[:16]
    return {
        "window_title": win_meta["title"] or w_name,
        "process": win_meta["process"],
        "focused": focused,
        "dialogs": dialogs,
        "elements": elements,
        "ui_signature": ui_sig,
    }


def _norm_ui_key(text: str) -> str:
    import re
    return re.sub(r"\s+", "_", re.sub(r"[^\w\s]", "", (text or "").lower())).strip("_")


def _recall_ui_habit(process_name: str, target_desc: str) -> Optional[Dict[str, Any]]:
    """Recalls a previously verified UIA element selector from memory_pilot procedural_habits."""
    proc_k = _norm_ui_key(process_name or "global") or "global"
    targ_k = _norm_ui_key(target_desc)
    if not targ_k:
        return None
    habit_key = f"ui::{proc_k}::{targ_k[:80]}"
    try:
        from backend.core.memory_pilot import get_db_connection
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT rule_text, strength FROM procedural_habits WHERE habit_key = ?",
                (habit_key,),
            ).fetchone()
            if row and row["rule_text"]:
                obj = json.loads(row["rule_text"])
                if isinstance(obj, dict):
                    obj["strength"] = row["strength"]
                    return obj
    except Exception:
        pass
    return None


def _save_ui_habit(process_name: str, target_desc: str, el: Dict[str, Any], strategy: str) -> None:
    """Persists a verified UIA selector into memory_pilot procedural_habits for future self-healing speed."""
    proc_k = _norm_ui_key(process_name or "global") or "global"
    targ_k = _norm_ui_key(target_desc)
    if not targ_k or not isinstance(el, dict):
        return
    habit_key = f"ui::{proc_k}::{targ_k[:80]}"
    payload = {
        "name": str(el.get("name") or ""),
        "type": str(el.get("type") or ""),
        "automation_id": str(el.get("automation_id") or ""),
        "strategy": strategy,
    }
    try:
        from backend.core.memory_pilot import store_procedural_habit
        store_procedural_habit("desktop_ui", habit_key, json.dumps(payload, ensure_ascii=False), strength=1.0)
    except Exception:
        pass
    try:
        from backend.core.habit_miner import record_behavior_feedback
        record_behavior_feedback(target_desc, delta=0.15, source="ui_habit_verified")
    except Exception:
        pass


def _resolve_selector_in_elements(selector: Dict[str, Any], elements: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Matches a saved procedural selector (by automation_id, then exact name+type) against live UIA elements."""
    aid = str(selector.get("automation_id") or "").strip().lower()
    s_name = str(selector.get("name") or "").strip().lower()
    s_type = str(selector.get("type") or "").strip().lower()
    enabled = [e for e in elements if e.get("is_enabled", True)]
    if aid:
        for e in enabled:
            if str(e.get("automation_id") or "").strip().lower() == aid:
                return e
    if s_name:
        for e in enabled:
            if str(e.get("name") or "").strip().lower() == s_name and (not s_type or str(e.get("type") or "").strip().lower() == s_type):
                return e
    return None


def _normalize_uia_match_text(text: str) -> str:
    """Normalizes dotted acronyms (e.g. 'T.A.V' -> 'tav'), emojis, and punctuation for UIA matching."""
    import re
    s = str(text or "").strip().lower()
    # Collapse single-letter dotted acronyms like "t.a.v." -> "tav"
    s = re.sub(r"\b(?:[a-z]\.){1,}[a-z]\.?", lambda m: m.group(0).replace(".", ""), s)
    # Strip emojis / non-alphanumeric punctuation to spaces and squeeze whitespace
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def _match_uia_element_semantic(
    target_desc: str,
    elements: List[Dict[str, Any]],
    exclude_coords: Optional[set] = None,
) -> Tuple[Optional[Dict[str, Any]], float, str]:
    """
    Matches a natural-language target description against live Windows UIA elements:
    1. Acronym/punctuation-normalized literal, automation_id, and token overlap scoring.
    2. Semantic Ollama embedding similarity via tool_rag if literal confidence < 0.78.
    """
    import re
    clean = (target_desc or "").strip().lower()
    clean_norm = _normalize_uia_match_text(clean)
    if (not clean and not clean_norm) or not elements:
        return None, 0.0, "none"

    excl = exclude_coords or set()
    candidates = [
        e for e in elements
        if e.get("is_enabled", True)
        and (e.get("x"), e.get("y")) not in excl
        and e.get("x") is not None
        and e.get("y") is not None
    ]
    if not candidates:
        return None, 0.0, "none"

    q_drop = {"the", "a", "an", "button", "icon", "click", "press", "tab", "box", "field", "chat", "open"}
    raw_q_tokens = re.findall(r"[a-z0-9]+", clean_norm)
    q_tokens = {t for t in raw_q_tokens if len(t) >= 2 and t not in q_drop} or {t for t in raw_q_tokens if t not in q_drop}
    clean_compact = clean_norm.replace(" ", "")
    best_lit: Optional[Dict[str, Any]] = None
    best_lit_score = 0.0
    for e in candidates:
        name = str(e.get("name") or "").strip().lower()
        name_norm = _normalize_uia_match_text(name)
        name_compact = name_norm.replace(" ", "")
        aid = str(e.get("automation_id") or "").strip().lower()
        aid_norm = _normalize_uia_match_text(aid)
        ctype = str(e.get("type") or "").strip().lower()
        score = 0.0
        if name == clean or (aid and aid == clean) or (name_norm and name_norm == clean_norm) or (aid_norm and aid_norm == clean_norm):
            score = 0.98
        elif (
            clean in name
            or (name and len(name) >= 3 and name in clean)
            or (clean_norm and len(clean_norm) >= 3 and clean_norm in name_norm)
            or (name_norm and len(name_norm) >= 3 and name_norm in clean_norm)
            or (name_compact and len(name_compact) >= 3 and (name_compact in clean_compact or clean_compact in name_compact))
        ):
            score = 0.86
        elif q_tokens:
            e_tokens = set(re.findall(r"[a-z0-9]+", f"{name_norm} {aid_norm}"))
            if e_tokens:
                overlap = len(q_tokens & e_tokens) / max(len(q_tokens), 1)
                score = overlap * 0.78
                if ctype and ctype in clean_norm:
                    score = min(0.92, score + 0.08)
        if score > best_lit_score:
            best_lit_score = score
            best_lit = e

    if best_lit and best_lit_score >= 0.72:
        return best_lit, best_lit_score, "uia_literal"

    # Semantic Ollama vector ranking across candidate element labels
    try:
        from backend.core.tool_rag import embed_prompt_cached, _ollama_embed_batch
        q_vec = embed_prompt_cached(target_desc, timeout=4.0)
        labels = [
            f"{e.get('name', '').strip()} ({e.get('type', '').strip()})".strip()
            if e.get("name") else f"{e.get('type', '')} {e.get('automation_id', '')}".strip()
            for e in candidates[:25]
        ]
        e_vecs = _ollama_embed_batch(labels, timeout=6.0) if (q_vec and labels) else []
        if q_vec and len(e_vecs) == len(labels):
            import math
            def _cos(a, b):
                dot = sum(x * y for x, y in zip(a, b))
                na = math.sqrt(sum(x * x for x in a))
                nb = math.sqrt(sum(y * y for y in b))
                return (dot / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0

            best_vec_el = None
            best_vec_score = 0.0
            for e, v in zip(candidates[:25], e_vecs):
                sc = _cos(q_vec, v)
                if sc > best_vec_score:
                    best_vec_score = sc
                    best_vec_el = e
            if best_vec_el and best_vec_score >= max(0.54, best_lit_score):
                return best_vec_el, best_vec_score, "uia_semantic"
    except Exception:
        pass

    if best_lit and best_lit_score >= 0.50:
        return best_lit, best_lit_score, "uia_token"
    return None, 0.0, "none"


def execute_self_healing_gui_action(
    action: str,
    target: Optional[str] = None,
    text: str = "",
    key: str = "",
    x: Optional[int] = None,
    y: Optional[int] = None,
    window_title: Optional[str] = None,
    amount: int = 3,
    press_enter: bool = False,
    clear_existing: bool = False,
) -> Dict[str, Any]:
    """
    Top-tier Self-Healing Desktop Execution Engine:
    1. Captures pre-action UIA state snapshot (foreground window, focus, dialogs, tree signature).
    2. Resolves target via Procedural UI Habit -> Live Windows UIA tree -> Vision fallback.
    3. Executes via native Win32 input primitives (SendInput/SetCursorPos).
    4. Captures post-action snapshot, detects modal blockers, and runs 1 bounded self-heal retry if stalled.
    5. Persists verified UIA selectors into memory_pilot procedural_habits.
    """
    act = (action or "click").strip().lower()
    target_desc = (target or (text if act in ("click_target", "double_click_target") else "")).strip()

    # Fast Path: Self-Healing UIA Hot Cache (~1ms verify, skips full UIA tree walk on hits!)
    fg_hwnd = _get_foreground_hwnd() if not window_title else 0
    cached_hit = None
    if fg_hwnd and target_desc and act in ("click_target", "double_click_target", "type_target", "paste_target"):
        cached_hit = _lookup_uia_hot_cache(fg_hwnd, target_desc)

    if cached_hit is not None:
        pre = {
            "hwnd": fg_hwnd,
            "window_title": cached_hit.get("window_title", ""),
            "process": cached_hit.get("window_title", ""),
            "dialogs": [],
            "elements": [],
        }
        pre_elements = []
        proc_name = pre["process"] or "desktop"
    else:
        pre = get_ui_state_snapshot(window_title=window_title, limit=30)
        pre_elements = pre.get("elements") or []
        proc_name = pre.get("process") or pre.get("window_title") or "desktop"

    resolved_el: Optional[Dict[str, Any]] = None
    resolution_strategy = "direct_coords"
    resolved_x, resolved_y = x, y

    def _resolve_target(exclude_coords: Optional[set] = None, allow_uia: bool = True) -> Tuple[Optional[int], Optional[int], Optional[Dict[str, Any]], str]:
        if not target_desc:
            return None, None, None, "missing_target"
        if allow_uia:
            # Tier 0: Verified UIA Hot Cache hit (~1ms, skips full tree walk)
            if cached_hit and not exclude_coords:
                return int(cached_hit["x"]), int(cached_hit["y"]), cached_hit, "uia_hot_cache"
            # Tier 1: Learned procedural habit selector validated in live UIA bounds
            habit = _recall_ui_habit(proc_name, target_desc)
            if habit and not exclude_coords:
                h_el = _resolve_selector_in_elements(habit, pre_elements)
                if h_el and h_el.get("x") is not None and h_el.get("y") is not None:
                    return int(h_el["x"]), int(h_el["y"]), h_el, "procedural_habit_uia"
            # Tier 2: Live UIA semantic match (lazy snapshot if hot cache missed/staled during retry)
            live_els = pre_elements if pre_elements else (get_ui_state_snapshot(window_title=window_title, limit=30).get("elements") or [])
            m_el, _, m_strat = _match_uia_element_semantic(target_desc, live_els, exclude_coords=exclude_coords)
            if m_el and m_el.get("x") is not None and m_el.get("y") is not None:
                return int(m_el["x"]), int(m_el["y"]), m_el, m_strat
        # Tier 3: Vision fallback (when UIA had no match or stalled UIA click needs visual re-grounding)
        try:
            from backend.core.visual_inspector import locate_ui_target
            v_loc = locate_ui_target(target_desc)
            if isinstance(v_loc, dict) and v_loc.get("status") == "success":
                vx, vy = int(v_loc["x"]), int(v_loc["y"])
                if not exclude_coords or (vx, vy) not in exclude_coords:
                    return vx, vy, None, f"vision_fallback:{v_loc.get('engine', 'vision')}"
        except Exception:
            pass
        return None, None, None, "not_found"

    def _run_primitive(run_act: str, cx: Optional[int], cy: Optional[int]) -> Dict[str, Any]:
        if run_act in ("click_target", "click"):
            return desktop_click(x=cx, y=cy, button="left", clicks=1)
        if run_act in ("double_click_target", "double_click"):
            return desktop_click(x=cx, y=cy, button="left", clicks=2)
        if run_act == "right_click":
            return desktop_click(x=cx, y=cy, button="right", clicks=1)
        if run_act == "move" and cx is not None and cy is not None:
            return desktop_move(cx, cy)
        if run_act in ("type", "type_target"):
            if cx is not None and cy is not None:
                desktop_click(x=cx, y=cy, button="left", clicks=1)
                time.sleep(0.05)
            return desktop_type(str(text or ""), press_enter=press_enter)
        if run_act in ("paste", "paste_target", "paste_code", "replace_code"):
            if cx is not None and cy is not None:
                desktop_click(x=cx, y=cy, button="left", clicks=1)
                time.sleep(0.06)
            should_clear = bool(clear_existing or run_act == "replace_code")
            return desktop_paste(str(text or ""), clear_existing=should_clear, press_enter=press_enter)
        if run_act == "press" and key:
            return desktop_hotkey(str(key))
        if run_act == "scroll":
            raw_amt = int(amount if amount is not None else -3)
            direction = "up" if raw_amt > 0 else "down"
            return desktop_scroll(amount=max(1, min(abs(raw_amt), 10)), direction=direction)
        return {"success": False, "error": f"Unsupported action '{run_act}'"}

    if act in ("click_target", "double_click_target") or (act in ("type_target", "paste_target", "paste_code", "replace_code") and target_desc):
        resolved_x, resolved_y, resolved_el, resolution_strategy = _resolve_target()
        if resolved_x is None or resolved_y is None:
            return {
                "status": "error",
                "action": act,
                "target": target_desc,
                "error": f"Could not locate UI target '{target_desc}' via UIA or Vision.",
                "pre_window": pre.get("window_title"),
            }
    elif act in ("click", "double_click", "right_click", "move") and (resolved_x is None or resolved_y is None):
        return {"status": "error", "action": act, "error": "x and y coordinates are required for coordinate mouse actions."}
    elif act in ("type", "paste", "paste_code", "replace_code") and not text:
        return {"status": "error", "action": act, "error": f"text is required for {act} action."}
    elif act == "press" and not key:
        return {"status": "error", "action": act, "error": "key is required for press action."}

    exec_res = _run_primitive(act, resolved_x, resolved_y)
    if not isinstance(exec_res, dict) or not exec_res.get("success"):
        if cached_hit and fg_hwnd:
            clear_uia_hot_cache(fg_hwnd)
            with _UI_HOT_CACHE_LOCK:
                _UI_HOT_CACHE_STATS["heals"] += 1
        return {
            "status": "error",
            "action": act,
            "target": target_desc or None,
            "strategy": resolution_strategy,
            "error": exec_res.get("error", "Win32 input failed") if isinstance(exec_res, dict) else "Win32 input failed",
        }

    # Populate/refresh hot cache after a fresh verified UIA resolution
    if resolved_el is not None and target_desc and fg_hwnd and resolution_strategy != "uia_hot_cache":
        meta_now = _get_live_window_meta(fg_hwnd)
        if meta_now:
            _store_uia_hot_cache(fg_hwnd, meta_now["title"], target_desc, resolved_el, window_rect=meta_now.get("rect"))

    time.sleep(0.12)
    post = get_ui_state_snapshot(window_title=window_title, limit=30)
    new_dialogs = [d for d in (post.get("dialogs") or []) if d not in set(pre.get("dialogs") or [])]
    state_changed = (
        post.get("ui_signature") != pre.get("ui_signature")
        or post.get("window_title") != pre.get("window_title")
        or post.get("focused") != pre.get("focused")
        or bool(new_dialogs)
    )

    self_heal_attempted = False
    self_heal_recovered = False
    # 1 bounded self-heal retry if a target click had zero observable UI state change and no dialog blocker
    if act in ("click_target", "double_click_target") and not state_changed and not new_dialogs and resolved_x is not None:
        self_heal_attempted = True
        alt_x, alt_y, alt_el, alt_strat = _resolve_target(exclude_coords={(resolved_x, resolved_y)}, allow_uia=False)
        if alt_x is not None and alt_y is not None:
            retry_res = _run_primitive(act, alt_x, alt_y)
            if isinstance(retry_res, dict) and retry_res.get("success"):
                time.sleep(0.12)
                post2 = get_ui_state_snapshot(window_title=window_title, limit=30)
                new_dialogs2 = [d for d in (post2.get("dialogs") or []) if d not in set(pre.get("dialogs") or [])]
                if (
                    post2.get("ui_signature") != pre.get("ui_signature")
                    or post2.get("window_title") != pre.get("window_title")
                    or post2.get("focused") != pre.get("focused")
                    or bool(new_dialogs2)
                ):
                    post = post2
                    new_dialogs = new_dialogs2
                    state_changed = True
                    self_heal_recovered = True
                    resolved_x, resolved_y, resolved_el, resolution_strategy = alt_x, alt_y, alt_el, alt_strat

    # Learn verified UIA selector into memory_pilot procedural habits
    if resolved_el is not None and target_desc and state_changed:
        _save_ui_habit(proc_name, target_desc, resolved_el, resolution_strategy)

    out: Dict[str, Any] = {
        "status": "blocked" if new_dialogs else "success",
        "action": act,
        "target": target_desc or None,
        "x": resolved_x,
        "y": resolved_y,
        "strategy": resolution_strategy,
        "state_changed": state_changed,
        "pre_window": pre.get("window_title"),
        "post_window": post.get("window_title"),
        "post_focused": post.get("focused"),
        "self_heal_attempted": self_heal_attempted,
        "self_heal_recovered": self_heal_recovered,
        "message": exec_res.get("message", f"Executed {act}"),
    }
    if new_dialogs:
        out["blocker_detected"] = True
        out["new_dialogs"] = new_dialogs
        out["recovery_hint"] = f"Unexpected dialog(s) appeared after '{act}': {', '.join(new_dialogs)}. Inspect or dismiss before continuing."
    elif act in ("click_target", "double_click_target") and not state_changed:
        out["warning"] = f"Click at ({resolved_x}, {resolved_y}) via {resolution_strategy} produced no observable UI state change."
    return out

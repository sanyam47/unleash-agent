"""
Python bridge for the compiled native C++ Windows helper (`backend/native/unleash_uia.exe`).
Provides sub-5ms window/control inspection & clicks with clean fail-soft fallback.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_HELPER_PATH = Path(__file__).resolve().parent.parent / "native" / "unleash_uia.exe"


def native_helper_path() -> Path:
    return _HELPER_PATH


def native_helper_available() -> bool:
    return os.name == "nt" and _HELPER_PATH.exists() and _HELPER_PATH.stat().st_size > 1000


def _invoke(args: List[str], timeout_sec: float = 2.0) -> Optional[Any]:
    if not native_helper_available():
        return None
    try:
        r = subprocess.run(
            [str(_HELPER_PATH), *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode != 0 or not (r.stdout or "").strip():
            return None
        return json.loads(r.stdout.strip())
    except Exception:
        return None


def native_ping() -> Dict[str, Any]:
    t0 = time.perf_counter()
    res = _invoke(["ping"])
    if isinstance(res, dict) and res.get("status") == "ok":
        return {**res, "available": True, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    return {"available": False, "status": "unavailable"}


def native_foreground_window() -> Optional[Dict[str, Any]]:
    res = _invoke(["foreground"])
    return res if isinstance(res, dict) else None


def native_list_windows() -> List[Dict[str, Any]]:
    res = _invoke(["windows"])
    return res if isinstance(res, list) else []


def native_list_children(hwnd: int) -> List[Dict[str, Any]]:
    if not hwnd:
        return []
    res = _invoke(["children", str(int(hwnd))])
    return res if isinstance(res, list) else []


def native_fast_click(x: int, y: int) -> Dict[str, Any]:
    t0 = time.perf_counter()
    res = _invoke(["click", str(int(x)), str(int(y))])
    if isinstance(res, dict) and res.get("status") == "success":
        return {**res, "engine": "native_cpp", "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    return {"status": "unavailable", "error": "Native click helper unavailable"}

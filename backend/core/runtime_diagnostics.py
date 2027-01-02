"""
Runtime Diagnostics, Fallback Log & On-Demand System Readiness (Phase 4).

Records real runtime fallbacks, missing dependencies, blocked actions, and
unsupported OS features in a bounded, deduped local JSON ring buffer
(`backend/data/runtime_diagnostics.json`, gitignored).

Zero background polling: `probe_system_readiness()` runs ONLY on demand
(when the user opens the Diagnostics card in Settings or clicks Re-check).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DIAGNOSTICS_FILE = DATA_DIR / "runtime_diagnostics.json"
_MAX_ENTRIES = 200
_LOCK = threading.RLock()

VALID_STATUSES = {"fallback", "missing_dep", "blocked", "unsupported", "error"}
VALID_SEVERITIES = {"info", "warn", "error"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _has_module(dotted_name: str) -> bool:
    """Safely checks whether a module (or dotted submodule) is importable."""
    try:
        return importlib.util.find_spec(dotted_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _clip(value: Any, max_len: int = 280) -> str:
    text = str(value or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _default_severity(status: str) -> str:
    if status in ("error", "blocked"):
        return "error"
    if status in ("fallback", "missing_dep"):
        return "warn"
    return "info"


def _load_entries_unlocked() -> List[Dict[str, Any]]:
    if not DIAGNOSTICS_FILE.exists():
        return []
    try:
        raw = json.loads(DIAGNOSTICS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("events"), list):
            return [e for e in raw["events"] if isinstance(e, dict)]
        if isinstance(raw, list):
            return [e for e in raw if isinstance(e, dict)]
    except Exception:
        pass
    return []


def _save_entries_unlocked(entries: List[Dict[str, Any]]) -> None:
    DIAGNOSTICS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DIAGNOSTICS_FILE.with_suffix(".tmp")
    payload = {"version": 1, "updated_at": _now_iso(), "events": entries[-_MAX_ENTRIES:]}
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DIAGNOSTICS_FILE)


def _entry_id(feature: str, status: str, reason: str) -> str:
    raw = f"{feature.lower()}|{status.lower()}|{reason.lower()[:160]}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def record_diagnostic(
    feature: str,
    status: str,
    reason: str,
    *,
    fallback: str = "",
    fix_hint: str = "",
    severity: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Appends (or increments count of) a runtime fallback / missing-dep event.
    Never raises — safe to call from any hot path or except block.
    """
    try:
        feat = _clip(feature, 80) or "Unknown"
        st = (status or "error").strip().lower()
        if st not in VALID_STATUSES:
            st = "error"
        rsn = _clip(reason, 320) or "Unspecified condition."
        fb = _clip(fallback, 200)
        fx = _clip(fix_hint, 240)
        sev = (severity or _default_severity(st)).strip().lower()
        if sev not in VALID_SEVERITIES:
            sev = _default_severity(st)
        eid = _entry_id(feat, st, rsn)
        now_ts = time.time()
        now_iso = _now_iso()

        with _LOCK:
            entries = _load_entries_unlocked()
            existing: Optional[Dict[str, Any]] = None
            for idx, item in enumerate(entries):
                if item.get("id") == eid:
                    existing = entries.pop(idx)
                    break
            if existing is not None:
                entry = {
                    **existing,
                    "severity": sev,
                    "fallback": fb or existing.get("fallback", ""),
                    "fix_hint": fx or existing.get("fix_hint", ""),
                    "count": int(existing.get("count") or 1) + 1,
                    "last_seen": now_iso,
                    "last_seen_epoch": now_ts,
                }
            else:
                entry = {
                    "id": eid,
                    "feature": feat,
                    "status": st,
                    "severity": sev,
                    "reason": rsn,
                    "fallback": fb,
                    "fix_hint": fx,
                    "count": 1,
                    "first_seen": now_iso,
                    "last_seen": now_iso,
                    "last_seen_epoch": now_ts,
                }
            entries.append(entry)
            if len(entries) > _MAX_ENTRIES:
                entries = entries[-_MAX_ENTRIES:]
            _save_entries_unlocked(entries)
            return dict(entry)
    except Exception:
        return None


def list_diagnostics(limit: int = 100) -> List[Dict[str, Any]]:
    """Returns recorded diagnostic events newest-first."""
    lim = max(1, min(int(limit or 100), _MAX_ENTRIES))
    with _LOCK:
        entries = _load_entries_unlocked()
    entries.sort(key=lambda e: float(e.get("last_seen_epoch") or 0.0), reverse=True)
    return entries[:lim]


def clear_diagnostics() -> int:
    """Clears all recorded diagnostic events and returns how many were removed."""
    with _LOCK:
        entries = _load_entries_unlocked()
        count = len(entries)
        _save_entries_unlocked([])
        return count


def _playwright_chromium_installed(platform_name: str) -> bool:
    env_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    roots: List[Path] = []
    if env_dir and env_dir != "0":
        roots.append(Path(env_dir))
    if platform_name.startswith("win"):
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            roots.append(Path(local_app) / "ms-playwright")
    elif platform_name == "darwin":
        roots.append(Path.home() / "Library" / "Caches" / "ms-playwright")
    else:
        roots.append(Path.home() / ".cache" / "ms-playwright")
    for root in roots:
        try:
            if root.is_dir() and any(p.name.startswith(("chromium-", "chromium_headless_shell-")) for p in root.iterdir()):
                return True
        except Exception:
            continue
    return False


def _docker_present(platform_name: str) -> bool:
    if shutil.which("docker"):
        return True
    if platform_name.startswith("win"):
        candidates = [
            Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"),
            Path(r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe"),
        ]
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Docker" / "Docker Desktop.exe")
        return any(p.exists() for p in candidates)
    if platform_name == "darwin":
        return Path("/Applications/Docker.app").exists()
    return False


def _tailscale_present(platform_name: str) -> bool:
    if shutil.which("tailscale"):
        return True
    if platform_name.startswith("win"):
        return any(
            Path(p).exists()
            for p in (
                r"C:\Program Files\Tailscale\tailscale.exe",
                r"C:\Program Files (x86)\Tailscale\tailscale.exe",
            )
        )
    if platform_name == "darwin":
        return Path("/Applications/Tailscale.app").exists()
    return False


def _probe_ollama(timeout_s: float = 0.8) -> tuple[bool, Optional[str]]:
    try:
        from backend.core.paths import get_ollama_base_url
        base = get_ollama_base_url()
    except Exception:
        base = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    try:
        req = urllib.request.Request(f"{base}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return False, None
        vlm_model: Optional[str] = None
        try:
            from backend.core.visual_inspector import _resolve_vision_model
            vlm_model = _resolve_vision_model(base)
        except Exception:
            vlm_model = None
        return True, vlm_model
    except Exception:
        return False, None


def _docker_fix_hint(platform_name: str) -> str:
    if platform_name.startswith("win"):
        return "winget install Docker.DockerDesktop"
    if platform_name == "darwin":
        return "brew install --cask docker"
    return "Install Docker Engine from docs.docker.com/engine/install/"


def _node_fix_hint(platform_name: str) -> str:
    if platform_name.startswith("win"):
        return "winget install OpenJS.NodeJS.LTS"
    if platform_name == "darwin":
        return "brew install node"
    return "Install Node.js LTS via package manager or nvm"


def _tailscale_fix_hint(platform_name: str) -> str:
    if platform_name.startswith("win"):
        return "winget install Tailscale.Tailscale"
    if platform_name == "darwin":
        return "brew install --cask tailscale"
    return "curl -fsSL https://tailscale.com/install.sh | sh"


def _os_notif_fix_hint(cap: Dict[str, Any]) -> str:
    plat = cap.get("platform", "")
    if cap.get("available"):
        return ""
    if plat == "windows":
        return "pip install winsdk"
    if plat == "linux":
        return "sudo apt install dbus"
    return ""


def probe_system_readiness(platform_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    On-demand readiness probe for optional subsystems.
    Runs ZERO background threads and never installs anything automatically.
    """
    plat = (platform_name or sys.platform).lower()
    items: List[Dict[str, Any]] = []

    # 1. Ollama & Local VLM
    ollama_ok, vlm_model = _probe_ollama()
    items.append({
        "id": "ollama",
        "feature": "Ollama Local LLM",
        "status": "ready" if ollama_ok else "missing_dep",
        "severity": "info" if ollama_ok else "warn",
        "reason": "Reachable on local endpoint." if ollama_ok else "Ollama server not running or unreachable (falls back to MiniLM/cloud if configured).",
        "fix_hint": "" if ollama_ok else "ollama serve",
        "optional": True,
    })
    if ollama_ok:
        vlm_ok = bool(vlm_model)
        items.append({
            "id": "local_vlm",
            "feature": "Local Vision Model (VLM)",
            "status": "ready" if vlm_ok else "missing_dep",
            "severity": "info",
            "reason": f"Using {vlm_model}." if vlm_ok else "No vision model installed in Ollama (uses ambient/text fallback).",
            "fix_hint": "" if vlm_ok else "ollama pull llava",
            "optional": True,
        })

    # 2. Playwright + Chromium
    pw_pkg = _has_module("playwright")
    if not pw_pkg:
        items.append({
            "id": "playwright",
            "feature": "Playwright Browser Engine",
            "status": "missing_dep",
            "severity": "warn",
            "reason": "Not installed (Browser Login window disabled; browser UI audit silently skipped).",
            "fix_hint": "pip install playwright && playwright install chromium",
            "optional": True,
        })
    elif not _playwright_chromium_installed(plat):
        items.append({
            "id": "playwright",
            "feature": "Playwright Browser Engine",
            "status": "missing_dep",
            "severity": "warn",
            "reason": "Python package installed, but Chromium browser binary not found.",
            "fix_hint": "playwright install chromium",
            "optional": True,
        })
    else:
        items.append({
            "id": "playwright",
            "feature": "Playwright Browser Engine",
            "status": "ready",
            "severity": "info",
            "reason": "Playwright and Chromium ready.",
            "fix_hint": "",
            "optional": True,
        })

    # 3. Docker Sandbox
    docker_ok = _docker_present(plat)
    items.append({
        "id": "docker",
        "feature": "Docker Sandbox",
        "status": "ready" if docker_ok else "missing_dep",
        "severity": "info",
        "reason": "Docker binary/app found." if docker_ok else "Not installed (optional isolated container sandbox unavailable).",
        "fix_hint": "" if docker_ok else _docker_fix_hint(plat),
        "optional": True,
    })

    # 4. OpenCV (Webcam)
    cv2_ok = _has_module("cv2")
    items.append({
        "id": "opencv",
        "feature": "OpenCV Webcam Capture",
        "status": "ready" if cv2_ok else "missing_dep",
        "severity": "info",
        "reason": "cv2 available." if cv2_ok else "Not installed (local webcam photo tool blocked).",
        "fix_hint": "" if cv2_ok else "pip install opencv-python",
        "optional": True,
    })

    # 5. Wake Word / speech_recognition
    sr_ok = _has_module("speech_recognition")
    items.append({
        "id": "wake_word",
        "feature": "Wake Word Listener",
        "status": "ready" if sr_ok else "missing_dep",
        "severity": "info",
        "reason": "speech_recognition available." if sr_ok else "Not installed (hands-free wake word listener stays disabled).",
        "fix_hint": "" if sr_ok else "pip install SpeechRecognition",
        "optional": True,
    })

    # 6. Node.js (JS syntax validator)
    node_ok = shutil.which("node") is not None
    items.append({
        "id": "nodejs",
        "feature": "Node.js JS Validator",
        "status": "ready" if node_ok else "missing_dep",
        "severity": "info",
        "reason": "node available on PATH." if node_ok else "Not found (JS validation falls back to regex/AST checks).",
        "fix_hint": "" if node_ok else _node_fix_hint(plat),
        "optional": True,
    })

    # 7. Cross-platform OS Notification Listener
    try:
        from backend.core import os_notification_listener
        cap = os_notification_listener.probe_os_notification_backend(plat)
    except Exception as exc:
        cap = {"supported": False, "available": False, "platform": plat, "reason": str(exc)}
    if not cap.get("supported"):
        os_status = "unsupported"
        os_sev = "info"
    elif cap.get("available"):
        os_status = "ready"
        os_sev = "info"
    else:
        os_status = "missing_dep"
        os_sev = "warn"
    items.append({
        "id": "os_notifications",
        "feature": "OS Notification Listener",
        "status": os_status,
        "severity": os_sev,
        "reason": cap.get("reason", ""),
        "fix_hint": _os_notif_fix_hint(cap),
        "optional": True,
    })

    # 8. Tailscale (optional remote access)
    ts_ok = _tailscale_present(plat)
    items.append({
        "id": "tailscale",
        "feature": "Tailscale Remote Access",
        "status": "ready" if ts_ok else "missing_dep",
        "severity": "info",
        "reason": "Tailscale detected." if ts_ok else "Not installed (Mobile Remote stays on local Wi-Fi only).",
        "fix_hint": "" if ts_ok else _tailscale_fix_hint(plat),
        "optional": True,
    })

    return items


def summarize_diagnostics(readiness: List[Dict[str, Any]], events: List[Dict[str, Any]]) -> Dict[str, int]:
    ready_count = sum(1 for r in readiness if r.get("status") == "ready")
    missing_count = sum(1 for r in readiness if r.get("status") == "missing_dep")
    unsupported_count = sum(1 for r in readiness if r.get("status") == "unsupported")
    fallback_count = sum(1 for e in events if e.get("status") == "fallback")
    blocked_count = sum(1 for e in events if e.get("status") in ("blocked", "error"))
    total_occurrences = sum(int(e.get("count") or 1) for e in events)
    return {
        "ready_count": ready_count,
        "missing_count": missing_count,
        "unsupported_count": unsupported_count,
        "event_count": len(events),
        "fallback_count": fallback_count,
        "blocked_count": blocked_count,
        "total_occurrences": total_occurrences,
    }

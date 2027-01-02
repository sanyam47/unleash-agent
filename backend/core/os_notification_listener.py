"""
Cross-Platform OS Notification Listener Adapter (Phase 3).

Feeds desktop & browser web-app toast notifications straight into the same
zero-hardcoding `event_collector.process_incoming_event()` pipeline:
- Windows (`win32`): Native `UserNotificationListener` via WinRT (`winrt` / `winsdk` if installed).
- Linux (`linux`):   Stdlib `dbus-monitor` listener for `org.freedesktop.Notifications.Notify`.
- macOS (`darwin`):  Graceful unsupported fallback (Apple blocks third-party Notification Center
                     reading without brittle private-DB Full Disk Access hacks; direct IMAP IDLE,
                     REST ETag/304, signed webhooks, and MCP work identically on macOS).

Default is OFF (`enabled=False` -> 0 background threads, 0% CPU/RAM).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core import account_hub, event_collector

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OS_NOTIF_CONFIG_FILE = DATA_DIR / "os_notifications_config.json"

_LOCK = threading.RLock()
_STOP_EVENT = threading.Event()
_THREAD: Optional[threading.Thread] = None
_SEEN_IDS: List[str] = []
_MAX_SEEN = 300


def _load_config_unlocked() -> Dict[str, Any]:
    default: Dict[str, Any] = {"enabled": False, "ignored_apps": [], "poll_interval_sec": 3.0}
    if not OS_NOTIF_CONFIG_FILE.exists():
        return default
    try:
        raw = json.loads(OS_NOTIF_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "enabled": bool(raw.get("enabled", False)),
                "ignored_apps": sorted({str(a).strip().lower() for a in (raw.get("ignored_apps") or []) if str(a).strip()}),
                "poll_interval_sec": max(1.0, float(raw.get("poll_interval_sec") or 3.0)),
            }
    except Exception:
        pass
    return default


def _save_config_unlocked(cfg: Dict[str, Any]) -> None:
    OS_NOTIF_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = OS_NOTIF_CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, OS_NOTIF_CONFIG_FILE)


def _has_module(dotted_name: str) -> bool:
    """Safely checks whether a module (or dotted submodule) is importable."""
    try:
        return importlib.util.find_spec(dotted_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def probe_os_notification_backend(platform_name: Optional[str] = None) -> Dict[str, Any]:
    """Reports honest platform capability without crashing or installing anything."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        has_winrt = (
            _has_module("winrt.windows.ui.notifications.management")
            or _has_module("winsdk.windows.ui.notifications.management")
        )
        if has_winrt:
            return {
                "platform": "windows",
                "supported": True,
                "available": True,
                "backend": "winrt_user_notification_listener",
                "reason": "Native Windows toast listener ready (captures desktop & browser web-app notifications).",
            }
        return {
            "platform": "windows",
            "supported": True,
            "available": False,
            "backend": "winrt_user_notification_listener",
            "reason": "Optional WinRT bindings missing (pip install winsdk or winrt-Windows.UI.Notifications.Management).",
        }
    if plat.startswith("linux"):
        has_dbus = shutil.which("dbus-monitor") is not None
        return {
            "platform": "linux",
            "supported": True,
            "available": has_dbus,
            "backend": "dbus_monitor",
            "reason": (
                "Linux D-Bus notification monitor ready."
                if has_dbus
                else "dbus-monitor command not found on PATH."
            ),
        }
    if plat == "darwin":
        return {
            "platform": "macos",
            "supported": False,
            "available": False,
            "backend": "unsupported_macos_sandbox",
            "reason": (
                "macOS blocks third-party apps from reading Notification Center without private DB hacks. "
                "Use IMAP IDLE, REST ETag/304, signed webhooks, or MCP connectors on macOS."
            ),
        }
    return {
        "platform": plat,
        "supported": False,
        "available": False,
        "backend": "unsupported",
        "reason": f"OS notification listening is not supported on platform '{plat}'.",
    }


def normalize_os_notification(
    app_name: str,
    title: str,
    body: str,
    *,
    notif_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Normalizes any OS toast notification into a standard `UniversalEvent`."""
    clean_app = account_hub._sanitize_untrusted_text(app_name or "OS Notification", max_len=80)
    clean_title = account_hub._sanitize_untrusted_text(title or body[:80] or clean_app, max_len=180)
    clean_body = account_hub._sanitize_untrusted_text(body or title or "", max_len=400)
    raw_id = notif_id or f"{clean_app}|{clean_title}|{clean_body[:120]}"
    event_id = "os-" + hashlib.sha256(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:18]
    return {
        "event_id": event_id,
        "account_id": "os_notifications",
        "source": f"OS: {clean_app}",
        "sender": clean_app,
        "title": clean_title,
        "snippet": clean_body,
        "user_participated": False,
        "received_at": time.time(),
    }


def ingest_os_notification(
    app_name: str,
    title: str,
    body: str,
    *,
    notif_id: Optional[str] = None,
    ignored_apps: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Checks `ignored_apps` and hands normalized OS toast to `event_collector.process_incoming_event`."""
    with _LOCK:
        cfg = _load_config_unlocked()
    muted = {str(a).strip().lower() for a in (ignored_apps if ignored_apps is not None else cfg["ignored_apps"]) if str(a).strip()}
    if (app_name or "").strip().lower() in muted:
        return None
    ev = normalize_os_notification(app_name, title, body, notif_id=notif_id)
    return event_collector.process_incoming_event(ev, triage_cfg={"muted_senders": list(muted)})


def parse_dbus_notify_block(block: str) -> Optional[Tuple[str, str, str]]:
    """
    Parses a single `dbus-monitor` `interface=org.freedesktop.Notifications; member=Notify` block.
    Returns `(app_name, summary, body)` or `None`.
    """
    if "member=Notify" not in block:
        return None
    strings = re.findall(r'^\s*string\s+"((?:\\.|[^"\\])*)"', block, flags=re.MULTILINE)
    if len(strings) < 3:
        return None
    # D-Bus Notify signature: (app_name, replaces_id, app_icon, summary, body, ...)
    app_name = strings[0].replace('\\"', '"')
    # When app_icon is captured as strings[1], summary=strings[2], body=strings[3]
    if len(strings) >= 4:
        summary = strings[2].replace('\\"', '"')
        body = strings[3].replace('\\"', '"')
    else:
        summary = strings[1].replace('\\"', '"')
        body = strings[2].replace('\\"', '"')
    return app_name, summary, body


def _linux_dbus_worker() -> None:
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            ["dbus-monitor", "interface='org.freedesktop.Notifications',member='Notify'"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=cflags,
        )
        buf: List[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            if _STOP_EVENT.is_set():
                break
            if line.startswith("method call ") and buf:
                parsed = parse_dbus_notify_block("".join(buf))
                if parsed:
                    ingest_os_notification(*parsed)
                buf = [line]
            else:
                buf.append(line)
        if buf and not _STOP_EVENT.is_set():
            parsed = parse_dbus_notify_block("".join(buf))
            if parsed:
                ingest_os_notification(*parsed)
    except Exception:
        pass
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _windows_winrt_worker() -> None:
    """Polls native Windows `UserNotificationListener` gently when WinRT bindings are installed."""
    import asyncio

    try:
        from winsdk.windows.ui.notifications.management import (  # type: ignore
            UserNotificationListener,
            UserNotificationListenerAccessStatus,
        )
        from winsdk.windows.ui.notifications import NotificationKinds  # type: ignore
    except Exception:
        try:
            from winrt.windows.ui.notifications.management import (  # type: ignore
                UserNotificationListener,
                UserNotificationListenerAccessStatus,
            )
            from winrt.windows.ui.notifications import NotificationKinds  # type: ignore
        except Exception:
            return

    async def _run() -> None:
        listener = UserNotificationListener.current
        access = await listener.request_access_async()
        if access != UserNotificationListenerAccessStatus.ALLOWED:
            from backend.core.runtime_diagnostics import record_diagnostic
            record_diagnostic(
                "OS Notification Listener",
                "blocked",
                "Windows denied UserNotificationListener permission.",
                fallback="OS toast listener stopped until permission is enabled.",
                fix_hint="Windows Settings > Privacy & security > Notifications",
            )
            return
        seen_local = set(_SEEN_IDS)
        while not _STOP_EVENT.is_set():
            with _LOCK:
                interval = _load_config_unlocked()["poll_interval_sec"]
            try:
                items = await listener.get_notifications_async(NotificationKinds.TOAST)
                for n in items:
                    nid = f"win-{n.id}"
                    if nid in seen_local:
                        continue
                    seen_local.add(nid)
                    _SEEN_IDS.append(nid)
                    if len(_SEEN_IDS) > _MAX_SEEN:
                        _SEEN_IDS.pop(0)
                    app_name = ""
                    try:
                        app_name = str(n.app_info.display_info.display_name or "")
                    except Exception:
                        app_name = "Windows App"
                    texts: List[str] = []
                    try:
                        bindings = n.notification.visual.bindings
                        for b in bindings:
                            for el in b.get_text_elements():
                                if el.text:
                                    texts.append(str(el.text))
                    except Exception:
                        pass
                    title = texts[0] if texts else app_name
                    body = " — ".join(texts[1:]) if len(texts) > 1 else ""
                    ingest_os_notification(app_name, title, body, notif_id=nid)
            except Exception:
                pass
            await asyncio.sleep(interval)

    try:
        asyncio.run(_run())
    except Exception:
        pass


def get_os_notification_status() -> Dict[str, Any]:
    with _LOCK:
        cfg = _load_config_unlocked()
    cap = probe_os_notification_backend()
    return {
        **cap,
        "enabled": cfg["enabled"],
        "ignored_apps": cfg["ignored_apps"],
        "running": bool(_THREAD is not None and _THREAD.is_alive()),
    }


def configure_os_notifications(payload: Dict[str, Any]) -> Dict[str, Any]:
    with _LOCK:
        cfg = _load_config_unlocked()
        if "enabled" in payload:
            cfg["enabled"] = bool(payload["enabled"])
        if "ignored_apps" in payload and isinstance(payload["ignored_apps"], list):
            cfg["ignored_apps"] = sorted({str(a).strip().lower() for a in payload["ignored_apps"] if str(a).strip()})
        if "poll_interval_sec" in payload and payload["poll_interval_sec"] is not None:
            cfg["poll_interval_sec"] = max(1.0, float(payload["poll_interval_sec"]))
        _save_config_unlocked(cfg)
    sync_os_notification_listener()
    return get_os_notification_status()


def sync_os_notification_listener() -> Dict[str, Any]:
    global _THREAD
    with _LOCK:
        cfg = _load_config_unlocked()
    cap = probe_os_notification_backend()

    if not cfg["enabled"] or not cap["available"]:
        if cfg["enabled"] and not cap["available"]:
            from backend.core.runtime_diagnostics import record_diagnostic
            fix_cmd = "pip install winsdk" if cap.get("platform") == "windows" else ("sudo apt install dbus" if cap.get("platform") == "linux" else "")
            record_diagnostic(
                "OS Notification Listener",
                "unsupported" if not cap.get("supported") else "missing_dep",
                cap.get("reason", "OS notification backend unavailable."),
                fallback="OS toast listener stayed stopped.",
                fix_hint=fix_cmd,
            )
        _STOP_EVENT.set()
        return get_os_notification_status()

    if _THREAD is None or not _THREAD.is_alive():
        _STOP_EVENT.clear()
        target = _windows_winrt_worker if cap["platform"] == "windows" else _linux_dbus_worker
        _THREAD = threading.Thread(target=target, name="UnleashOsNotifListener", daemon=True)
        _THREAD.start()
    return get_os_notification_status()

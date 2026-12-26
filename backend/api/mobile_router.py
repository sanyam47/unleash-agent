"""
Unleash Mobile Backend Router (Milestone B + Security Lock + QR Pairing + Proactive Calls/Messages).

Provides locked-down, private remote control of your full Unleash-Agent desktop:
  1. Network Layer:
       - Designed for Tailscale (100.64.0.0/10 encrypted WireGuard mesh, zero port forwarding).
       - Source IP allowlist blocks public internet IPs on /api/mobile/*.
       - Optional `tailscale_only` mode blocks even home Wi-Fi LAN devices (Tailscale + localhost only).
  2. Auth Layer (Fails Closed):
       - Every /api/mobile/* call requires valid `X-Unleash-Token` / `Authorization: Bearer` / `?token=`.
       - Brute-force rate limiting locks out an IP (HTTP 429) after repeated failed auth attempts.
  3. Strict 1-Device Lock:
       - First paired phone binds its `X-Unleash-Device-Id` (+ name) in `mobile_auth.json`.
       - Any other device is rejected (HTTP 403), even if it possesses the valid token.
       - `/api/mobile/pair-info`, `/pair-qr`, `/pair-rotate`, `/pair-unbind`, `/security-policy`,
         and `/notify` are strictly localhost-only (`127.0.0.1` / `::1`).
  4. Proactive Messages & Incoming Call Ringing:
       - Persistent local event queue (`mobile_events.json`) polled over Tailscale.
       - Optional Expo Push forwarding when the Android app registers a push token.
"""

from __future__ import annotations

import hmac
import io
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/mobile", tags=["Unleash Mobile"])

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MOBILE_AUTH_PATH = _DATA_DIR / "mobile_auth.json"
MOBILE_EVENTS_PATH = _DATA_DIR / "mobile_events.json"
MOBILE_CHAT_HISTORY_PATH = _DATA_DIR / "mobile_chat_history.json"
MOBILE_CALL_LOGS_PATH = _DATA_DIR / "mobile_call_logs.json"
FIREBASE_SA_PATH = _DATA_DIR / "firebase_service_account.json"
CALL_METRICS_PATH = _DATA_DIR / "call_metrics.jsonl"
SECURITY_AUDIT_PATH = _DATA_DIR / "security_audit.jsonl"
CRASH_REPORTS_PATH = _DATA_DIR / "mobile_crash_reports.jsonl"

_LOG_LOCK = threading.RLock()
_CALL_LOGS_LOCK = threading.RLock()

_FCM_LOCK = threading.RLock()
_FCM_CRED_CACHE: Dict[str, Any] = {"creds": None, "project_id": None, "mtime": 0.0}

_AUTH_LOCK = threading.RLock()
_EVENTS_LOCK = threading.RLock()
_CHAT_LOCK = threading.RLock()
_TTS_LOCK = threading.RLock()
_TTS_CACHE: Dict[str, bytes] = {}
_TTS_ORDER: List[str] = []
_RATE_LOCK = threading.RLock()
_NET_CACHE_LOCK = threading.RLock()
_MOBILE_CALL_LOCK = threading.RLock()
_MOBILE_CALL_ACTIVE_UNTIL = 0.0


def mark_mobile_call_active(active: bool = True, lease_sec: float = 15.0) -> None:
    """Silences the laptop wake-word speaker while the user is talking on the phone app."""
    global _MOBILE_CALL_ACTIVE_UNTIL
    with _MOBILE_CALL_LOCK:
        _MOBILE_CALL_ACTIVE_UNTIL = (time.monotonic() + float(lease_sec)) if active else 0.0


def is_mobile_call_active() -> bool:
    with _MOBILE_CALL_LOCK:
        return time.monotonic() < _MOBILE_CALL_ACTIVE_UNTIL

# Brute-force rate limit state (per client IP)
_RATE_WINDOW_SEC = 60.0
_RATE_MAX_FAILS = 5
_RATE_LOCKOUT_SEC = 300.0
_AUTH_FAILS: Dict[str, List[float]] = {}
_AUTH_LOCKOUTS: Dict[str, float] = {}

# Tailscale / LAN discovery cache
_NET_CACHE: Dict[str, Any] = {"ts": 0.0, "info": None}

# Tailscale IPv4 CGNAT (RFC 6598) & IPv6 ULA ranges
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _default_auth_data() -> Dict[str, Any]:
    return {
        "token": secrets.token_urlsafe(24),
        "created_at": _utc_iso(),
        "bound_device_id": None,
        "bound_device_name": None,
        "bound_at": None,
        "tailscale_only": False,
        "expo_push_token": None,
        "fcm_token": None,
        "calls_enabled": True,
        "call_cooldown_sec": 1800,
        "quiet_hours_enabled": False,
        "quiet_start_hour": 23,
        "quiet_end_hour": 7,
        "last_call_ts": 0.0,
    }


def _save_auth_data(data: Dict[str, Any]) -> None:
    MOBILE_AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    MOBILE_AUTH_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _load_or_create_token(rotate: bool = False) -> Dict[str, Any]:
    with _AUTH_LOCK:
        MOBILE_AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        if not rotate and MOBILE_AUTH_PATH.exists():
            try:
                raw = json.loads(MOBILE_AUTH_PATH.read_text(encoding="utf-8"))
                tok = str(raw.get("token") or "").strip()
                if len(tok) >= 16:
                    merged = _default_auth_data()
                    merged.update(raw)
                    return merged
            except Exception:
                pass
        data = _default_auth_data()
        _save_auth_data(data)
        return data


def get_mobile_token() -> str:
    return str(_load_or_create_token(rotate=False)["token"])


def reset_rate_limits() -> None:
    """Clears in-memory auth failure tracking (used by tests & localhost revoke)."""
    with _RATE_LOCK:
        _AUTH_FAILS.clear()
        _AUTH_LOCKOUTS.clear()


def _client_ip_str(request: Request) -> str:
    return (request.client.host if request.client else "").strip().lower()


def _is_tailscale_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        return (addr in _TAILSCALE_V4) if addr.version == 4 else (addr in _TAILSCALE_V6)
    except ValueError:
        return False


def _is_private_lan_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
        return addr.is_private and not addr.is_loopback and not addr.is_link_local
    except ValueError:
        return False


def _enforce_network_policy(request: Request, auth_data: Dict[str, Any]) -> None:
    """Enforces localhost + Tailscale (and optionally private LAN) source IP allowlist."""
    host = _client_ip_str(request)
    if host in _LOCAL_HOSTS:
        return
    if _is_tailscale_ip(host):
        return
    if bool(auth_data.get("tailscale_only", False)):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Tailscale-only mode is active. Connect via your private Tailscale network.",
        )
    if _is_private_lan_ip(host):
        return
    raise HTTPException(
        status_code=403,
        detail="Forbidden: Public or untrusted network address rejected.",
    )


def _check_rate_limit(ip_str: str) -> None:
    now = time.monotonic()
    with _RATE_LOCK:
        until = _AUTH_LOCKOUTS.get(ip_str, 0.0)
        if until > now:
            wait = max(1, int(until - now))
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed pairing attempts. Locked out for {wait}s.",
            )
        if until:
            _AUTH_LOCKOUTS.pop(ip_str, None)


def _record_auth_failure(ip_str: str) -> None:
    now = time.monotonic()
    with _RATE_LOCK:
        hist = [t for t in _AUTH_FAILS.get(ip_str, []) if now - t <= _RATE_WINDOW_SEC]
        hist.append(now)
        _AUTH_FAILS[ip_str] = hist
        if len(hist) >= _RATE_MAX_FAILS:
            _AUTH_LOCKOUTS[ip_str] = now + _RATE_LOCKOUT_SEC
            _AUTH_FAILS.pop(ip_str, None)


def _append_bounded_jsonl(path: Path, entry: Dict[str, Any], max_lines: int = 500) -> None:
    """Thread-safe local JSONL append with automatic tail-trimming (zero third-party telemetry)."""
    try:
        line = json.dumps(entry, separators=(",", ":"))
        with _LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if path.stat().st_size > max_lines * 1024:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-max_lines:]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def _read_recent_jsonl(path: Path, limit: int = 50) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-max(1, min(limit, 500)):]
        out: List[Dict[str, Any]] = []
        for ln in lines:
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                continue
        return out
    except Exception:
        return []


def _log_security_event(event_type: str, ip_str: str = "", detail: str = "") -> None:
    """Logs auth/pairing/revoke events locally (NEVER stores secret tokens)."""
    _append_bounded_jsonl(
        SECURITY_AUDIT_PATH,
        {
            "ts": _utc_iso(),
            "event": str(event_type)[:40],
            "ip": str(ip_str or "")[:64],
            "detail": str(detail or "")[:160],
        },
        max_lines=500,
    )


def _log_call_metric(
    transport: str,
    model: str,
    stt_ms: float,
    llm_ms: float,
    tts_ms: float,
    ttfa_ms: float,
    total_ms: float,
    chunks: int = 1,
    status: str = "success",
) -> None:
    _append_bounded_jsonl(
        CALL_METRICS_PATH,
        {
            "ts": _utc_iso(),
            "transport": transport,
            "model": str(model or "")[:80],
            "stt_ms": round(float(stt_ms), 1),
            "llm_ms": round(float(llm_ms), 1),
            "tts_ms": round(float(tts_ms), 1),
            "ttfa_ms": round(float(ttfa_ms), 1),
            "total_ms": round(float(total_ms), 1),
            "chunks": int(chunks),
            "status": str(status or "success")[:32],
        },
        max_lines=500,
    )


def _clear_auth_failures(ip_str: str) -> None:
    with _RATE_LOCK:
        _AUTH_FAILS.pop(ip_str, None)
        _AUTH_LOCKOUTS.pop(ip_str, None)


def _extract_request_token(request: Request, token_q: Optional[str]) -> str:
    hdr = (request.headers.get("X-Unleash-Token") or "").strip()
    if hdr:
        return hdr
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (token_q or "").strip()


def _extract_device_id(request: Request, device_id_q: Optional[str]) -> str:
    hdr = (request.headers.get("X-Unleash-Device-Id") or "").strip()
    if hdr:
        return hdr[:128]
    return (device_id_q or "").strip()[:128]


def _extract_device_name(request: Request) -> str:
    return (request.headers.get("X-Unleash-Device-Name") or "").strip()[:80] or "Paired Phone"


def require_mobile_auth(
    request: Request,
    token: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
) -> str:
    ip_str = _client_ip_str(request)
    auth_data = _load_or_create_token(rotate=False)

    # 1. Network layer allowlist (blocks public IPs; enforces Tailscale-only when enabled)
    _enforce_network_policy(request, auth_data)

    # 2. Brute-force lockout check
    _check_rate_limit(ip_str)

    # 3. Token verification (constant-time)
    expected = str(auth_data.get("token") or "")
    provided = _extract_request_token(request, token)
    if not provided or not hmac.compare_digest(provided, expected):
        _record_auth_failure(ip_str)
        _log_security_event("auth_failed", ip_str, "invalid_or_missing_token")
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing pairing token.")

    # 4. Strict 1-device lock
    req_dev_id = _extract_device_id(request, device_id)
    with _AUTH_LOCK:
        # Re-read under lock so concurrent first-pair requests cannot race
        current = _load_or_create_token(rotate=False)
        bound_id = (current.get("bound_device_id") or "").strip() or None
        if bound_id:
            if not req_dev_id or not hmac.compare_digest(req_dev_id, bound_id):
                _record_auth_failure(ip_str)
                _log_security_event("device_locked_reject", ip_str, "mismatched_device_id")
                raise HTTPException(
                    status_code=403,
                    detail="Device locked: another phone is already paired to this laptop.",
                )
        elif req_dev_id and len(req_dev_id) >= 8:
            current["bound_device_id"] = req_dev_id
            current["bound_device_name"] = _extract_device_name(request)
            current["bound_at"] = _utc_iso()
            _save_auth_data(current)
            _log_security_event("pair_success", ip_str, current["bound_device_name"])

    _clear_auth_failures(ip_str)
    return provided


def _require_localhost(request: Request) -> None:
    host = _client_ip_str(request)
    if host not in _LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail="This endpoint is strictly localhost-only.")
    # Block reverse-proxied requests (e.g., Tailscale Serve forwarding to 127.0.0.1)
    if (
        request.headers.get("X-Forwarded-For")
        or request.headers.get("Tailscale-User-Login")
        or request.headers.get("Tailscale-Headers-Info")
    ):
        raise HTTPException(status_code=403, detail="This endpoint is strictly localhost-only.")


def _get_lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        finally:
            sock.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if _is_private_lan_ip(ip) and not _is_tailscale_ip(ip):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


def _find_tailscale_bin() -> Optional[str]:
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def _detect_network_info(force: bool = False) -> Dict[str, Any]:
    now = time.monotonic()
    with _NET_CACHE_LOCK:
        if not force and _NET_CACHE["info"] and (now - float(_NET_CACHE["ts"])) < 15.0:
            return dict(_NET_CACHE["info"])

    lan_ip = _get_lan_ip()
    tailscale_installed = False
    tailscale_active = False
    tailscale_ip: Optional[str] = None
    tailscale_dns: Optional[str] = None

    import os as _os
    _no_win = subprocess.CREATE_NO_WINDOW if _os.name == "nt" else 0
    ts_bin = _find_tailscale_bin()
    if ts_bin:
        tailscale_installed = True
        try:
            r = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, timeout=3, creationflags=_no_win)
            if r.returncode == 0:
                first_ip = (r.stdout or "").strip().splitlines()[0].strip() if (r.stdout or "").strip() else ""
                if first_ip and _is_tailscale_ip(first_ip):
                    tailscale_ip = first_ip
                    tailscale_active = True
        except Exception:
            pass
        if tailscale_active:
            try:
                rs = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=3, creationflags=_no_win)
                if rs.returncode == 0 and rs.stdout:
                    st = json.loads(rs.stdout)
                    dns_name = str(((st.get("Self") or {}).get("DNSName")) or "").strip().rstrip(".")
                    if dns_name:
                        tailscale_dns = dns_name
            except Exception:
                pass

    lan_url = f"http://{lan_ip}:8001"
    tailscale_url = f"http://{tailscale_ip}:8001" if tailscale_ip else None
    tailscale_dns_url = f"https://{tailscale_dns}" if tailscale_dns else None
    tailscale_serve_active = False
    if ts_bin and tailscale_active:
        try:
            rsv = subprocess.run([ts_bin, "serve", "status"], capture_output=True, text=True, timeout=3, creationflags=_no_win)
            if rsv.returncode == 0 and "8001" in (rsv.stdout or ""):
                tailscale_serve_active = True
        except Exception:
            pass
    recommended_url = (
        tailscale_dns_url if (tailscale_serve_active and tailscale_dns_url) else (tailscale_url or lan_url)
    )

    info = {
        "lan_ip": lan_ip,
        "lan_url": lan_url,
        "tailscale_installed": tailscale_installed,
        "tailscale_active": tailscale_active,
        "tailscale_ip": tailscale_ip,
        "tailscale_url": tailscale_url,
        "tailscale_dns_url": tailscale_dns_url,
        "tailscale_serve_active": tailscale_serve_active,
        "recommended_url": recommended_url,
    }
    with _NET_CACHE_LOCK:
        _NET_CACHE["ts"] = now
        _NET_CACHE["info"] = info
    return dict(info)


# ---------------------------------------------------------------------------
# Proactive Messages & Incoming Call Ringing Event Queue
# ---------------------------------------------------------------------------

def _load_events_unlocked() -> List[Dict[str, Any]]:
    if not MOBILE_EVENTS_PATH.exists():
        return []
    try:
        data = json.loads(MOBILE_EVENTS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_events_unlocked(events: List[Dict[str, Any]]) -> None:
    MOBILE_EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    MOBILE_EVENTS_PATH.write_text(json.dumps(events[-100:], indent=2), encoding="utf-8")


def _get_fcm_auth_and_project() -> tuple:
    """Loads & caches a Firebase service account credential for FCM HTTP v1."""
    if not FIREBASE_SA_PATH.exists():
        return None, None
    try:
        mtime = FIREBASE_SA_PATH.stat().st_mtime
        with _FCM_LOCK:
            creds = _FCM_CRED_CACHE.get("creds")
            project_id = _FCM_CRED_CACHE.get("project_id")
            if creds is None or _FCM_CRED_CACHE.get("mtime") != mtime:
                from google.oauth2 import service_account

                raw = json.loads(FIREBASE_SA_PATH.read_text(encoding="utf-8"))
                project_id = str(raw.get("project_id") or "").strip()
                if not project_id:
                    return None, None
                creds = service_account.Credentials.from_service_account_info(
                    raw,
                    scopes=["https://www.googleapis.com/auth/firebase.messaging"],
                )
                _FCM_CRED_CACHE["creds"] = creds
                _FCM_CRED_CACHE["project_id"] = project_id
                _FCM_CRED_CACHE["mtime"] = mtime
            if not creds.valid or not creds.token:
                from google.auth.transport.requests import Request as GoogleAuthRequest

                creds.refresh(GoogleAuthRequest())
            return creds.token, project_id
    except Exception:
        return None, None


def _send_fcm_push_async(fcm_token: str, event: Dict[str, Any]) -> None:
    """
    Sends a high-priority data-only FCM HTTP v1 push so Android wakes
    UnleashMessagingService -> UnleashCallService even when the app is killed.
    """
    tok = str(fcm_token or "").strip()
    if not tok or not FIREBASE_SA_PATH.exists():
        return

    def _worker() -> None:
        try:
            import urllib.request

            access_token, project_id = _get_fcm_auth_and_project()
            if not access_token or not project_id:
                return
            is_call = event.get("kind") == "call"
            title = str(event.get("title") or ("Unleash Call" if is_call else "Unleash"))[:120]
            body = str(event.get("body") or "")[:500]
            payload = {
                "message": {
                    "token": tok,
                    "data": {
                        "kind": "call" if is_call else "message",
                        "event_id": str(event.get("id") or ""),
                        "title": title,
                        "body": body,
                    },
                    "android": {
                        "priority": "HIGH",
                        "ttl": "60s" if is_call else "3600s",
                    },
                }
            }
            url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=UTF-8",
                    "Authorization": f"Bearer {access_token}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8):
                pass
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _send_expo_push_async(expo_push_token: str, event: Dict[str, Any]) -> None:
    """Best-effort Expo Push dispatch so locked/backgrounded Android phones wake up."""
    if not expo_push_token or not expo_push_token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
        return

    def _worker() -> None:
        try:
            import urllib.request
            is_call = event.get("kind") == "call"
            payload = {
                "to": expo_push_token,
                "title": event.get("title") or ("Incoming Unleash Call" if is_call else "Unleash"),
                "body": event.get("body") or "",
                "sound": "default",
                "priority": "high",
                "channelId": "calls" if is_call else "messages",
                "data": {"event_id": event.get("id"), "kind": event.get("kind")},
            }
            req = urllib.request.Request(
                "https://exp.host/--/api/v2/push/send",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _is_in_quiet_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    s = int(start_hour) % 24
    e = int(end_hour) % 24
    h = int(hour) % 24
    if s == e:
        return False
    if s < e:
        return s <= h < e
    # Overnight window (e.g. 23 -> 7)
    return h >= s or h < e


def _get_pc_idle_seconds() -> Optional[float]:
    """Returns seconds since last mouse/keyboard input on Windows (None if unavailable)."""
    import os
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (int(tick) - int(lii.dwTime)) & 0xFFFFFFFF
        return max(0.0, elapsed_ms / 1000.0)
    except Exception:
        return None


def _normalize_alert_key(alert_key: Optional[str]) -> str:
    raw = str(alert_key or "").strip().lower()
    if not raw:
        return ""
    cleaned = "".join(ch if (ch.isalnum() or ch in ("_", "-", ":")) else "_" for ch in raw)
    return cleaned.strip("_")[:64]


def should_escalate_to_call(
    urgency: str = "normal",
    force: bool = False,
    now_hour: Optional[int] = None,
    now_ts: Optional[float] = None,
    pc_idle_sec: Optional[float] = None,
    alert_key: Optional[str] = None,
) -> tuple:
    """
    Decides whether a proactive alert should ring the user's phone as a Call
    versus arriving as a quiet message. Enforces:
      - calls_enabled toggle
      - already-in-call guard (never rings you while you're already talking on a call!)
      - active-at-PC guard (doesn't ring your phone while you're using your laptop!)
      - quiet hours (supports overnight ranges like 23 -> 7; bypassed by 'critical')
      - per-key anti-spam cooldown (different warnings call immediately; same warning waits 30m / 5m for critical)
    """
    if force:
        return True, "forced"
    norm_u = str(urgency or "normal").strip().lower()
    if norm_u not in ("high", "critical"):
        return False, "low_urgency"
    auth = _load_or_create_token(rotate=False)
    if not bool(auth.get("calls_enabled", True)):
        return False, "calls_disabled"

    # Never ring the phone again while you're already live on a call with Unleash
    if is_mobile_call_active():
        return False, "already_in_call"

    # If user is actively working on the PC (<120s idle), keep it on the laptop HUD instead of ringing phone
    idle = _get_pc_idle_seconds() if pc_idle_sec is None else float(pc_idle_sec)
    if idle is not None and idle < 120.0:
        return False, "user_active_on_pc"

    cur_hour = time.localtime().tm_hour if now_hour is None else int(now_hour)
    if bool(auth.get("quiet_hours_enabled", False)) and norm_u != "critical":
        if _is_in_quiet_hours(cur_hour, int(auth.get("quiet_start_hour", 23)), int(auth.get("quiet_end_hour", 7))):
            return False, "quiet_hours"

    base_cooldown = max(0, int(auth.get("call_cooldown_sec", 1800)))
    effective_cooldown = min(base_cooldown, 300) if norm_u == "critical" else base_cooldown
    cur_ts = time.time() if now_ts is None else float(now_ts)
    norm_key = _normalize_alert_key(alert_key)
    if norm_key:
        by_key = auth.get("last_call_ts_by_key")
        last_ts = float((by_key or {}).get(norm_key) or 0.0) if isinstance(by_key, dict) else 0.0
    else:
        last_ts = float(auth.get("last_call_ts") or 0.0)
    if effective_cooldown > 0 and last_ts > 0.0 and (cur_ts - last_ts) < effective_cooldown:
        return False, "cooldown"
    return True, "urgent_allowed"


def enqueue_mobile_event(
    kind: str,
    title: str,
    body: str,
    priority: str = "normal",
    send_push: bool = True,
    alert_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Queues a proactive message or incoming call event for the paired Android phone."""
    norm_kind = "call" if str(kind).strip().lower() == "call" else "message"
    norm_prio = str(priority or "normal").strip().lower()
    if norm_prio not in ("low", "normal", "high"):
        norm_prio = "normal"

    now_ts = time.time()
    norm_key = _normalize_alert_key(alert_key or title)
    event = {
        "id": f"evt_{int(now_ts * 1000)}_{secrets.token_hex(3)}",
        "kind": norm_kind,
        "title": str(title or ("Unleash Call" if norm_kind == "call" else "Unleash"))[:120],
        "body": str(body or "")[:1000],
        "priority": "high" if norm_kind == "call" else norm_prio,
        "alert_key": norm_key or None,
        "created_at": _utc_iso(),
        "ts": now_ts,
        "acked": False,
        "acked_at": None,
        "ack_action": None,
    }
    if norm_kind == "call":
        clip_id, _ = _synthesize_tts_clip_and_b64(event["body"])
        if clip_id:
            event["tts_clip_id"] = clip_id
    with _EVENTS_LOCK:
        events = _load_events_unlocked()
        events.append(event)
        _save_events_unlocked(events)

    if norm_kind == "call":
        with _AUTH_LOCK:
            auth = _load_or_create_token(rotate=False)
            auth["last_call_ts"] = now_ts
            if norm_key:
                by_key = auth.get("last_call_ts_by_key")
                if not isinstance(by_key, dict):
                    by_key = {}
                by_key[norm_key] = now_ts
                # Keep bounded (last 50 distinct alert keys)
                if len(by_key) > 50:
                    oldest_k = min(by_key, key=lambda k: float(by_key.get(k) or 0.0))
                    by_key.pop(oldest_k, None)
                auth["last_call_ts_by_key"] = by_key
            _save_auth_data(auth)

    if send_push:
        auth = _load_or_create_token(rotate=False)
        fcm_tok = str(auth.get("fcm_token") or "").strip()
        if fcm_tok and FIREBASE_SA_PATH.exists():
            _send_fcm_push_async(fcm_tok, event)
        push_tok = str(auth.get("expo_push_token") or "").strip()
        if push_tok:
            _send_expo_push_async(push_tok, event)
    return event


def _get_pending_events_summary() -> Dict[str, Any]:
    with _EVENTS_LOCK:
        events = _load_events_unlocked()
    pending = [e for e in events if not e.get("acked")]
    pending_call = next((e for e in reversed(pending) if e.get("kind") == "call"), None)
    return {"pending_count": len(pending), "pending_call": pending_call}


# ---------------------------------------------------------------------------
# Localhost-Only Pairing, QR Code, Security Policy & Notify Endpoints
# ---------------------------------------------------------------------------

def _build_pair_payload(auth: Dict[str, Any], net: Dict[str, Any], url_mode: str = "auto") -> Dict[str, str]:
    if url_mode == "lan":
        target_url = net["lan_url"]
    elif url_mode == "tailscale" and net.get("tailscale_url"):
        target_url = str(net["tailscale_url"])
    else:
        target_url = str(net["recommended_url"])
    return {
        "type": "unleash-pair",
        "v": "2",
        "url": target_url,
        "token": str(auth["token"]),
    }


@router.get("/pair-info")
def get_pair_info_endpoint(request: Request) -> Dict[str, Any]:
    """Localhost-only endpoint returning pairing token, URLs, device lock status, & Tailscale info."""
    _require_localhost(request)
    info = _load_or_create_token(rotate=False)
    net = _detect_network_info(force=True)
    qr_payload = _build_pair_payload(info, net, url_mode="auto")
    return {
        "status": "success",
        "token": info["token"],
        "created_at": info.get("created_at"),
        "bound_device_id": info.get("bound_device_id"),
        "bound_device_name": info.get("bound_device_name"),
        "bound_at": info.get("bound_at"),
        "tailscale_only": bool(info.get("tailscale_only", False)),
        "expo_push_registered": bool(info.get("expo_push_token")),
        "fcm_configured": FIREBASE_SA_PATH.exists(),
        "fcm_push_registered": bool(info.get("fcm_token")),
        "calls_enabled": bool(info.get("calls_enabled", True)),
        "call_cooldown_sec": int(info.get("call_cooldown_sec", 1800)),
        "quiet_hours_enabled": bool(info.get("quiet_hours_enabled", False)),
        "quiet_start_hour": int(info.get("quiet_start_hour", 23)),
        "quiet_end_hour": int(info.get("quiet_end_hour", 7)),
        "mobile_path": "/mobile",
        "qr_payload": qr_payload,
        **net,
        "note": f"Connect anywhere via Tailscale: {net['tailscale_url'] or 'http://<tailscale-ip>:8001'}",
    }


@router.get("/pair-qr")
def get_pair_qr_svg_endpoint(
    request: Request,
    url_mode: str = Query(default="auto", description="auto|tailscale|lan"),
) -> Response:
    """Localhost-only SVG QR code encoding URL + pairing token for zero-typing phone setup."""
    _require_localhost(request)
    info = _load_or_create_token(rotate=False)
    net = _detect_network_info(force=False)
    payload_str = json.dumps(_build_pair_payload(info, net, url_mode=url_mode), separators=(",", ":"))
    try:
        import segno
        qr = segno.make(payload_str, error="l")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=6, border=4, dark="#000000", light="#ffffff")
        return Response(
            content=buf.getvalue(),
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"QR generator unavailable: {exc}")


@router.post("/pair-rotate")
def rotate_pair_token_endpoint(request: Request) -> Dict[str, Any]:
    """Localhost-only endpoint rotating the token & unbinding any paired device (full revoke)."""
    _require_localhost(request)
    info = _load_or_create_token(rotate=True)
    reset_rate_limits()
    _log_security_event("token_rotated", _client_ip_str(request), "full_revoke")
    return {
        "status": "success",
        "token": info["token"],
        "created_at": info.get("created_at"),
        "bound_device_id": None,
        "revoked": True,
    }


@router.post("/pair-unbind")
def unbind_pair_device_endpoint(request: Request) -> Dict[str, Any]:
    """Localhost-only endpoint freeing the 1-device lock without changing the token."""
    _require_localhost(request)
    with _AUTH_LOCK:
        info = _load_or_create_token(rotate=False)
        info["bound_device_id"] = None
        info["bound_device_name"] = None
        info["bound_at"] = None
        _save_auth_data(info)
    reset_rate_limits()
    _log_security_event("device_unpaired", _client_ip_str(request), "unbind_device")
    return {"status": "success", "bound_device_id": None}


class SecurityPolicyRequest(BaseModel):
    tailscale_only: bool


@router.post("/security-policy")
def update_security_policy_endpoint(request: Request, req: SecurityPolicyRequest) -> Dict[str, Any]:
    """Localhost-only toggle enforcing Tailscale-only mode (blocks home Wi-Fi LAN devices)."""
    _require_localhost(request)
    with _AUTH_LOCK:
        info = _load_or_create_token(rotate=False)
        info["tailscale_only"] = bool(req.tailscale_only)
        _save_auth_data(info)
    return {"status": "success", "tailscale_only": bool(info["tailscale_only"])}


class MobileNotifyRequest(BaseModel):
    kind: str = Field(default="message", description="'message' or 'call'")
    title: str = Field(default="Unleash", max_length=120)
    body: str = Field(..., min_length=1, max_length=1000)
    priority: str = Field(default="normal")


@router.post("/notify")
def mobile_notify_endpoint(request: Request, req: MobileNotifyRequest) -> Dict[str, Any]:
    """Localhost-only endpoint allowing desktop UI / agents to message or call the paired phone."""
    _require_localhost(request)
    ev = enqueue_mobile_event(kind=req.kind, title=req.title, body=req.body, priority=req.priority)
    return {"status": "success", "event": ev}


# ---------------------------------------------------------------------------
# Authenticated Phone Endpoints
# ---------------------------------------------------------------------------

class PushTokenRequest(BaseModel):
    expo_push_token: Optional[str] = Field(default=None, min_length=8, max_length=256)
    fcm_token: Optional[str] = Field(default=None, min_length=16, max_length=512)


@router.post("/push-token", dependencies=[Depends(require_mobile_auth)])
def register_push_token_endpoint(req: PushTokenRequest) -> Dict[str, Any]:
    if not req.expo_push_token and not req.fcm_token:
        raise HTTPException(status_code=400, detail="Provide fcm_token or expo_push_token.")
    with _AUTH_LOCK:
        info = _load_or_create_token(rotate=False)
        if req.expo_push_token:
            info["expo_push_token"] = req.expo_push_token.strip()
        if req.fcm_token:
            info["fcm_token"] = req.fcm_token.strip()
        _save_auth_data(info)
    return {
        "status": "success",
        "registered": True,
        "fcm_registered": bool(req.fcm_token or info.get("fcm_token")),
    }


@router.get("/events", dependencies=[Depends(require_mobile_auth)])
def get_mobile_events_endpoint(
    since_id: Optional[str] = Query(default=None),
    pending_only: bool = Query(default=False),
    limit: int = Query(default=30, ge=1, le=100),
) -> Dict[str, Any]:
    with _EVENTS_LOCK:
        events = _load_events_unlocked()
    if since_id:
        idx = next((i for i, e in enumerate(events) if e.get("id") == since_id), -1)
        if idx >= 0:
            events = events[idx + 1 :]
    if pending_only:
        events = [e for e in events if not e.get("acked")]
    sliced = events[-limit:]
    pending_call = next((e for e in reversed(sliced) if e.get("kind") == "call" and not e.get("acked")), None)
    return {
        "status": "success",
        "events": sliced,
        "pending_count": sum(1 for e in sliced if not e.get("acked")),
        "pending_call": pending_call,
    }


class EventAckRequest(BaseModel):
    action: str = Field(default="read", description="read|answer|decline|dismiss")


@router.post("/events/{event_id}/ack", dependencies=[Depends(require_mobile_auth)])
def ack_mobile_event_endpoint(event_id: str, req: EventAckRequest) -> Dict[str, Any]:
    with _EVENTS_LOCK:
        events = _load_events_unlocked()
        target = next((e for e in events if e.get("id") == event_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Event not found.")
        target["acked"] = True
        target["acked_at"] = _utc_iso()
        target["ack_action"] = str(req.action or "read")[:32]
        _save_events_unlocked(events)
    return {"status": "success", "event": target}


@router.get("/overview", dependencies=[Depends(require_mobile_auth)])
def mobile_overview_endpoint() -> Dict[str, Any]:
    """Compact live status snapshot for the mobile home & Laptop tabs."""
    telemetry: Dict[str, Any] = {}
    try:
        from backend.core.workstation_sensors import get_full_workstation_telemetry
        telemetry = get_full_workstation_telemetry(skip_idle_gpu_poll=True) or {}
    except Exception:
        pass

    active_model = ""
    try:
        from backend.core.wake_word_listener import _get_active_voice_model
        active_model = _get_active_voice_model()
    except Exception:
        pass

    pending_count = 0
    try:
        from backend.core.cognitive_loop import list_proposals
        pending_count = len(list_proposals(status="pending", limit=20))
    except Exception:
        pass

    active_tasks_count = 0
    try:
        from backend.core.task_daemon import list_active_tasks
        active_tasks_count = len(list_active_tasks())
    except Exception:
        pass

    auth = _load_or_create_token(rotate=False)
    ev_summary = _get_pending_events_summary()

    return {
        "status": "success",
        "active_model": active_model,
        "pending_suggestions": pending_count,
        "active_tasks_count": active_tasks_count,
        "device_locked": bool(auth.get("bound_device_id")),
        "bound_device_name": auth.get("bound_device_name"),
        "tailscale_only": bool(auth.get("tailscale_only", False)),
        "pending_events_count": ev_summary["pending_count"],
        "pending_call": ev_summary["pending_call"],
        "ram": telemetry.get("ram") or {},
        "battery": telemetry.get("battery") or {},
        "gpu": telemetry.get("gpu") or {},
        "active_window": telemetry.get("active_window") or {},
    }


class MobileChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    speak: bool = Field(default=False)


# ---------------------------------------------------------------------------
# Persistent Mobile Chat History & Local Piper TTS Clip Cache
# ---------------------------------------------------------------------------

def _load_chat_history_unlocked() -> List[Dict[str, Any]]:
    if not MOBILE_CHAT_HISTORY_PATH.exists():
        return []
    try:
        data = json.loads(MOBILE_CHAT_HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _load_call_logs_unlocked() -> List[Dict[str, Any]]:
    if not MOBILE_CALL_LOGS_PATH.exists():
        return []
    try:
        raw = json.loads(MOBILE_CALL_LOGS_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def _save_call_logs_unlocked(logs: List[Dict[str, Any]]) -> None:
    MOBILE_CALL_LOGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    MOBILE_CALL_LOGS_PATH.write_text(json.dumps(logs[-100:], indent=2), encoding="utf-8")


def _record_call_log_turn(call_id: str, model: str, user_text: str, bot_text: str, started_ts: float) -> None:
    """Creates or appends a spoken turn into a grouped call log session."""
    if not call_id or (not user_text and not bot_text):
        return
    now_iso = _utc_iso()
    now_ts = time.time()
    with _CALL_LOGS_LOCK:
        logs = _load_call_logs_unlocked()
        entry = next((x for x in logs if x.get("id") == call_id), None)
        if entry is None:
            entry = {
                "id": call_id,
                "started_at": now_iso,
                "started_ts": started_ts,
                "ended_at": now_iso,
                "duration_sec": max(1, int(now_ts - started_ts)),
                "model": str(model or ""),
                "messages": [],
            }
            logs.append(entry)
        else:
            entry["ended_at"] = now_iso
            entry["duration_sec"] = max(1, int(now_ts - float(entry.get("started_ts") or started_ts)))
            if model:
                entry["model"] = str(model)
        msgs = entry.setdefault("messages", [])
        if user_text:
            msgs.append({"role": "user", "text": user_text[:2000], "created_at": now_iso})
        if bot_text:
            msgs.append({"role": "bot", "text": bot_text[:2000], "created_at": now_iso})
        _save_call_logs_unlocked(logs)


def _finalize_call_log(call_id: str, started_ts: float) -> None:
    if not call_id:
        return
    now_iso = _utc_iso()
    now_ts = time.time()
    with _CALL_LOGS_LOCK:
        logs = _load_call_logs_unlocked()
        entry = next((x for x in logs if x.get("id") == call_id), None)
        if entry is not None:
            entry["ended_at"] = now_iso
            entry["duration_sec"] = max(1, int(now_ts - float(entry.get("started_ts") or started_ts)))
            _save_call_logs_unlocked(logs)


def _append_chat_messages(entries: List[Dict[str, Any]]) -> None:
    if not entries:
        return
    with _CHAT_LOCK:
        hist = _load_chat_history_unlocked()
        hist.extend(entries)
        hist = hist[-200:]
        MOBILE_CHAT_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        MOBILE_CHAT_HISTORY_PATH.write_text(json.dumps(hist, indent=2), encoding="utf-8")


def _synthesize_tts_clip(text: str) -> Optional[str]:
    clip_id, _ = _synthesize_tts_clip_and_b64(text)
    return clip_id


def _synthesize_tts_clip_and_b64(text: str) -> tuple:
    """
    Synthesizes reply text using:
      1. Custom uploaded Piper .onnx voice (when phone toggle `mobile_use_custom_voice` is ON), OR
      2. The laptop's selected voice from `voice_config.json` (Edge-TTS or local Piper .onnx),
         falling back cleanly to offline Piper if online TTS is unavailable.
    Returns (clip_id, base64_audio).
    """
    import base64
    import tempfile
    clean = str(text or "").strip()
    if not clean:
        return None, None
    try:
        from backend.core.voice_pilot import (
            VOICES_DIR,
            load_voice_config,
            synthesize_piper_wav_bytes,
            _synthesize_edge_tts_sync,
        )
        cfg = load_voice_config() or {}
        audio_bytes = b""

        use_custom = bool(cfg.get("mobile_use_custom_voice", False))
        custom_id = str(cfg.get("mobile_custom_voice_id") or "").strip()
        if use_custom and custom_id:
            cand = VOICES_DIR / f"{custom_id}.onnx"
            if cand.exists():
                audio_bytes = synthesize_piper_wav_bytes(clean[:600], model_filename=cand.name)

        if not audio_bytes:
            mode = str(cfg.get("mode") or "work").lower()
            if mode == "cinema":
                laptop_voice = str(cfg.get("cinema_voice") or cfg.get("default_internet_voice") or "").strip()
                pitch = str(cfg.get("cinema_pitch") or "+0Hz")
                rate = str(cfg.get("cinema_rate") or "+0%")
            else:
                laptop_voice = str(cfg.get("work_voice") or cfg.get("default_internet_voice") or "").strip()
                pitch = str(cfg.get("work_pitch") or "+0Hz")
                rate = str(cfg.get("work_rate") or "+0%")

            if laptop_voice.lower().endswith(".onnx"):
                audio_bytes = synthesize_piper_wav_bytes(clean[:600], model_filename=laptop_voice)
            elif laptop_voice and "Neural" in laptop_voice:
                tmp_path = None
                try:
                    fd, tmp_path = tempfile.mkstemp(suffix=".mp3", prefix="unleash_mtts_")
                    os.close(fd)
                    ok = _synthesize_edge_tts_sync(clean[:600], laptop_voice, pitch=pitch, rate=rate, output_file=tmp_path)
                    if ok and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 128:
                        with open(tmp_path, "rb") as f:
                            audio_bytes = f.read()
                except Exception:
                    audio_bytes = b""
                finally:
                    if tmp_path:
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass

        # Reliable offline fallback: local Piper ONNX in RAM
        if not audio_bytes:
            audio_bytes = synthesize_piper_wav_bytes(clean[:600])

        if not audio_bytes or len(audio_bytes) < 128:
            return None, None
        clip_id = f"tts_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        with _TTS_LOCK:
            _TTS_CACHE[clip_id] = audio_bytes
            _TTS_ORDER.append(clip_id)
            while len(_TTS_ORDER) > 20:
                old = _TTS_ORDER.pop(0)
                _TTS_CACHE.pop(old, None)
        # Inline base64 for short/normal voice clips (< 1.5 MB) to skip an extra Tailscale HTTPS GET
        b64 = base64.b64encode(audio_bytes).decode("ascii") if len(audio_bytes) <= 1_500_000 else None
        return clip_id, b64
    except Exception:
        return None, None


def _prewarm_model_async(new_model: str, old_model: str = "") -> None:
    """Unloads old model (freeing 6 GB VRAM) and pre-warms new model in background."""
    def _worker() -> None:
        import urllib.request
        if old_model and old_model != new_model:
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:11434/api/chat",
                    data=json.dumps({"model": old_model, "messages": [], "keep_alive": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
            except Exception:
                pass
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=json.dumps({
                    "model": new_model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False,
                    "think": False,
                    "keep_alive": "10m",
                    "options": {"num_predict": 1},
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30):
                pass
        except Exception:
            pass
    threading.Thread(target=_worker, daemon=True).start()


@router.get("/chat/history", dependencies=[Depends(require_mobile_auth)])
def mobile_chat_history_endpoint(limit: int = Query(default=100, ge=1, le=200)) -> Dict[str, Any]:
    with _CHAT_LOCK:
        hist = _load_chat_history_unlocked()
    return {"status": "success", "messages": hist[-limit:]}


@router.delete("/chat/history", dependencies=[Depends(require_mobile_auth)])
def mobile_clear_chat_history_endpoint() -> Dict[str, Any]:
    with _CHAT_LOCK:
        MOBILE_CHAT_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        MOBILE_CHAT_HISTORY_PATH.write_text("[]", encoding="utf-8")
    return {"status": "success", "cleared": True}


@router.get("/tts/{clip_id}", dependencies=[Depends(require_mobile_auth)])
def mobile_tts_clip_endpoint(clip_id: str) -> Response:
    with _TTS_LOCK:
        data = _TTS_CACHE.get(clip_id)
    if not data:
        raise HTTPException(status_code=404, detail="TTS clip not found or expired.")
    return Response(content=data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.post("/chat", dependencies=[Depends(require_mobile_auth)])
def mobile_chat_endpoint(req: MobileChatRequest) -> Dict[str, Any]:
    """Routes a mobile text message through your active Chat Arena model & executive pilot."""
    from backend.core.unleash_executive import dispatch_unleash_executive_action
    from backend.core.wake_word_listener import _get_active_voice_model

    model = _get_active_voice_model()
    user_msg = req.message.strip()
    now_iso = _utc_iso()
    res = dispatch_unleash_executive_action(user_msg, model=model)
    if isinstance(res, dict):
        reply_txt = str(res.get("reply") or "")
        _append_chat_messages([
            {"id": f"m_{int(time.time()*1000)}_u", "role": "user", "text": user_msg, "model": model, "created_at": now_iso},
            {"id": f"m_{int(time.time()*1000)}_b", "role": "bot", "text": reply_txt or "Done.", "model": model, "created_at": _utc_iso()},
        ])
        return {
            "status": res.get("status", "success"),
            "action": res.get("action", "conversational"),
            "reply": reply_txt,
            "model": model,
            "url": res.get("url"),
        }
    return {
        "status": "error",
        "action": "none",
        "reply": "Could not reach your local model. Make sure Ollama is running on your PC.",
        "model": model,
    }


class CallPolicyRequest(BaseModel):
    calls_enabled: Optional[bool] = None
    call_cooldown_sec: Optional[int] = Field(default=None, ge=0, le=86400)
    quiet_hours_enabled: Optional[bool] = None
    quiet_start_hour: Optional[int] = Field(default=None, ge=0, le=23)
    quiet_end_hour: Optional[int] = Field(default=None, ge=0, le=23)


@router.post("/call-policy")
def update_call_policy_endpoint(request: Request, req: CallPolicyRequest) -> Dict[str, Any]:
    """Localhost-only configuration for autonomous urgent call escalation & quiet hours."""
    _require_localhost(request)
    with _AUTH_LOCK:
        info = _load_or_create_token(rotate=False)
        if req.calls_enabled is not None:
            info["calls_enabled"] = bool(req.calls_enabled)
        if req.call_cooldown_sec is not None:
            info["call_cooldown_sec"] = int(req.call_cooldown_sec)
        if req.quiet_hours_enabled is not None:
            info["quiet_hours_enabled"] = bool(req.quiet_hours_enabled)
        if req.quiet_start_hour is not None:
            info["quiet_start_hour"] = int(req.quiet_start_hour)
        if req.quiet_end_hour is not None:
            info["quiet_end_hour"] = int(req.quiet_end_hour)
        _save_auth_data(info)
    return {
        "status": "success",
        "calls_enabled": bool(info.get("calls_enabled", True)),
        "call_cooldown_sec": int(info.get("call_cooldown_sec", 1800)),
        "quiet_hours_enabled": bool(info.get("quiet_hours_enabled", False)),
        "quiet_start_hour": int(info.get("quiet_start_hour", 23)),
        "quiet_end_hour": int(info.get("quiet_end_hour", 7)),
    }


class MobileCallStateRequest(BaseModel):
    active: bool
    lease_sec: float = Field(default=180.0, ge=5.0, le=3600.0)


@router.post("/call-state", dependencies=[Depends(require_mobile_auth)])
def mobile_call_state_endpoint(req: MobileCallStateRequest) -> Dict[str, Any]:
    """Explicitly mutes/unmutes laptop wake-word listener when a phone call starts/ends."""
    mark_mobile_call_active(active=req.active, lease_sec=req.lease_sec)
    return {"status": "success", "mobile_call_active": is_mobile_call_active()}


@router.post("/voice-turn", dependencies=[Depends(require_mobile_auth)])
def mobile_voice_turn_endpoint(req: MobileChatRequest) -> Dict[str, Any]:
    """Live Call Mode turn handler (attaches inline Piper TTS WAV when speak=True)."""
    mark_mobile_call_active(active=True, lease_sec=15.0)
    out = mobile_chat_endpoint(req)
    out["call_mode"] = True
    if req.speak and out.get("reply"):
        clip_id, b64 = _synthesize_tts_clip_and_b64(out["reply"])
        out["tts_clip_id"] = clip_id
        out["tts_audio_b64"] = b64
    return out


def _transcribe_audio_file_local(file_path: str) -> str:
    """Transcribes an uploaded phone audio clip via the warm local faster-whisper model."""
    from backend.core.wake_word_listener import _get_local_whisper_model, is_whisper_hallucination
    model = _get_local_whisper_model()
    if model is None:
        raise RuntimeError("Local Whisper STT model is not loaded on laptop.")
    segments, _ = model.transcribe(
        file_path,
        language="en",
        beam_size=1,
        best_of=1,
        temperature=0.0,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    text = " ".join(
        seg.text.strip()
        for seg in segments
        if seg.text and getattr(seg, "no_speech_prob", 0.0) < 0.6
    ).strip()
    if text and is_whisper_hallucination(text):
        return ""
    return text


@router.post("/voice-audio", dependencies=[Depends(require_mobile_auth)])
async def mobile_voice_audio_endpoint(audio: UploadFile = File(...)) -> Dict[str, Any]:
    """
    Hands-free 1-on-1 Call Mode audio endpoint:
    Receives recorded audio from the phone mic, transcribes on the laptop GPU with
    faster-whisper, sends to the active selected Ollama model, and returns the reply.
    """
    import os
    import tempfile

    # Silence laptop wake-word listener briefly during this active phone voice turn (15s lease)
    mark_mobile_call_active(active=True, lease_sec=15.0)

    raw = await audio.read()
    if not raw:
        return {"status": "empty", "transcript": "", "reply": "", "call_mode": True}
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio clip too large (max 15 MB).")

    suffix = Path(audio.filename or "turn.m4a").suffix.lower() or ".m4a"
    if suffix not in (".m4a", ".wav", ".mp3", ".ogg", ".webm", ".3gp", ".aac", ".caf"):
        suffix = ".m4a"

    tmp_path = ""
    t_total = time.perf_counter()
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tf:
            tf.write(raw)
            tmp_path = tf.name
        t_stt = time.perf_counter()
        transcript = _transcribe_audio_file_local(tmp_path)
        stt_ms = round((time.perf_counter() - t_stt) * 1000.0, 1)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Speech transcription failed: {exc}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass

    if not transcript:
        return {"status": "empty", "transcript": "", "reply": "", "call_mode": True}

    t_llm = time.perf_counter()
    out = mobile_chat_endpoint(MobileChatRequest(message=transcript, speak=True))
    llm_ms = round((time.perf_counter() - t_llm) * 1000.0, 1)
    out["transcript"] = transcript
    out["call_mode"] = True
    tts_ms = 0.0
    if out.get("reply"):
        t_tts = time.perf_counter()
        clip_id, b64 = _synthesize_tts_clip_and_b64(out["reply"])
        out["tts_clip_id"] = clip_id
        out["tts_audio_b64"] = b64
        tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
    total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
    out["timings"] = {"stt_ms": stt_ms, "llm_ms": llm_ms, "tts_ms": tts_ms, "total_ms": total_ms}
    _log_call_metric("http", str(out.get("model") or ""), stt_ms, llm_ms, tts_ms, total_ms, total_ms, chunks=1, status=str(out.get("status") or "success"))
    print(f"[MobileCall] stt={stt_ms}ms llm={llm_ms}ms tts={tts_ms}ms total={total_ms}ms | '{transcript[:60]}'")
    return out


@router.post("/voice-audio-stream", dependencies=[Depends(require_mobile_auth)])
async def mobile_voice_audio_stream_endpoint(audio: UploadFile = File(...)):
    """
    Streaming NDJSON 1-on-1 Call Mode endpoint:
    Emits `transcript` immediately after Whisper STT, then streams each sentence's
    in-RAM Piper WAV chunk (`type: "chunk"`) as soon as Ollama finishes that sentence
    so the phone starts speaking sentence 1 while sentence 2 is still generating.
    Works dynamically for whichever model the user selected.
    """
    import os
    import queue
    import tempfile
    from fastapi.responses import StreamingResponse

    mark_mobile_call_active(active=True, lease_sec=20.0)
    raw = await audio.read()
    if not raw:
        async def _empty_gen():
            yield json.dumps({"type": "done", "status": "empty", "transcript": "", "reply": ""}) + "\n"
        return StreamingResponse(_empty_gen(), media_type="application/x-ndjson")
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio clip too large (max 15 MB).")

    suffix = Path(audio.filename or "turn.m4a").suffix.lower() or ".m4a"
    if suffix not in (".m4a", ".wav", ".mp3", ".ogg", ".webm", ".3gp", ".aac", ".caf"):
        suffix = ".m4a"

    def _event_stream():
        tmp_path = ""
        t_total = time.perf_counter()
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tf:
                tf.write(raw)
                tmp_path = tf.name
            t_stt = time.perf_counter()
            transcript = _transcribe_audio_file_local(tmp_path)
            stt_ms = round((time.perf_counter() - t_stt) * 1000.0, 1)
        except Exception as exc:
            yield json.dumps({"type": "error", "detail": f"Speech transcription failed: {exc}"}) + "\n"
            return
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

        if not transcript:
            yield json.dumps({"type": "done", "status": "empty", "transcript": "", "reply": ""}) + "\n"
            return

        yield json.dumps({"type": "transcript", "transcript": transcript, "stt_ms": stt_ms}) + "\n"

        # Tier-0 instant fast path (clock / date / sleep / live project) without touching Ollama
        try:
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            fast_res = try_fast_path_os_dispatch(transcript)
        except Exception:
            fast_res = None

        from backend.core.wake_word_listener import _get_active_voice_model
        model = _get_active_voice_model()
        now_iso = _utc_iso()

        if isinstance(fast_res, dict) and fast_res.get("reply"):
            reply_txt = str(fast_res.get("reply") or "").strip()
            t_tts = time.perf_counter()
            clip_id, b64 = _synthesize_tts_clip_and_b64(reply_txt)
            tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
            ttfa_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
            yield json.dumps({
                "type": "chunk",
                "index": 0,
                "text": reply_txt,
                "tts_clip_id": clip_id,
                "tts_audio_b64": b64,
                "tts_ms": tts_ms,
                "ttfa_ms": ttfa_ms,
            }) + "\n"
            _append_chat_messages([
                {"id": f"m_{int(time.time()*1000)}_u", "role": "user", "text": transcript, "model": model, "created_at": now_iso},
                {"id": f"m_{int(time.time()*1000)}_b", "role": "bot", "text": reply_txt, "model": model, "created_at": _utc_iso()},
            ])
            _record_call_log_turn(ws_call_id, model, transcript, reply_txt, ws_started_ts)
            total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
            print(f"[MobileCallStream] FAST stt={stt_ms}ms tts={tts_ms}ms ttfa={ttfa_ms}ms total={total_ms}ms | '{transcript[:60]}'")
            yield json.dumps({
                "type": "done",
                "status": fast_res.get("status", "success"),
                "action": fast_res.get("action", "fast_path"),
                "transcript": transcript,
                "reply": reply_txt,
                "model": model,
                "timings": {"stt_ms": stt_ms, "tts_ms": tts_ms, "ttfa_ms": ttfa_ms, "total_ms": total_ms},
            }) + "\n"
            return

        # Dynamic streaming executive dispatch using the user's EXACT selected model
        chunk_q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        holder: Dict[str, Any] = {"res": None, "err": None, "emitted_count": 0, "ttfa_ms": None, "tts_total_ms": 0.0}

        def _on_sentence(sent: str) -> None:
            clean_s = str(sent or "").strip()
            if not clean_s:
                return
            t_tts = time.perf_counter()
            clip_id, b64 = _synthesize_tts_clip_and_b64(clean_s)
            dt_tts = round((time.perf_counter() - t_tts) * 1000.0, 1)
            holder["tts_total_ms"] += dt_tts
            idx = holder["emitted_count"]
            holder["emitted_count"] = idx + 1
            ttfa = round((time.perf_counter() - t_total) * 1000.0, 1)
            if holder["ttfa_ms"] is None:
                holder["ttfa_ms"] = ttfa
            chunk_q.put({
                "type": "chunk",
                "index": idx,
                "text": clean_s,
                "tts_clip_id": clip_id,
                "tts_audio_b64": b64,
                "tts_ms": dt_tts,
                "ttfa_ms": ttfa,
            })

        def _runner() -> None:
            try:
                from backend.core.unleash_executive import dispatch_unleash_executive_action
                t_llm = time.perf_counter()
                res = dispatch_unleash_executive_action(
                    transcript,
                    model=model,
                    on_reply_sentence=_on_sentence,
                )
                holder["llm_ms"] = round((time.perf_counter() - t_llm) * 1000.0, 1)
                holder["res"] = res
            except Exception as exc:
                holder["err"] = str(exc)
            finally:
                chunk_q.put(None)

        threading.Thread(target=_runner, daemon=True, name="MobileVoiceStreamLLM").start()

        while True:
            item = chunk_q.get()
            if item is None:
                break
            yield json.dumps(item) + "\n"

        res = holder.get("res")
        reply_txt = str(res.get("reply") or "").strip() if isinstance(res, dict) else ""
        if holder.get("emitted_count", 0) == 0 and reply_txt:
            _on_sentence(reply_txt)
            try:
                final_chunk = chunk_q.get_nowait()
                if final_chunk is not None:
                    yield json.dumps(final_chunk) + "\n"
            except queue.Empty:
                pass

        if reply_txt:
            _append_chat_messages([
                {"id": f"m_{int(time.time()*1000)}_u", "role": "user", "text": transcript, "model": model, "created_at": now_iso},
                {"id": f"m_{int(time.time()*1000)}_b", "role": "bot", "text": reply_txt, "model": model, "created_at": _utc_iso()},
            ])

        total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
        ttfa_ms = holder.get("ttfa_ms") or total_ms
        llm_ms = float(holder.get("llm_ms") or 0.0)
        tts_ms = round(float(holder.get("tts_total_ms") or 0.0), 1)
        _log_call_metric("stream", model, stt_ms, llm_ms, tts_ms, ttfa_ms, total_ms, chunks=int(holder["emitted_count"]), status=str(res.get("status", "success") if isinstance(res, dict) else "error"))
        print(f"[MobileCallStream] stt={stt_ms}ms llm={llm_ms}ms tts={tts_ms}ms ttfa={ttfa_ms}ms total={total_ms}ms chunks={holder['emitted_count']} | '{transcript[:60]}'")
        yield json.dumps({
            "type": "done",
            "status": (res.get("status", "success") if isinstance(res, dict) else "error"),
            "action": (res.get("action", "conversational") if isinstance(res, dict) else "none"),
            "transcript": transcript,
            "reply": reply_txt,
            "model": model,
            "chunks": holder["emitted_count"],
            "timings": {"stt_ms": stt_ms, "llm_ms": llm_ms, "tts_ms": tts_ms, "ttfa_ms": ttfa_ms, "total_ms": total_ms},
        }) + "\n"

    return StreamingResponse(
        _event_stream(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _transcribe_pcm16_local(pcm_bytes: bytes) -> str:
    """
    Transcribes raw 16 kHz, 16-bit mono signed PCM bytes directly in RAM via
    faster-whisper (zero temp disk file, zero ffmpeg .m4a decode).
    """
    import numpy as np
    from backend.core.wake_word_listener import _get_local_whisper_model, is_whisper_hallucination

    if not pcm_bytes or len(pcm_bytes) < 3200:
        return ""
    model = _get_local_whisper_model()
    if model is None:
        raise RuntimeError("Local Whisper STT model is not loaded on laptop.")
    # Ensure even byte count for int16 view
    usable = pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)]
    audio_f32 = np.frombuffer(usable, dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(
        audio_f32,
        language="en",
        beam_size=1,
        best_of=1,
        temperature=0.0,
        vad_filter=False,
        condition_on_previous_text=False,
    )
    text = " ".join(
        seg.text.strip()
        for seg in segments
        if seg.text and getattr(seg, "no_speech_prob", 0.0) < 0.6
    ).strip()
    if text and is_whisper_hallucination(text):
        return ""
    return text


def _authenticate_websocket(websocket: WebSocket) -> bool:
    """Enforces the exact same 4-layer security checks on WebSocket call connections."""
    try:
        ip_str = _client_ip_str(websocket)  # type: ignore[arg-type]
        auth_data = _load_or_create_token(rotate=False)
        _enforce_network_policy(websocket, auth_data)  # type: ignore[arg-type]
        _check_rate_limit(ip_str)
        expected = str(auth_data.get("token") or "")
        provided = (
            websocket.headers.get("X-Unleash-Token")
            or websocket.query_params.get("token")
            or ""
        ).strip()
        if not provided or not hmac.compare_digest(provided, expected):
            _record_auth_failure(ip_str)
            _log_security_event("ws_auth_failed", ip_str, "invalid_token")
            return False
        req_dev_id = (
            websocket.headers.get("X-Unleash-Device-Id")
            or websocket.query_params.get("device_id")
            or ""
        ).strip()[:128]
        with _AUTH_LOCK:
            current = _load_or_create_token(rotate=False)
            bound_id = (current.get("bound_device_id") or "").strip() or None
            if bound_id:
                if not req_dev_id or not hmac.compare_digest(req_dev_id, bound_id):
                    _record_auth_failure(ip_str)
                    _log_security_event("ws_auth_failed", ip_str, "mismatched_device_id")
                    return False
            elif req_dev_id and len(req_dev_id) >= 8:
                dev_name = (
                    websocket.headers.get("X-Unleash-Device-Name")
                    or websocket.query_params.get("device_name")
                    or "Paired Phone"
                ).strip()[:80]
                current["bound_device_id"] = req_dev_id
                current["bound_device_name"] = dev_name
                current["bound_at"] = _utc_iso()
                _save_auth_data(current)
                _log_security_event("pair_success", ip_str, dev_name)
        _clear_auth_failures(ip_str)
        _log_security_event("ws_auth_ok", ip_str, "header_auth" if websocket.headers.get("X-Unleash-Token") else "query_auth")
        return True
    except Exception:
        return False


@router.websocket("/ws/call")
async def mobile_ws_call_endpoint(websocket: WebSocket) -> None:
    """
    Full-duplex raw-PCM WebSocket call endpoint with instant barge-in support.
    Phone streams 16 kHz mono int16 PCM binary frames live while speaking;
    laptop runs Whisper directly from RAM (no .m4a decode / no disk I/O),
    streams sentence-level in-RAM Piper WAV chunks, and aborts immediately
    when the phone sends {"type": "interrupt"}.
    """
    import asyncio

    if not _authenticate_websocket(websocket):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    pcm_buf = bytearray()
    turn_counter = 0
    ws_call_id = f"call_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
    ws_started_ts = time.time()
    active_cancel: Optional[threading.Event] = None
    max_pcm_bytes = 16000 * 2 * 25  # 25 seconds max per turn (~800 KB)

    async def _send_json_safe(payload: Dict[str, Any]) -> None:
        try:
            await websocket.send_text(json.dumps(payload))
        except Exception:
            pass

    def _run_turn_thread(audio_bytes: bytes, turn_id: int, cancel_ev: threading.Event) -> None:
        t_total = time.perf_counter()
        mark_mobile_call_active(active=True, lease_sec=20.0)
        try:
            t_stt = time.perf_counter()
            transcript = _transcribe_pcm16_local(audio_bytes)
            stt_ms = round((time.perf_counter() - t_stt) * 1000.0, 1)
        except Exception as exc:
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({"type": "error", "turn_id": turn_id, "detail": f"STT failed: {exc}"}),
                loop,
            )
            return

        if cancel_ev.is_set():
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({"type": "interrupted", "turn_id": turn_id}),
                loop,
            )
            return

        if not transcript:
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({"type": "done", "status": "empty", "turn_id": turn_id, "transcript": "", "reply": ""}),
                loop,
            )
            return

        asyncio.run_coroutine_threadsafe(
            _send_json_safe({"type": "transcript", "turn_id": turn_id, "transcript": transcript, "stt_ms": stt_ms}),
            loop,
        )

        from backend.core.wake_word_listener import _get_active_voice_model
        model = _get_active_voice_model()
        now_iso = _utc_iso()

        # Tier-0 instant fast path (clock / date / sleep / live project)
        try:
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            fast_res = try_fast_path_os_dispatch(transcript)
        except Exception:
            fast_res = None

        if isinstance(fast_res, dict) and fast_res.get("reply"):
            if cancel_ev.is_set():
                return
            reply_txt = str(fast_res.get("reply") or "").strip()
            t_tts = time.perf_counter()
            clip_id, b64 = _synthesize_tts_clip_and_b64(reply_txt)
            tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
            ttfa_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
            if not cancel_ev.is_set():
                asyncio.run_coroutine_threadsafe(
                    _send_json_safe({
                        "type": "chunk",
                        "turn_id": turn_id,
                        "index": 0,
                        "text": reply_txt,
                        "tts_clip_id": clip_id,
                        "tts_audio_b64": b64,
                        "tts_ms": tts_ms,
                        "ttfa_ms": ttfa_ms,
                    }),
                    loop,
                )
            _append_chat_messages([
                {"id": f"m_{int(time.time()*1000)}_u", "role": "user", "text": transcript, "model": model, "created_at": now_iso},
                {"id": f"m_{int(time.time()*1000)}_b", "role": "bot", "text": reply_txt, "model": model, "created_at": _utc_iso()},
            ])
            _record_call_log_turn(ws_call_id, model, transcript, reply_txt, ws_started_ts)
            total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
            print(f"[MobileCallWS] FAST stt={stt_ms}ms tts={tts_ms}ms ttfa={ttfa_ms}ms total={total_ms}ms | '{transcript[:60]}'")
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({
                    "type": "done",
                    "turn_id": turn_id,
                    "status": fast_res.get("status", "success"),
                    "action": fast_res.get("action", "fast_path"),
                    "transcript": transcript,
                    "reply": reply_txt,
                    "model": model,
                    "timings": {"stt_ms": stt_ms, "tts_ms": tts_ms, "ttfa_ms": ttfa_ms, "total_ms": total_ms},
                }),
                loop,
            )
            return

        # Dynamic streaming executive dispatch using user's EXACT selected model
        emitted = {"count": 0, "tts_total_ms": 0.0, "ttfa_ms": None}

        def _on_sentence(sent: str) -> None:
            if cancel_ev.is_set():
                return
            clean_s = str(sent or "").strip()
            if not clean_s:
                return
            t_tts = time.perf_counter()
            clip_id, b64 = _synthesize_tts_clip_and_b64(clean_s)
            dt_tts = round((time.perf_counter() - t_tts) * 1000.0, 1)
            if cancel_ev.is_set():
                return
            emitted["tts_total_ms"] += dt_tts
            idx = emitted["count"]
            emitted["count"] = idx + 1
            ttfa = round((time.perf_counter() - t_total) * 1000.0, 1)
            if emitted["ttfa_ms"] is None:
                emitted["ttfa_ms"] = ttfa
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({
                    "type": "chunk",
                    "turn_id": turn_id,
                    "index": idx,
                    "text": clean_s,
                    "tts_clip_id": clip_id,
                    "tts_audio_b64": b64,
                    "tts_ms": dt_tts,
                    "ttfa_ms": ttfa,
                }),
                loop,
            )

        t_llm = time.perf_counter()
        res = None
        try:
            from backend.core.unleash_executive import dispatch_unleash_executive_action
            res = dispatch_unleash_executive_action(
                transcript,
                model=model,
                on_reply_sentence=_on_sentence,
            )
        except Exception:
            res = None
        llm_ms = round((time.perf_counter() - t_llm) * 1000.0, 1)

        if cancel_ev.is_set():
            asyncio.run_coroutine_threadsafe(
                _send_json_safe({"type": "interrupted", "turn_id": turn_id}),
                loop,
            )
            return

        reply_txt = str(res.get("reply") or "").strip() if isinstance(res, dict) else ""
        if emitted["count"] == 0 and reply_txt:
            _on_sentence(reply_txt)

        if reply_txt:
            _append_chat_messages([
                {"id": f"m_{int(time.time()*1000)}_u", "role": "user", "text": transcript, "model": model, "created_at": now_iso},
                {"id": f"m_{int(time.time()*1000)}_b", "role": "bot", "text": reply_txt, "model": model, "created_at": _utc_iso()},
            ])
            _record_call_log_turn(ws_call_id, model, transcript, reply_txt, ws_started_ts)

        total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
        ttfa_ms = emitted["ttfa_ms"] or total_ms
        tts_ms = round(float(emitted["tts_total_ms"]), 1)
        _log_call_metric("ws", model, stt_ms, llm_ms, tts_ms, ttfa_ms, total_ms, chunks=int(emitted["count"]), status=str(res.get("status", "success") if isinstance(res, dict) else "error"))
        print(f"[MobileCallWS] stt={stt_ms}ms llm={llm_ms}ms tts={tts_ms}ms ttfa={ttfa_ms}ms total={total_ms}ms chunks={emitted['count']} | '{transcript[:60]}'")
        asyncio.run_coroutine_threadsafe(
            _send_json_safe({
                "type": "done",
                "turn_id": turn_id,
                "status": (res.get("status", "success") if isinstance(res, dict) else "error"),
                "action": (res.get("action", "conversational") if isinstance(res, dict) else "none"),
                "transcript": transcript,
                "reply": reply_txt,
                "model": model,
                "chunks": emitted["count"],
                "timings": {"stt_ms": stt_ms, "llm_ms": llm_ms, "tts_ms": tts_ms, "ttfa_ms": ttfa_ms, "total_ms": total_ms},
            }),
            loop,
        )

    await _send_json_safe({"type": "ready", "sample_rate": 16000, "format": "pcm16_mono"})
    try:
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            b_data = msg.get("bytes")
            if b_data is not None:
                if len(pcm_buf) + len(b_data) <= max_pcm_bytes:
                    pcm_buf.extend(b_data)
                continue
            t_data = msg.get("text")
            if not t_data:
                continue
            try:
                ev = json.loads(t_data)
            except Exception:
                continue
            mtype = str(ev.get("type") or "")
            if mtype == "ping":
                await _send_json_safe({"type": "pong"})
            elif mtype == "start_turn":
                pcm_buf.clear()
                mark_mobile_call_active(active=True, lease_sec=20.0)
            elif mtype == "interrupt":
                if active_cancel is not None:
                    active_cancel.set()
                await _send_json_safe({"type": "interrupted", "turn_id": turn_counter})
            elif mtype == "end_turn":
                if active_cancel is not None:
                    active_cancel.set()
                audio_snap = bytes(pcm_buf)
                pcm_buf.clear()
                if len(audio_snap) < 3200:
                    await _send_json_safe({"type": "done", "status": "empty", "turn_id": turn_counter, "transcript": "", "reply": ""})
                    continue
                turn_counter += 1
                cancel_ev = threading.Event()
                active_cancel = cancel_ev
                threading.Thread(
                    target=_run_turn_thread,
                    args=(audio_snap, turn_counter, cancel_ev),
                    daemon=True,
                    name=f"MobileWsTurn-{turn_counter}",
                ).start()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if active_cancel is not None:
            active_cancel.set()
        _finalize_call_log(ws_call_id, ws_started_ts)


class IntercomRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=600)


def _play_wav_bytes_on_laptop(wav_bytes: bytes) -> bool:
    """Plays Piper WAV bytes directly out of the laptop speakers (Windows winsound, zero disk I/O)."""
    if not wav_bytes or len(wav_bytes) < 128:
        return False
    try:
        import os
        if os.name == "nt":
            import winsound
            winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
            return True
    except Exception:
        pass
    return False


_WEBCAM_LOCK = threading.RLock()
_WEBCAM_CAP: Any = None
_WEBCAM_LAST_USE = 0.0
_WEBCAM_WATCHER_STARTED = False


def _release_webcam_unlocked() -> None:
    global _WEBCAM_CAP
    if _WEBCAM_CAP is not None:
        try:
            _WEBCAM_CAP.release()
        except Exception:
            pass
        _WEBCAM_CAP = None


def _ensure_webcam_idle_watcher() -> None:
    global _WEBCAM_WATCHER_STARTED
    if _WEBCAM_WATCHER_STARTED:
        return
    _WEBCAM_WATCHER_STARTED = True

    def _watcher() -> None:
        while True:
            time.sleep(2.5)
            with _WEBCAM_LOCK:
                if _WEBCAM_CAP is not None and (time.monotonic() - _WEBCAM_LAST_USE) > 10.0:
                    _release_webcam_unlocked()

    threading.Thread(target=_watcher, daemon=True, name="MobileWebcamIdleRelease").start()


@router.get("/webcam", dependencies=[Depends(require_mobile_auth)])
def mobile_webcam_snapshot_endpoint(quality: int = Query(default=72, ge=35, le=90)) -> Response:
    """
    On-demand laptop webcam frame (private Tailscale HTTPS + 4-layer auth).
    Automatically releases the webcam after 10s of inactivity so the LED turns off.
    """
    import cv2
    import os
    import sys

    global _WEBCAM_CAP, _WEBCAM_LAST_USE
    _ensure_webcam_idle_watcher()
    with _WEBCAM_LOCK:
        _WEBCAM_LAST_USE = time.monotonic()
        if _WEBCAM_CAP is None or not _WEBCAM_CAP.isOpened():
            primary_flag = getattr(cv2, "CAP_DSHOW", cv2.CAP_ANY) if (sys.platform == "win32" or os.name == "nt") else cv2.CAP_ANY
            fallback_flag = getattr(cv2, "CAP_MSMF", cv2.CAP_ANY) if (sys.platform == "win32" or os.name == "nt") else cv2.CAP_ANY
            cap = cv2.VideoCapture(0, primary_flag)
            if not cap.isOpened():
                try:
                    cap.release()
                except Exception:
                    pass
                cap = cv2.VideoCapture(0, fallback_flag)
            if not cap.isOpened():
                raise HTTPException(status_code=503, detail="Laptop webcam could not be opened.")
            try:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            except Exception:
                pass
            _WEBCAM_CAP = cap
        # Grab fresh frame
        ok, frame = _WEBCAM_CAP.read()
        if not ok or frame is None:
            _release_webcam_unlocked()
            raise HTTPException(status_code=503, detail="Webcam returned an empty frame.")
        if frame.shape[1] > 640:
            frame = cv2.resize(frame, (640, int(frame.shape[0] * (640.0 / frame.shape[1]))), interpolation=cv2.INTER_LINEAR)
        enc_ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not enc_ok:
            raise HTTPException(status_code=500, detail="Failed to encode webcam frame.")
        _WEBCAM_LAST_USE = time.monotonic()
        jpg_bytes = buf.tobytes()

    return Response(content=jpg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/webcam/stop", dependencies=[Depends(require_mobile_auth)])
def mobile_webcam_stop_endpoint() -> Dict[str, Any]:
    """Immediately releases the laptop webcam so the camera LED goes dark."""
    with _WEBCAM_LOCK:
        _release_webcam_unlocked()
    return {"status": "success", "released": True}


@router.websocket("/ws/laptop-mic")
async def mobile_ws_laptop_mic_endpoint(websocket: WebSocket) -> None:
    """
    On-demand live laptop microphone stream -> phone (16 kHz mono int16 PCM).
    Only opens the laptop mic while connected; releases it immediately on disconnect/stop.
    """
    import asyncio

    if not _authenticate_websocket(websocket):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    pa = None
    stream = None
    stop_ev = threading.Event()
    loop = asyncio.get_running_loop()

    try:
        import pyaudio
        pa = pyaudio.PyAudio()
        stream = pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=16000,
            input=True,
            frames_per_buffer=1600,
        )
    except Exception as exc:
        try:
            await websocket.send_text(json.dumps({"type": "error", "detail": f"Laptop mic unavailable: {exc}"}))
        except Exception:
            pass
        if stream is not None:
            try: stream.close()
            except Exception: pass
        if pa is not None:
            try: pa.terminate()
            except Exception: pass
        await websocket.close(code=1011)
        return

    def _reader_thread() -> None:
        while not stop_ev.is_set():
            try:
                pcm = stream.read(1600, exception_on_overflow=False)
                if pcm and not stop_ev.is_set():
                    asyncio.run_coroutine_threadsafe(websocket.send_bytes(pcm), loop)
            except Exception:
                break

    print("[MobileLaptopMicWS] Live laptop mic started -> phone")
    try:
        await websocket.send_text(json.dumps({"type": "ready", "sample_rate": 16000, "format": "pcm16_mono"}))
        threading.Thread(target=_reader_thread, daemon=True, name="MobileLaptopMicRead").start()
        while not stop_ev.is_set():
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            t_data = msg.get("text")
            if t_data:
                try:
                    ev = json.loads(t_data)
                    if ev.get("type") == "stop":
                        break
                    if ev.get("type") == "ping":
                        await websocket.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    continue
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        stop_ev.set()
        print("[MobileLaptopMicWS] Live laptop mic stopped")
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass


@router.websocket("/ws/intercom")
async def mobile_ws_intercom_endpoint(websocket: WebSocket) -> None:
    """
    Real-time live walkie-talkie / Intercom WebSocket:
    Streams raw 16 kHz mono int16 PCM from the phone mic straight out of the
    laptop speakers in real time (~100ms latency, your real voice — zero Whisper/Piper).
    """
    if not _authenticate_websocket(websocket):
        await websocket.close(code=4401)
        return

    await websocket.accept()
    pa = None
    stream = None
    try:
        import pyaudio
        pa = pyaudio.PyAudio()
        stream = pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=16000,
            output=True,
            frames_per_buffer=1600,
        )
    except Exception as exc:
        try:
            await websocket.send_text(json.dumps({"type": "error", "detail": f"Laptop speaker unavailable: {exc}"}))
        except Exception:
            pass
        if stream is not None:
            try: stream.close()
            except Exception: pass
        if pa is not None:
            try: pa.terminate()
            except Exception: pass
        await websocket.close(code=1011)
        return

    print("[MobileIntercomWS] Live intercom started -> laptop speakers")
    try:
        await websocket.send_text(json.dumps({"type": "ready", "sample_rate": 16000, "format": "pcm16_mono"}))
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            b_data = msg.get("bytes")
            if b_data:
                try:
                    stream.write(b_data)
                except Exception:
                    break
                continue
            t_data = msg.get("text")
            if t_data:
                try:
                    ev = json.loads(t_data)
                    if ev.get("type") == "stop":
                        break
                    if ev.get("type") == "ping":
                        await websocket.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    continue
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        print("[MobileIntercomWS] Live intercom stopped")
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass


@router.post("/intercom", dependencies=[Depends(require_mobile_auth)])
def mobile_intercom_text_endpoint(req: IntercomRequest) -> Dict[str, Any]:
    """Speaks text from the phone directly out of the laptop's speakers via pre-warmed Piper."""
    clean = req.text.strip()
    if not clean:
        raise HTTPException(status_code=400, detail="Text is empty.")
    from backend.core.voice_pilot import synthesize_piper_wav_bytes
    wav_bytes = synthesize_piper_wav_bytes(clean)
    if not wav_bytes:
        raise HTTPException(status_code=503, detail="Piper voice is not available on laptop.")
    threading.Thread(target=_play_wav_bytes_on_laptop, args=(wav_bytes,), daemon=True, name="MobileIntercomPlay").start()
    return {"status": "success", "spoken": True, "text": clean}


@router.post("/intercom-audio", dependencies=[Depends(require_mobile_auth)])
async def mobile_intercom_audio_endpoint(audio: UploadFile = File(...)) -> Dict[str, Any]:
    """Transcribes a quick phone voice clip via Whisper and plays it out of the laptop speakers."""
    import os
    import tempfile
    raw = await audio.read()
    if not raw:
        return {"status": "empty", "transcript": ""}
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio clip too large.")
    suffix = Path(audio.filename or "intercom.m4a").suffix.lower() or ".m4a"
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tf:
            tf.write(raw)
            tmp_path = tf.name
        transcript = _transcribe_audio_file_local(tmp_path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    if not transcript:
        return {"status": "empty", "transcript": ""}
    from backend.core.voice_pilot import synthesize_piper_wav_bytes
    wav_bytes = synthesize_piper_wav_bytes(transcript)
    if wav_bytes:
        threading.Thread(target=_play_wav_bytes_on_laptop, args=(wav_bytes,), daemon=True, name="MobileIntercomPlay").start()
    return {"status": "success", "spoken": bool(wav_bytes), "transcript": transcript}


@router.get("/call-logs", dependencies=[Depends(require_mobile_auth)])
def get_call_logs_endpoint(limit: int = Query(default=50, ge=1, le=100)) -> Dict[str, Any]:
    """Returns grouped 1:1 call session transcripts (newest first)."""
    with _CALL_LOGS_LOCK:
        logs = _load_call_logs_unlocked()
    items = []
    for entry in reversed(logs[-limit:]):
        msgs = entry.get("messages") or []
        preview = ""
        if msgs:
            preview = str(msgs[0].get("text") or "")[:90]
        items.append({
            "id": entry.get("id"),
            "started_at": entry.get("started_at"),
            "ended_at": entry.get("ended_at"),
            "duration_sec": int(entry.get("duration_sec") or 0),
            "model": entry.get("model") or "",
            "msg_count": len(msgs),
            "preview": preview,
            "messages": msgs,
        })
    return {"status": "success", "logs": items}


@router.delete("/call-logs/{log_id}", dependencies=[Depends(require_mobile_auth)])
def delete_call_log_endpoint(log_id: str) -> Dict[str, Any]:
    with _CALL_LOGS_LOCK:
        logs = _load_call_logs_unlocked()
        kept = [x for x in logs if x.get("id") != log_id]
        if len(kept) == len(logs):
            raise HTTPException(status_code=404, detail="Call log not found.")
        _save_call_logs_unlocked(kept)
    return {"status": "success", "deleted": log_id}


@router.delete("/call-logs", dependencies=[Depends(require_mobile_auth)])
def clear_call_logs_endpoint() -> Dict[str, Any]:
    with _CALL_LOGS_LOCK:
        _save_call_logs_unlocked([])
    return {"status": "success", "cleared": True}


class CrashReportRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    stack: str = Field(default="", max_length=8000)
    app_version: str = Field(default="", max_length=32)
    device_model: str = Field(default="", max_length=80)
    android_sdk: Optional[int] = None


@router.post("/crash-report", dependencies=[Depends(require_mobile_auth)])
def mobile_crash_report_endpoint(req: CrashReportRequest) -> Dict[str, Any]:
    """Local-only crash inbox for Android uncaught exceptions (zero third-party cloud)."""
    _append_bounded_jsonl(
        CRASH_REPORTS_PATH,
        {
            "ts": _utc_iso(),
            "app_version": req.app_version,
            "device_model": req.device_model,
            "android_sdk": req.android_sdk,
            "message": req.message,
            "stack": req.stack,
        },
        max_lines=100,
    )
    return {"status": "success", "stored": True}


@router.get("/metrics")
def mobile_metrics_endpoint(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> Dict[str, Any]:
    """Localhost-only real-world call latency summary & recent turns."""
    _require_localhost(request)
    rows = _read_recent_jsonl(CALL_METRICS_PATH, limit=limit)
    def _avg(key: str) -> float:
        vals = [float(r.get(key) or 0.0) for r in rows if r.get(key) is not None]
        return round(sum(vals) / len(vals), 1) if vals else 0.0
    return {
        "status": "success",
        "turns_count": len(rows),
        "averages": {
            "stt_ms": _avg("stt_ms"),
            "llm_ms": _avg("llm_ms"),
            "tts_ms": _avg("tts_ms"),
            "ttfa_ms": _avg("ttfa_ms"),
            "total_ms": _avg("total_ms"),
        },
        "recent": rows[-20:],
    }


@router.get("/audit-log")
def mobile_audit_log_endpoint(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> Dict[str, Any]:
    """Localhost-only security audit log (pairing, failures, revokes, WS auth)."""
    _require_localhost(request)
    return {
        "status": "success",
        "events": _read_recent_jsonl(SECURITY_AUDIT_PATH, limit=limit),
        "crash_reports": _read_recent_jsonl(CRASH_REPORTS_PATH, limit=20),
    }


@router.get("/lab", dependencies=[Depends(require_mobile_auth)])
def mobile_lab_endpoint() -> Dict[str, Any]:
    """Returns pending suggestions, recent Sim Lab runs, and self-patch runs for the mobile Lab tab."""
    proposals: List[Dict[str, Any]] = []
    sim_runs: List[Dict[str, Any]] = []
    patches: List[Dict[str, Any]] = []
    try:
        from backend.core.cognitive_loop import list_proposals
        proposals = list_proposals(status="pending", limit=20)
    except Exception:
        pass
    try:
        from backend.core.sim_lab import list_sim_runs
        sim_runs = list_sim_runs(limit=10)
    except Exception:
        pass
    try:
        from backend.core.self_patcher import list_self_patches
        patches = list_self_patches(limit=10)
    except Exception:
        pass
    return {
        "status": "success",
        "proposals": proposals,
        "sim_runs": sim_runs,
        "patches": patches,
    }


class MobileResolveRequest(BaseModel):
    action: str = Field(..., description="'approve' or 'dismiss'")


@router.post("/lab/proposals/{proposal_id}/resolve", dependencies=[Depends(require_mobile_auth)])
def mobile_resolve_proposal_endpoint(proposal_id: str, req: MobileResolveRequest) -> Dict[str, Any]:
    from backend.core.cognitive_loop import resolve_proposal
    res = resolve_proposal(proposal_id=proposal_id, action=req.action)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error", "Could not resolve proposal."))
    return res


@router.post("/lab/patches/{patch_id}/apply", dependencies=[Depends(require_mobile_auth)])
def mobile_apply_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    from backend.core.self_patcher import apply_verified_patch
    res = apply_verified_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Patch could not be applied."))
    return res


@router.post("/lab/patches/{patch_id}/rollback", dependencies=[Depends(require_mobile_auth)])
def mobile_rollback_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    from backend.core.self_patcher import rollback_patch
    res = rollback_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Rollback failed."))
    return res


@router.get("/tasks", dependencies=[Depends(require_mobile_auth)])
def mobile_tasks_endpoint() -> Dict[str, Any]:
    from backend.core.task_daemon import list_active_tasks
    tasks = list_active_tasks()
    return {"status": "success", "count": len(tasks), "tasks": tasks}


class MobileTaskControlRequest(BaseModel):
    action: str = Field(..., description="'pause', 'resume', or 'cancel'")


@router.post("/tasks/{task_id}/control", dependencies=[Depends(require_mobile_auth)])
def mobile_task_control_endpoint(task_id: str, req: MobileTaskControlRequest) -> Dict[str, Any]:
    from backend.core.task_daemon import pause_task, resume_task, cancel_task
    act = req.action.strip().lower()
    if act == "pause":
        return pause_task(task_id)
    if act == "resume":
        return resume_task(task_id)
    if act == "cancel":
        return cancel_task(task_id)
    raise HTTPException(status_code=400, detail="action must be 'pause', 'resume', or 'cancel'.")


class MobileQuickActionRequest(BaseModel):
    action: str = Field(..., description="volume_up|volume_down|volume_mute|lock_workstation|open_app|pointer_dismiss")
    target: Optional[str] = Field(default=None)


@router.post("/quick-action", dependencies=[Depends(require_mobile_auth)])
def mobile_quick_action_endpoint(req: MobileQuickActionRequest) -> Dict[str, Any]:
    act = req.action.strip().lower()
    if act in ("volume_up", "volume_down", "volume_mute", "lock_workstation", "sleep_workstation"):
        from backend.core.unleash_executive import system_control
        res = system_control(act)
        return {"status": "success", "action": act, "result": res}
    if act == "open_app":
        app_name = (req.target or "").strip()
        if not app_name:
            raise HTTPException(status_code=400, detail="target app name required for open_app.")
        from backend.core.unleash_executive import launch_app
        res = launch_app(app_name)
        return {"status": res.get("status", "success"), "action": act, "target": app_name, "result": res}
    if act == "pointer_dismiss":
        from backend.core.pointer_overlay import dismiss_screen_pointer
        return dismiss_screen_pointer()
    raise HTTPException(status_code=400, detail=f"Unsupported quick action: {act}")


@router.get("/screen", dependencies=[Depends(require_mobile_auth)])
def mobile_screen_snapshot_endpoint(
    since_seq: Optional[int] = Query(default=None),
    skip_unchanged: bool = Query(default=False),
) -> Response:
    """
    Returns a compressed on-demand JPEG snapshot via zero-disk RAM Shared-Memory capture.
    When `skip_unchanged=true` (Live Screen View), returns 204 No Content if the screen
    has not meaningfully changed (<0.5% visual delta) to save bandwidth & battery.
    """
    try:
        from backend.core.shm_capture import capture_frame_to_shm, read_shm_frame_jpeg
        meta = capture_frame_to_shm()
        seq = int(meta.get("seq", 0))
        delta = float(meta.get("visual_delta_pct", 100.0))
        if skip_unchanged and since_seq is not None and seq > int(since_seq) and delta < 0.5:
            return Response(status_code=204, headers={"Cache-Control": "no-store", "X-Frame-Seq": str(seq), "X-Visual-Delta": str(delta)})
        jpeg_bytes = read_shm_frame_jpeg(max_width=1280, quality=68, capture_new=False)
        return Response(
            content=jpeg_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Frame-Seq": str(seq), "X-Visual-Delta": str(delta)},
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Screen capture unavailable ({exc}). Launch Unleash via start_studio.bat on your desktop and unlock Windows.",
        )


def _mobile_app_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "mobile-app"


def _read_mobile_app_version() -> str:
    app_json = _mobile_app_root() / "app.json"
    if app_json.exists():
        try:
            data = json.loads(app_json.read_text(encoding="utf-8"))
            ver = str((data.get("expo") or {}).get("version") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    return "0.0.0"


def _find_release_apk() -> Optional[Path]:
    release_dir = _mobile_app_root() / "android" / "app" / "build" / "outputs" / "apk" / "release"
    for name in ("Unleash.apk", "app-release.apk"):
        p = release_dir / name
        if p.exists() and p.is_file() and p.stat().st_size > 0:
            return p
    return None


def _parse_semver_tuple(ver: str) -> tuple:
    parts: List[int] = []
    for piece in str(ver or "0").strip().lstrip("v").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


@router.get("/app-update", dependencies=[Depends(require_mobile_auth)])
def mobile_app_update_info_endpoint(
    current_version: str = Query(default="0.0.0"),
) -> Dict[str, Any]:
    """Checks whether your laptop has a newer Unleash.apk ready for 1-tap download."""
    latest = _read_mobile_app_version()
    apk = _find_release_apk()
    apk_available = apk is not None
    update_available = apk_available and (_parse_semver_tuple(latest) > _parse_semver_tuple(current_version))
    size_bytes = int(apk.stat().st_size) if apk else 0
    return {
        "status": "success",
        "current_version": current_version,
        "latest_version": latest,
        "apk_available": apk_available,
        "update_available": update_available,
        "size_bytes": size_bytes,
        "download_path": "/api/mobile/app-update/download" if apk_available else None,
    }


@router.get("/app-update/download", dependencies=[Depends(require_mobile_auth)])
def mobile_app_update_download_endpoint():
    """Streams the latest built Unleash.apk securely over Tailscale/LAN to your locked phone."""
    from fastapi.responses import FileResponse
    apk = _find_release_apk()
    if not apk:
        raise HTTPException(status_code=404, detail="No release Unleash.apk found on laptop.")
    return FileResponse(
        path=str(apk),
        media_type="application/vnd.android.package-archive",
        filename="Unleash.apk",
        headers={"Cache-Control": "no-store"},
    )


def _list_installed_ollama_models() -> List[Dict[str, Any]]:
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        out: List[Dict[str, Any]] = []
        for item in payload.get("models") or []:
            name = str(item.get("name") or "").strip()
            if not name or "embed" in name.lower():
                continue
            size_b = int(item.get("size") or 0)
            out.append({
                "name": name,
                "size_gb": round(size_b / (1024 ** 3), 1) if size_b > 0 else 0.0,
            })
        out.sort(key=lambda m: (m["size_gb"] if m["size_gb"] > 0 else 999.0, m["name"]))
        return out
    except Exception:
        return []


def _voice_config_path() -> Path:
    from backend.core.wake_word_listener import CONFIG_PATH
    return Path(CONFIG_PATH)


@router.get("/models", dependencies=[Depends(require_mobile_auth)])
def mobile_list_models_endpoint() -> Dict[str, Any]:
    """Lists installed local Ollama models so you can pick the active model from your phone."""
    from backend.core.wake_word_listener import _get_active_voice_model
    models = _list_installed_ollama_models()
    active = _get_active_voice_model()
    return {
        "status": "success",
        "active_model": active,
        "models": models,
    }


class MobileSelectModelRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=160)


@router.post("/model", dependencies=[Depends(require_mobile_auth)])
def mobile_select_model_endpoint(req: MobileSelectModelRequest) -> Dict[str, Any]:
    """Switches the active Chat Arena / Voice / Mobile model on your laptop."""
    chosen = req.model.strip()
    if not chosen:
        raise HTTPException(status_code=400, detail="Model name is required.")
    installed = _list_installed_ollama_models()
    if installed and not any(m["name"] == chosen for m in installed):
        raise HTTPException(status_code=400, detail=f"Model '{chosen}' is not installed in Ollama.")
    cfg_path = _voice_config_path()
    with _AUTH_LOCK:
        cfg: Dict[str, Any] = {}
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8")) or {}
            except Exception:
                cfg = {}
        old_model = str(cfg.get("voice_llm_model") or cfg.get("active_model") or "")
        cfg["voice_llm_model"] = chosen
        cfg["active_model"] = chosen
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    _prewarm_model_async(chosen, old_model=old_model)
    return {"status": "success", "active_model": chosen}


# ---------------------------------------------------------------------------
# Mobile Custom Piper Voice Library (.onnx + .onnx.json) & Laptop Voice Sync
# ---------------------------------------------------------------------------
def _slugify_voice_id(name: str) -> str:
    import re as _re
    cleaned = _re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "").strip()).strip("_").lower()
    return cleaned[:48] or f"voice_{int(time.time())}"


def _list_voices_payload() -> Dict[str, Any]:
    from backend.core.voice_pilot import VOICES_DIR, load_voice_config
    cfg = load_voice_config() or {}
    names_map = cfg.get("mobile_custom_voices") or {}
    if not isinstance(names_map, dict):
        names_map = {}
    voices: List[Dict[str, Any]] = []
    if VOICES_DIR.exists():
        for p in sorted(VOICES_DIR.glob("*.onnx")):
            if not p.is_file():
                continue
            vid = p.stem
            cfg_file = VOICES_DIR / f"{vid}.onnx.json"
            display = str(names_map.get(vid) or vid.replace("_", " ").replace("-", " ").title())
            voices.append({
                "id": vid,
                "name": display,
                "filename": p.name,
                "size_mb": round(p.stat().st_size / (1024.0 * 1024.0), 1),
                "has_json": cfg_file.exists(),
            })
    mode = str(cfg.get("mode") or "work").lower()
    laptop_voice = str(
        (cfg.get("cinema_voice") if mode == "cinema" else cfg.get("work_voice"))
        or cfg.get("default_internet_voice")
        or "default"
    )
    return {
        "status": "success",
        "laptop_voice": laptop_voice,
        "use_custom": bool(cfg.get("mobile_use_custom_voice", False)),
        "selected_voice_id": str(cfg.get("mobile_custom_voice_id") or ""),
        "voices": voices,
    }


def _update_voice_cfg(mutator) -> Dict[str, Any]:
    cfg_path = _voice_config_path()
    with _AUTH_LOCK:
        cfg: Dict[str, Any] = {}
        if cfg_path.exists():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8")) or {}
            except Exception:
                cfg = {}
        mutator(cfg)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return cfg


@router.get("/voices", dependencies=[Depends(require_mobile_auth)])
def mobile_list_voices_endpoint() -> Dict[str, Any]:
    """Lists saved local Piper .onnx voices, display names, laptop default voice, and mobile toggle state."""
    return _list_voices_payload()


class MobileSelectVoiceRequest(BaseModel):
    use_custom: bool
    voice_id: Optional[str] = Field(default=None, max_length=64)


@router.post("/voices/select", dependencies=[Depends(require_mobile_auth)])
def mobile_select_voice_endpoint(req: MobileSelectVoiceRequest) -> Dict[str, Any]:
    """Toggles between laptop's selected voice (use_custom=false) and a saved custom .onnx voice (use_custom=true)."""
    from backend.core.voice_pilot import VOICES_DIR
    vid = (req.voice_id or "").strip()
    if req.use_custom:
        if not vid:
            raise HTTPException(status_code=400, detail="Select a custom voice first.")
        safe_id = _slugify_voice_id(vid)
        if not (VOICES_DIR / f"{safe_id}.onnx").exists():
            raise HTTPException(status_code=404, detail="Selected voice file not found on laptop.")
        vid = safe_id

    def _mut(cfg: Dict[str, Any]) -> None:
        cfg["mobile_use_custom_voice"] = bool(req.use_custom)
        if vid:
            cfg["mobile_custom_voice_id"] = vid

    _update_voice_cfg(_mut)
    return _list_voices_payload()


@router.post("/voices/upload", dependencies=[Depends(require_mobile_auth)])
async def mobile_upload_voice_endpoint(
    name: str = Form(..., min_length=1, max_length=64),
    onnx_file: UploadFile = File(...),
    json_file: UploadFile = File(...),
) -> Dict[str, Any]:
    """Uploads and saves a Piper .onnx + .onnx.json voice pair with a custom display name."""
    from backend.core.voice_pilot import VOICES_DIR, _PIPER_VOICE_CACHE

    display_name = name.strip()
    voice_id = _slugify_voice_id(display_name)
    onnx_name = str(onnx_file.filename or "").lower()
    json_name = str(json_file.filename or "").lower()
    if onnx_name and not onnx_name.endswith(".onnx"):
        raise HTTPException(status_code=400, detail="Voice model must be a .onnx file.")
    if json_name and not json_name.endswith(".json"):
        raise HTTPException(status_code=400, detail="Voice config must be a .onnx.json file.")

    # Stream .onnx safely with 180 MB cap
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    dst_onnx = VOICES_DIR / f"{voice_id}.onnx"
    dst_json = VOICES_DIR / f"{voice_id}.onnx.json"
    tmp_onnx = VOICES_DIR / f".{voice_id}.onnx.tmp"
    max_bytes = 180 * 1024 * 1024
    total = 0
    try:
        with open(tmp_onnx, "wb") as out:
            while True:
                chunk = await onnx_file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(status_code=413, detail="Voice .onnx file exceeds 180 MB limit.")
                out.write(chunk)
        if total < 10_000:
            raise HTTPException(status_code=400, detail="Uploaded .onnx file looks too small / invalid.")
        json_raw = await json_file.read(2 * 1024 * 1024)
        try:
            parsed_cfg = json.loads(json_raw.decode("utf-8"))
            if not isinstance(parsed_cfg, dict):
                raise ValueError("JSON root must be an object.")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid .onnx.json file: {exc}")

        if dst_onnx.exists():
            try:
                _PIPER_VOICE_CACHE.pop(str(dst_onnx.resolve()), None)
            except Exception:
                pass
        os.replace(tmp_onnx, dst_onnx)
        dst_json.write_text(json.dumps(parsed_cfg, indent=2), encoding="utf-8")
    except HTTPException:
        if tmp_onnx.exists():
            try: tmp_onnx.unlink()
            except Exception: pass
        raise
    except Exception as exc:
        if tmp_onnx.exists():
            try: tmp_onnx.unlink()
            except Exception: pass
        raise HTTPException(status_code=500, detail=f"Failed to save voice files: {exc}")

    def _mut(cfg: Dict[str, Any]) -> None:
        m = cfg.get("mobile_custom_voices")
        if not isinstance(m, dict):
            m = {}
        m[voice_id] = display_name
        cfg["mobile_custom_voices"] = m
        cfg["mobile_custom_voice_id"] = voice_id

    _update_voice_cfg(_mut)
    return _list_voices_payload()


@router.delete("/voices/{voice_id}", dependencies=[Depends(require_mobile_auth)])
def mobile_delete_voice_endpoint(voice_id: str) -> Dict[str, Any]:
    """Deletes a saved custom Piper voice and falls back to laptop voice if it was active."""
    from backend.core.voice_pilot import VOICES_DIR, _PIPER_VOICE_CACHE
    safe_id = _slugify_voice_id(voice_id)
    target_onnx = VOICES_DIR / f"{safe_id}.onnx"
    target_json = VOICES_DIR / f"{safe_id}.onnx.json"
    if not target_onnx.exists():
        raise HTTPException(status_code=404, detail="Voice not found.")
    try:
        _PIPER_VOICE_CACHE.pop(str(target_onnx.resolve()), None)
    except Exception:
        pass
    try: target_onnx.unlink()
    except Exception: pass
    if target_json.exists():
        try: target_json.unlink()
        except Exception: pass

    def _mut(cfg: Dict[str, Any]) -> None:
        m = cfg.get("mobile_custom_voices")
        if isinstance(m, dict):
            m.pop(safe_id, None)
        if cfg.get("mobile_custom_voice_id") == safe_id:
            cfg["mobile_custom_voice_id"] = ""
            cfg["mobile_use_custom_voice"] = False

    _update_voice_cfg(_mut)
    return _list_voices_payload()


# ---------------------------------------------------------------------------
# Smart AC-aware Keep-Awake (Windows Modern Standby / S0 protection)
# ---------------------------------------------------------------------------
_KEEP_AWAKE_STOP_EVENT = threading.Event()
_KEEP_AWAKE_THREAD: Optional[threading.Thread] = None
_KEEP_AWAKE_ACTIVE = False
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _get_windows_power_status() -> tuple[bool, int]:
    """Returns (on_ac, battery_percent) on Windows. battery_percent is -1 if unknown."""
    if sys.platform != "win32":
        return False, -1
    try:
        import ctypes

        class _SYSTEM_POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_byte),
                ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = _SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            on_ac = (status.ACLineStatus == 1)
            pct = int(status.BatteryLifePercent)
            if pct > 100:
                pct = -1
            return on_ac, pct
    except Exception:
        pass
    return False, -1


def _is_windows_on_ac_power() -> bool:
    """Returns True on Windows when plugged into AC power (False on battery/unknown)."""
    on_ac, _ = _get_windows_power_status()
    return on_ac


def _should_hold_keep_awake() -> bool:
    """Hold ES_SYSTEM_REQUIRED when paired, enabled, and either on AC or on battery > 30%."""
    if sys.platform != "win32":
        return False
    try:
        info = _load_or_create_token(rotate=False)
        if not info.get("bound_device_id"):
            return False
        if not bool(info.get("keep_awake_when_locked", True)):
            return False
        on_ac, pct = _get_windows_power_status()
        if on_ac:
            return True
        if bool(info.get("keep_awake_on_battery", True)) and pct > 30:
            return True
        return False
    except Exception:
        return False


def _mobile_keep_awake_worker(interval_sec: float = 30.0) -> None:
    """Per-thread SetThreadExecutionState loop (never sets ES_DISPLAY_REQUIRED so screen locks/offs normally)."""
    global _KEEP_AWAKE_ACTIVE
    if sys.platform != "win32":
        return
    try:
        import ctypes
        set_exec_state = ctypes.windll.kernel32.SetThreadExecutionState
    except Exception:
        return

    holding = False
    try:
        while not _KEEP_AWAKE_STOP_EVENT.is_set():
            want = _should_hold_keep_awake()
            if want and not holding:
                try:
                    set_exec_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
                    holding = True
                    _KEEP_AWAKE_ACTIVE = True
                    print("[Mobile Keep-Awake] Enabled (AC + paired): screen locks normally, backend stays online.")
                except Exception:
                    pass
            elif not want and holding:
                try:
                    set_exec_state(_ES_CONTINUOUS)
                    holding = False
                    _KEEP_AWAKE_ACTIVE = False
                    print("[Mobile Keep-Awake] Released (on battery, unpaired, or disabled).")
                except Exception:
                    pass
            try:
                from backend.core.agent_tools import release_idle_ocr_reader
                release_idle_ocr_reader(idle_sec=300.0)
            except Exception:
                pass
            if not is_mobile_call_active():
                try:
                    from backend.core.wake_word_listener import release_idle_whisper_model
                    release_idle_whisper_model(idle_sec=900.0)
                except Exception:
                    pass
            _KEEP_AWAKE_STOP_EVENT.wait(timeout=interval_sec)
    finally:
        if holding:
            try:
                set_exec_state(_ES_CONTINUOUS)
            except Exception:
                pass
        _KEEP_AWAKE_ACTIVE = False


def start_mobile_keep_awake_loop(interval_sec: float = 30.0) -> None:
    """Starts the idempotent Windows AC-aware keep-awake thread so locked laptops stay reachable."""
    global _KEEP_AWAKE_THREAD
    if sys.platform != "win32":
        return
    if _KEEP_AWAKE_THREAD is not None and _KEEP_AWAKE_THREAD.is_alive():
        return
    _KEEP_AWAKE_STOP_EVENT.clear()
    _KEEP_AWAKE_THREAD = threading.Thread(
        target=_mobile_keep_awake_worker,
        args=(interval_sec,),
        daemon=True,
        name="MobileKeepAwake",
    )
    _KEEP_AWAKE_THREAD.start()


def stop_mobile_keep_awake() -> None:
    """Signals the keep-awake thread to release ES_SYSTEM_REQUIRED and exit cleanly."""
    global _KEEP_AWAKE_THREAD
    _KEEP_AWAKE_STOP_EVENT.set()
    t = _KEEP_AWAKE_THREAD
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    _KEEP_AWAKE_THREAD = None


def get_mobile_keep_awake_active() -> bool:
    return bool(_KEEP_AWAKE_ACTIVE)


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
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/mobile", tags=["Unleash Mobile"])

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MOBILE_AUTH_PATH = _DATA_DIR / "mobile_auth.json"
MOBILE_EVENTS_PATH = _DATA_DIR / "mobile_events.json"
MOBILE_CHAT_HISTORY_PATH = _DATA_DIR / "mobile_chat_history.json"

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
                raise HTTPException(
                    status_code=403,
                    detail="Device locked: another phone is already paired to this laptop.",
                )
        elif req_dev_id and len(req_dev_id) >= 8:
            current["bound_device_id"] = req_dev_id
            current["bound_device_name"] = _extract_device_name(request)
            current["bound_at"] = _utc_iso()
            _save_auth_data(current)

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

    ts_bin = _find_tailscale_bin()
    if ts_bin:
        tailscale_installed = True
        try:
            r = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                first_ip = (r.stdout or "").strip().splitlines()[0].strip() if (r.stdout or "").strip() else ""
                if first_ip and _is_tailscale_ip(first_ip):
                    tailscale_ip = first_ip
                    tailscale_active = True
        except Exception:
            pass
        if tailscale_active:
            try:
                rs = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=3)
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
            rsv = subprocess.run([ts_bin, "serve", "status"], capture_output=True, text=True, timeout=3)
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


def should_escalate_to_call(
    urgency: str = "normal",
    force: bool = False,
    now_hour: Optional[int] = None,
    now_ts: Optional[float] = None,
    pc_idle_sec: Optional[float] = None,
) -> tuple:
    """
    Decides whether a proactive alert should ring the user's phone as a Call
    versus arriving as a quiet message. Enforces:
      - calls_enabled toggle
      - active-at-PC guard (doesn't ring your phone while you're using your laptop!)
      - quiet hours (supports overnight ranges like 23 -> 7; bypassed by 'critical')
      - anti-spam cooldown (30 min for 'high', short 5 min safety gap for 'critical')
    """
    if force:
        return True, "forced"
    norm_u = str(urgency or "normal").strip().lower()
    if norm_u not in ("high", "critical"):
        return False, "low_urgency"
    auth = _load_or_create_token(rotate=False)
    if not bool(auth.get("calls_enabled", True)):
        return False, "calls_disabled"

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
) -> Dict[str, Any]:
    """Queues a proactive message or incoming call event for the paired Android phone."""
    norm_kind = "call" if str(kind).strip().lower() == "call" else "message"
    norm_prio = str(priority or "normal").strip().lower()
    if norm_prio not in ("low", "normal", "high"):
        norm_prio = "normal"

    now_ts = time.time()
    event = {
        "id": f"evt_{int(now_ts * 1000)}_{secrets.token_hex(3)}",
        "kind": norm_kind,
        "title": str(title or ("Unleash Call" if norm_kind == "call" else "Unleash"))[:120],
        "body": str(body or "")[:1000],
        "priority": "high" if norm_kind == "call" else norm_prio,
        "created_at": _utc_iso(),
        "ts": now_ts,
        "acked": False,
        "acked_at": None,
        "ack_action": None,
    }
    with _EVENTS_LOCK:
        events = _load_events_unlocked()
        events.append(event)
        _save_events_unlocked(events)

    if norm_kind == "call":
        with _AUTH_LOCK:
            auth = _load_or_create_token(rotate=False)
            auth["last_call_ts"] = now_ts
            _save_auth_data(auth)

    if send_push:
        auth = _load_or_create_token(rotate=False)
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
    expo_push_token: str = Field(..., min_length=8, max_length=256)


@router.post("/push-token", dependencies=[Depends(require_mobile_auth)])
def register_push_token_endpoint(req: PushTokenRequest) -> Dict[str, Any]:
    with _AUTH_LOCK:
        info = _load_or_create_token(rotate=False)
        info["expo_push_token"] = req.expo_push_token.strip()
        _save_auth_data(info)
    return {"status": "success", "registered": True}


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
    """Synthesizes reply text via local Piper ONNX and caches WAV bytes for mobile playback."""
    import os
    import tempfile
    clean = str(text or "").strip()
    if not clean:
        return None
    tmp_path = ""
    try:
        from backend.core.voice_pilot import synthesize_with_piper
        with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as tf:
            tmp_path = tf.name
        ok = synthesize_with_piper(clean[:600], tmp_path)
        if not ok or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) < 128:
            return None
        wav_bytes = Path(tmp_path).read_bytes()
        clip_id = f"tts_{int(time.time() * 1000)}_{secrets.token_hex(4)}"
        with _TTS_LOCK:
            _TTS_CACHE[clip_id] = wav_bytes
            _TTS_ORDER.append(clip_id)
            while len(_TTS_ORDER) > 20:
                old = _TTS_ORDER.pop(0)
                _TTS_CACHE.pop(old, None)
        return clip_id
    except Exception:
        return None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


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
                    "keep_alive": "30m",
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
    """Live Call Mode turn handler (attaches real local Piper TTS WAV clip when speak=True)."""
    mark_mobile_call_active(active=True, lease_sec=15.0)
    out = mobile_chat_endpoint(req)
    out["call_mode"] = True
    if req.speak and out.get("reply"):
        out["tts_clip_id"] = _synthesize_tts_clip(out["reply"])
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
        beam_size=2,
        temperature=0.0,
        vad_filter=True,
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
        out["tts_clip_id"] = _synthesize_tts_clip(out["reply"])
        tts_ms = round((time.perf_counter() - t_tts) * 1000.0, 1)
    total_ms = round((time.perf_counter() - t_total) * 1000.0, 1)
    out["timings"] = {"stt_ms": stt_ms, "llm_ms": llm_ms, "tts_ms": tts_ms, "total_ms": total_ms}
    print(f"[MobileCall] stt={stt_ms}ms llm={llm_ms}ms tts={tts_ms}ms total={total_ms}ms | '{transcript[:60]}'")
    return out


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
def mobile_screen_snapshot_endpoint() -> Response:
    """Returns a compressed on-demand JPEG snapshot via zero-disk RAM Shared-Memory capture."""
    try:
        from backend.core.shm_capture import read_shm_frame_jpeg
        jpeg_bytes = read_shm_frame_jpeg(max_width=1280, quality=68, capture_new=True)
        return Response(content=jpeg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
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

"""
Universal, Zero-Hardcoding Connected Accounts Hub for Unleash-Agent.

Design principles:
1. ZERO vendor-specific code branches (`if github:` / `if gmail:` do not exist here).
   All connectors are defined declaratively via 4 standard protocols:
     - `api_token`       : Generic REST API (base_url, auth_header, auth_scheme, verify_path, extra_headers)
     - `imap_smtp`       : Generic IMAP/SMTP email (reuses `comms_tools._infer_mail_servers`)
     - `mcp`             : Universal MCP server registration (command/args or server_url)
     - `browser_session` : Persistent browser profile reference (no password ever stored)
   Starter templates live in editable `backend/data/account_presets.json`.
2. Encrypted secrets at rest via `backend.core.credential_vault` (AES-256-GCM).
   Raw tokens / app passwords are NEVER returned by any read API, log, or agent tool.
3. Demand-driven, zero-waste watchers:
   - Default is IDLE (0 background threads, 0 polling, 0 CPU/RAM/battery drain).
   - A watcher thread starts ONLY when at least one watch rule is enabled, and exits
     automatically as soon as all rules complete (one-shot) or are paused/deleted.
   - Pure stdlib HTTP / IMAP polling — NO headless browser, NO LLM calls until a match occurs.
4. Human-in-the-loop write actions:
   - All mutating API/email actions are queued as `pending_approval` and NEVER execute
     until explicitly approved via `approve_action(action_id)`.
5. Prompt-injection hygiene:
   - Matched external payloads (email subjects/snippets, JSON summaries) are bounded and
     passed through `prompt_injection_guard` when available.
"""

from __future__ import annotations

import hashlib
import imaplib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.header import decode_header
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_PRESETS_FILE = Path(__file__).resolve().parent / "account_presets.json"
USER_PRESETS_FILE = DATA_DIR / "account_presets.json"
STATE_FILE = DATA_DIR / "connected_accounts.json"

VALID_CONNECTOR_TYPES = ("api_token", "imap_smtp", "mcp", "browser_session")
VALID_WATCH_KINDS = ("http_json", "imap_search")
VALID_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
MIN_POLL_INTERVAL_SEC = 60
DEFAULT_POLL_INTERVAL_SEC = 900  # 15 min (battery-friendly)

_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DISALLOWED_HOSTS = {"169.254.169.254", "metadata.google.internal"}

_STATE_LOCK = threading.RLock()
_WATCH_THREAD_LOCK = threading.Lock()
_WATCH_STOP_EVENT = threading.Event()
_WATCH_WAKE_EVENT = threading.Event()
_WATCH_THREAD: Optional[threading.Thread] = None

_NOTIFY_HOOK: Optional[Callable[[Dict[str, Any]], None]] = None


def set_notification_hook(hook: Optional[Callable[[Dict[str, Any]], None]]) -> None:
    """Optional callback invoked with `{rule_id, label, account_id, summary, matches}` when a watcher matches."""
    global _NOTIFY_HOOK
    _NOTIFY_HOOK = hook


def _secret_key(account_id: str, slot: str) -> str:
    return f"acct:{account_id}:{slot}"


def _vault_set(key: str, value: str) -> None:
    from backend.core.credential_vault import store_secret
    res = store_secret(key, value)
    if res.get("status") != "success":
        raise RuntimeError(res.get("message") or "Failed to store secret in vault.")


def _vault_get(key: str) -> Optional[str]:
    from backend.core.credential_vault import get_secret
    val = get_secret(key)
    return val if (val and str(val).strip()) else None


def _vault_delete(key: str) -> None:
    from backend.core.credential_vault import delete_secret
    delete_secret(key)


def _sanitize_untrusted_text(text: str, max_len: int = 240) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 3] + "..."
    try:
        from backend.core.prompt_injection_guard import sanitize_external_text
        res = sanitize_external_text(clean)
        if isinstance(res, str):
            return res[:max_len]
    except Exception:
        pass
    return clean


def _validate_url(url: str, *, allow_empty: bool = False) -> str:
    clean = (url or "").strip()
    if not clean:
        if allow_empty:
            return ""
        raise ValueError("URL cannot be empty.")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'; only http/https are allowed.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("URL must include a valid hostname.")
    if host in _DISALLOWED_HOSTS:
        raise ValueError(f"Blocked metadata host '{host}'.")
    return clean


def _normalize_id(raw: str, fallback_prefix: str = "acct") -> str:
    low = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    if not low:
        low = f"{fallback_prefix}-{uuid.uuid4().hex[:6]}"
    low = low[:48]
    if not _SAFE_ID_RE.match(low):
        low = f"{fallback_prefix}-{uuid.uuid4().hex[:6]}"
    return low


def _default_state() -> Dict[str, Any]:
    return {"accounts": {}, "watchers": {}, "actions": {}}


def _load_state_unlocked() -> Dict[str, Any]:
    if not STATE_FILE.exists():
        return _default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _default_state()
        return {
            "accounts": data.get("accounts") if isinstance(data.get("accounts"), dict) else {},
            "watchers": data.get("watchers") if isinstance(data.get("watchers"), dict) else {},
            "actions": data.get("actions") if isinstance(data.get("actions"), dict) else {},
        }
    except Exception:
        return _default_state()


def _save_state_unlocked(state: Dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def load_presets() -> List[Dict[str, Any]]:
    """Loads tracked default connector templates plus optional user overrides from `backend/data/account_presets.json`."""
    merged: Dict[str, Dict[str, Any]] = {}
    for path in (DEFAULT_PRESETS_FILE, USER_PRESETS_FILE):
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            presets = raw.get("presets") if isinstance(raw, dict) else raw
            if isinstance(presets, list):
                for p in presets:
                    if isinstance(p, dict) and p.get("id"):
                        merged[str(p["id"])] = dict(p)
        except Exception:
            pass
    return list(merged.values())


def _public_account_view(acct: Dict[str, Any]) -> Dict[str, Any]:
    """Never leaks raw tokens or passwords; reports only `secret_configured` boolean."""
    aid = acct["id"]
    ctype = acct.get("connector_type", "")
    has_secret = False
    if ctype == "api_token":
        has_secret = bool(_vault_get(_secret_key(aid, "token")))
    elif ctype == "imap_smtp":
        has_secret = bool(_vault_get(_secret_key(aid, "password")))
    view = dict(acct)
    view["secret_configured"] = has_secret
    return view


def list_accounts() -> List[Dict[str, Any]]:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        return [_public_account_view(a) for a in state["accounts"].values()]


def upsert_account(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Creates or updates any universal connector account (zero vendor hardcoding).
    Optional `secret` (API token or email app password) is stored encrypted in `credential_vault`.
    """
    ctype = str(payload.get("connector_type") or "").strip().lower()
    if ctype not in VALID_CONNECTOR_TYPES:
        raise ValueError(f"connector_type must be one of {VALID_CONNECTOR_TYPES}.")

    label = str(payload.get("label") or "").strip()
    if not label:
        raise ValueError("Account label is required.")

    raw_id = str(payload.get("id") or label)
    account_id = _normalize_id(raw_id, fallback_prefix="acct")
    now = time.time()

    secret_val = payload.get("secret")
    secret_str = str(secret_val).strip() if secret_val is not None else ""

    with _STATE_LOCK:
        state = _load_state_unlocked()
        existing = state["accounts"].get(account_id, {})
        record: Dict[str, Any] = {
            "id": account_id,
            "label": label,
            "preset_id": str(payload.get("preset_id") or existing.get("preset_id") or "custom").strip(),
            "connector_type": ctype,
            "created_at": existing.get("created_at", now),
            "updated_at": now,
            "last_verified_at": existing.get("last_verified_at"),
            "last_identity": existing.get("last_identity"),
            "last_error": existing.get("last_error"),
        }

        if ctype == "api_token":
            base_url = _validate_url(str(payload.get("base_url") or existing.get("base_url") or ""))
            verify_path = str(payload.get("verify_path") if "verify_path" in payload else existing.get("verify_path") or "").strip()
            default_poll_path = str(
                payload.get("default_poll_path") if "default_poll_path" in payload else existing.get("default_poll_path") or ""
            ).strip()
            auth_header = str(payload.get("auth_header") if "auth_header" in payload else existing.get("auth_header") or "Authorization").strip() or "Authorization"
            auth_scheme = str(payload.get("auth_scheme") if "auth_scheme" in payload else existing.get("auth_scheme", "Bearer")).strip()
            user_field = str(payload.get("user_field") if "user_field" in payload else existing.get("user_field") or "login").strip()
            extra_headers = payload.get("extra_headers") if isinstance(payload.get("extra_headers"), dict) else existing.get("extra_headers", {})
            clean_headers = {str(k).strip(): str(v).strip() for k, v in extra_headers.items() if str(k).strip()}
            record.update({
                "base_url": base_url.rstrip("/"),
                "auth_header": auth_header,
                "auth_scheme": auth_scheme,
                "verify_path": verify_path,
                "default_poll_path": default_poll_path,
                "user_field": user_field,
                "extra_headers": clean_headers,
            })
            if secret_str:
                _vault_set(_secret_key(account_id, "token"), secret_str)

        elif ctype == "imap_smtp":
            email_addr = str(payload.get("email_address") or existing.get("email_address") or "").strip()
            if not _EMAIL_RE.match(email_addr):
                raise ValueError(f"Invalid email address '{email_addr}'.")
            from backend.core.comms_tools import _infer_mail_servers
            inferred = _infer_mail_servers(email_addr)
            record.update({
                "email_address": email_addr,
                "imap_host": str(payload.get("imap_host") or existing.get("imap_host") or inferred["imap_host"]).strip(),
                "imap_port": int(payload.get("imap_port") or existing.get("imap_port") or inferred["imap_port"] or 993),
                "smtp_host": str(payload.get("smtp_host") or existing.get("smtp_host") or inferred["smtp_host"]).strip(),
                "smtp_port": int(payload.get("smtp_port") or existing.get("smtp_port") or inferred["smtp_port"] or 465),
            })
            if secret_str:
                _vault_set(_secret_key(account_id, "password"), secret_str)

        elif ctype == "mcp":
            command = str(payload.get("command") if "command" in payload else existing.get("command") or "").strip()
            args_raw = payload.get("args") if "args" in payload else existing.get("args") or []
            args = [str(a) for a in args_raw] if isinstance(args_raw, list) else []
            server_url = _validate_url(
                str(payload.get("server_url") if "server_url" in payload else existing.get("server_url") or ""),
                allow_empty=True,
            )
            if not command and not server_url:
                raise ValueError("MCP connector requires either `command` or `server_url`.")
            record.update({"command": command, "args": args, "server_url": server_url})

        elif ctype == "browser_session":
            login_url = _validate_url(str(payload.get("login_url") or existing.get("login_url") or ""))
            parsed = urllib.parse.urlparse(login_url)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            record.update({
                "login_url": login_url,
                "origin": str(payload.get("origin") or origin).strip(),
                "profile_key": existing.get("profile_key") or f"profile_{account_id}",
            })

        state["accounts"][account_id] = record
        _save_state_unlocked(state)
        return _public_account_view(record)


def delete_account(account_id: str) -> bool:
    """Removes an account, wipes its encrypted vault secrets, and disables its watchers."""
    with _STATE_LOCK:
        state = _load_state_unlocked()
        if account_id not in state["accounts"]:
            return False
        del state["accounts"][account_id]
        for slot in ("token", "password"):
            try:
                _vault_delete(_secret_key(account_id, slot))
            except Exception:
                pass
        for w in state["watchers"].values():
            if w.get("account_id") == account_id:
                w["enabled"] = False
        _save_state_unlocked(state)
    _sync_watcher_thread_state()
    return True


def _build_api_headers(acct: Dict[str, Any]) -> Dict[str, str]:
    headers = dict(acct.get("extra_headers") or {})
    headers.setdefault("User-Agent", "Unleash-Agent-AccountHub/1.0")
    token = _vault_get(_secret_key(acct["id"], "token"))
    if token:
        auth_header = str(acct.get("auth_header") or "Authorization").strip()
        scheme = str(acct.get("auth_scheme") or "").strip()
        headers[auth_header] = f"{scheme} {token}".strip() if scheme else token
    return headers


def _join_api_url(base_url: str, path: str) -> str:
    clean_path = (path or "").strip()
    if clean_path.startswith(("http://", "https://")):
        return _validate_url(clean_path)
    base = base_url.rstrip("/")
    if not clean_path:
        return _validate_url(base)
    if not clean_path.startswith("/"):
        clean_path = "/" + clean_path
    return _validate_url(base + clean_path)


def _api_request_json(
    acct: Dict[str, Any],
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 12.0,
) -> Tuple[int, Any]:
    url = _join_api_url(str(acct.get("base_url") or ""), path)
    headers = _build_api_headers(acct)
    data = None
    if payload is not None and method in ("POST", "PUT", "PATCH"):
        data = json.dumps(payload).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw.strip() else {}
            except Exception:
                return resp.status, {"raw_text": raw[:500]}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return exc.code, {"error": f"HTTP {exc.code}: {exc.reason}", "detail": err_body}


def test_account_connection(account_id: str, timeout_sec: float = 10.0) -> Dict[str, Any]:
    """Performs a live non-destructive connection check for any connector type."""
    with _STATE_LOCK:
        state = _load_state_unlocked()
        acct = state["accounts"].get(account_id)
        if not acct:
            return {"status": "error", "error": f"Account '{account_id}' not found."}
        acct_copy = dict(acct)

    ctype = acct_copy.get("connector_type")
    ok = False
    identity: Optional[str] = None
    err: Optional[str] = None

    try:
        if ctype == "api_token":
            verify_path = str(acct_copy.get("verify_path") or "")
            status, body = _api_request_json(acct_copy, "GET", verify_path, timeout_sec=timeout_sec)
            if 200 <= status < 300:
                ok = True
                user_field = str(acct_copy.get("user_field") or "login")
                if isinstance(body, dict):
                    val = body.get(user_field) or body.get("name") or body.get("email") or body.get("username") or body.get("id")
                    identity = str(val)[:80] if val is not None else "ok"
                else:
                    identity = "ok"
            else:
                err = body.get("error") if isinstance(body, dict) else f"HTTP {status}"

        elif ctype == "imap_smtp":
            pwd = _vault_get(_secret_key(account_id, "password"))
            if not pwd:
                err = "App password is not configured."
            else:
                conn = imaplib.IMAP4_SSL(acct_copy["imap_host"], int(acct_copy["imap_port"]))
                try:
                    conn.login(acct_copy["email_address"], pwd)
                    conn.select("INBOX", readonly=True)
                    ok = True
                    identity = acct_copy["email_address"]
                finally:
                    try:
                        conn.logout()
                    except Exception:
                        pass

        elif ctype == "mcp":
            ok = bool(acct_copy.get("command") or acct_copy.get("server_url"))
            identity = acct_copy.get("server_url") or acct_copy.get("command")
            if not ok:
                err = "Missing MCP command or server_url."

        elif ctype == "browser_session":
            ok = bool(acct_copy.get("origin"))
            identity = acct_copy.get("origin")
    except Exception as exc:
        ok = False
        err = _sanitize_untrusted_text(str(exc), max_len=180)

    now = time.time()
    with _STATE_LOCK:
        state = _load_state_unlocked()
        if account_id in state["accounts"]:
            if ok:
                state["accounts"][account_id]["last_verified_at"] = now
                state["accounts"][account_id]["last_identity"] = identity
                state["accounts"][account_id]["last_error"] = None
            else:
                state["accounts"][account_id]["last_error"] = err
            _save_state_unlocked(state)

    return {
        "status": "ok" if ok else "error",
        "account_id": account_id,
        "identity": identity,
        "error": err,
    }


def _decode_mime(val: Optional[str]) -> str:
    if not val:
        return ""
    parts = []
    for chunk, enc in decode_header(val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_item_summary(item: Any) -> Tuple[str, str]:
    """Extracts a stable (item_id, summary_text) from arbitrary REST JSON objects."""
    if isinstance(item, dict):
        subj = item.get("subject")
        if isinstance(subj, dict) and subj.get("title"):
            title = str(subj.get("title"))
        else:
            title = str(item.get("title") or item.get("name") or item.get("summary") or item.get("message") or item.get("text") or "")
        raw_id = str(item.get("id") or item.get("uid") or item.get("url") or title or json.dumps(item, sort_keys=True)[:120])
        item_id = hashlib.sha256(raw_id.encode("utf-8", errors="ignore")).hexdigest()[:16]
        text = title or json.dumps(item, ensure_ascii=False)[:180]
        return item_id, _sanitize_untrusted_text(text)
    txt = _sanitize_untrusted_text(str(item))
    item_id = hashlib.sha256(txt.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return item_id, txt


def _evaluate_watch_rule(rule: Dict[str, Any], acct: Dict[str, Any]) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """Checks one watch rule purely via stdlib HTTP/IMAP (zero browser, zero LLM)."""
    kind = rule.get("kind")
    needle = str(rule.get("contains") or "").strip().lower()
    sender_filter = str(rule.get("sender_filter") or "").strip().lower()
    seen = set(rule.get("last_seen_ids") or [])
    matches: List[Dict[str, str]] = []

    if kind == "http_json":
        if acct.get("connector_type") != "api_token":
            return [], "http_json watcher requires an api_token account."
        endpoint = str(rule.get("endpoint_or_folder") or acct.get("default_poll_path") or "").strip()
        if not endpoint:
            return [], "Watcher endpoint path is empty."
        status, body = _api_request_json(acct, "GET", endpoint, timeout_sec=10.0)
        if not (200 <= status < 300):
            return [], body.get("error") if isinstance(body, dict) else f"HTTP {status}"
        items = body if isinstance(body, list) else (
            body.get("items") or body.get("results") or body.get("data") or [body]
            if isinstance(body, dict) else []
        )
        for item in items[:25]:
            item_id, summary = _extract_item_summary(item)
            if item_id in seen:
                continue
            raw_haystack = json.dumps(item, ensure_ascii=False).lower()
            if needle and needle not in raw_haystack:
                continue
            if sender_filter and sender_filter not in raw_haystack:
                continue
            matches.append({"id": item_id, "summary": summary})
        return matches, None

    if kind == "imap_search":
        if acct.get("connector_type") != "imap_smtp":
            return [], "imap_search watcher requires an imap_smtp account."
        pwd = _vault_get(_secret_key(acct["id"], "password"))
        if not pwd:
            return [], "App password not configured."
        folder = str(rule.get("endpoint_or_folder") or "INBOX").strip() or "INBOX"
        conn = imaplib.IMAP4_SSL(acct["imap_host"], int(acct["imap_port"]))
        try:
            conn.login(acct["email_address"], pwd)
            conn.select(folder, readonly=True)
            typ, data = conn.search(None, "UNSEEN")
            if typ != "OK" or not data or not data[0]:
                return [], None
            msg_ids = data[0].split()[-15:]
            for mid in reversed(msg_ids):
                mid_str = mid.decode("ascii", errors="ignore")
                item_id = f"imap-{mid_str}"
                if item_id in seen:
                    continue
                ftyp, fdata = conn.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                if ftyp != "OK" or not fdata or not fdata[0]:
                    continue
                raw_hdr = fdata[0][1].decode("utf-8", errors="replace") if isinstance(fdata[0], tuple) else ""
                from_line = ""
                subj_line = ""
                for line in raw_hdr.splitlines():
                    low = line.lower()
                    if low.startswith("from:"):
                        from_line = _decode_mime(line[5:].strip())
                    elif low.startswith("subject:"):
                        subj_line = _decode_mime(line[8:].strip())
                if sender_filter and sender_filter not in from_line.lower():
                    continue
                if needle and needle not in f"{from_line} {subj_line}".lower():
                    continue
                summary = _sanitize_untrusted_text(f"{from_line} — {subj_line}".strip(" —"))
                matches.append({"id": item_id, "summary": summary})
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        return matches, None

    return [], f"Unsupported watcher kind '{kind}'."


def list_watchers() -> Dict[str, Any]:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        rules = list(state["watchers"].values())
    active_count = sum(1 for r in rules if r.get("enabled"))
    thread_alive = bool(_WATCH_THREAD is not None and _WATCH_THREAD.is_alive())
    return {
        "watchers": rules,
        "active_count": active_count,
        "background_thread_running": thread_alive,
    }


def upsert_watcher(payload: Dict[str, Any]) -> Dict[str, Any]:
    account_id = str(payload.get("account_id") or "").strip()
    label = str(payload.get("label") or "").strip()
    if not account_id or not label:
        raise ValueError("account_id and label are required.")

    with _STATE_LOCK:
        state = _load_state_unlocked()
        acct = state["accounts"].get(account_id)
        if not acct:
            raise ValueError(f"Account '{account_id}' not found.")

        kind = str(payload.get("kind") or ("imap_search" if acct["connector_type"] == "imap_smtp" else "http_json")).strip().lower()
        if kind not in VALID_WATCH_KINDS:
            raise ValueError(f"Watcher kind must be one of {VALID_WATCH_KINDS}.")

        interval = max(MIN_POLL_INTERVAL_SEC, int(payload.get("interval_sec") or DEFAULT_POLL_INTERVAL_SEC))
        watch_id = _normalize_id(str(payload.get("id") or f"{account_id}-{label}"), fallback_prefix="watch")
        existing = state["watchers"].get(watch_id, {})
        now = time.time()
        record: Dict[str, Any] = {
            "id": watch_id,
            "account_id": account_id,
            "label": label,
            "kind": kind,
            "endpoint_or_folder": str(
                payload.get("endpoint_or_folder")
                or existing.get("endpoint_or_folder")
                or ("INBOX" if kind == "imap_search" else acct.get("default_poll_path") or "")
            ).strip(),
            "contains": str(payload.get("contains") if "contains" in payload else existing.get("contains") or "").strip(),
            "sender_filter": str(payload.get("sender_filter") if "sender_filter" in payload else existing.get("sender_filter") or "").strip(),
            "interval_sec": interval,
            "one_shot": bool(payload.get("one_shot", existing.get("one_shot", True))),
            "enabled": bool(payload.get("enabled", True)),
            "created_at": existing.get("created_at", now),
            "last_checked_at": existing.get("last_checked_at"),
            "last_matched_at": existing.get("last_matched_at"),
            "last_match_summary": existing.get("last_match_summary"),
            "last_error": existing.get("last_error"),
            "last_seen_ids": existing.get("last_seen_ids") or [],
        }
        state["watchers"][watch_id] = record
        _save_state_unlocked(state)

    _sync_watcher_thread_state()
    return dict(record)


def update_watcher_enabled(watch_id: str, enabled: bool) -> Optional[Dict[str, Any]]:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        rule = state["watchers"].get(watch_id)
        if not rule:
            return None
        rule["enabled"] = bool(enabled)
        _save_state_unlocked(state)
        out = dict(rule)
    _sync_watcher_thread_state()
    return out


def delete_watcher(watch_id: str) -> bool:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        if watch_id not in state["watchers"]:
            return False
        del state["watchers"][watch_id]
        _save_state_unlocked(state)
    _sync_watcher_thread_state()
    return True


def run_watcher_check(watch_id: str) -> Dict[str, Any]:
    """Executes a single on-demand check for `watch_id` and auto-stops if `one_shot` matches."""
    with _STATE_LOCK:
        state = _load_state_unlocked()
        rule = state["watchers"].get(watch_id)
        if not rule:
            return {"status": "error", "error": f"Watcher '{watch_id}' not found."}
        acct = state["accounts"].get(rule["account_id"])
        if not acct:
            return {"status": "error", "error": f"Account '{rule['account_id']}' not found."}
        rule_copy = dict(rule)
        acct_copy = dict(acct)

    try:
        matches, err = _evaluate_watch_rule(rule_copy, acct_copy)
    except Exception as exc:
        matches, err = [], _sanitize_untrusted_text(str(exc), max_len=180)

    now = time.time()
    notify_payload: Optional[Dict[str, Any]] = None
    with _STATE_LOCK:
        state = _load_state_unlocked()
        cur = state["watchers"].get(watch_id)
        if cur:
            cur["last_checked_at"] = now
            cur["last_error"] = err
            if matches:
                seen = list(cur.get("last_seen_ids") or [])
                for m in matches:
                    if m["id"] not in seen:
                        seen.append(m["id"])
                cur["last_seen_ids"] = seen[-100:]
                cur["last_matched_at"] = now
                cur["last_match_summary"] = matches[0]["summary"]
                if cur.get("one_shot", True):
                    cur["enabled"] = False
                notify_payload = {
                    "rule_id": watch_id,
                    "label": cur["label"],
                    "account_id": cur["account_id"],
                    "summary": matches[0]["summary"],
                    "matches": matches,
                    "auto_stopped": bool(cur.get("one_shot", True)),
                }
            _save_state_unlocked(state)

    if notify_payload is not None and _NOTIFY_HOOK is not None:
        try:
            _NOTIFY_HOOK(notify_payload)
        except Exception:
            pass

    _sync_watcher_thread_state()
    return {
        "status": "error" if err else "ok",
        "watch_id": watch_id,
        "matched": bool(matches),
        "matches": matches,
        "error": err,
    }


def _watcher_loop() -> None:
    """Sleeps until the next enabled watch rule is due; exits immediately when 0 rules are enabled."""
    while not _WATCH_STOP_EVENT.is_set():
        now = time.time()
        due_ids: List[str] = []
        next_wait: Optional[float] = None
        with _STATE_LOCK:
            state = _load_state_unlocked()
            enabled_rules = [r for r in state["watchers"].values() if r.get("enabled")]
            if not enabled_rules:
                # Zero active rules -> shut thread down cleanly (0% CPU, 0 RAM waste)
                return
            for r in enabled_rules:
                interval = max(MIN_POLL_INTERVAL_SEC, int(r.get("interval_sec") or DEFAULT_POLL_INTERVAL_SEC))
                last = float(r.get("last_checked_at") or 0.0)
                remaining = (last + interval) - now
                if remaining <= 0:
                    due_ids.append(r["id"])
                elif next_wait is None or remaining < next_wait:
                    next_wait = remaining

        for wid in due_ids:
            if _WATCH_STOP_EVENT.is_set():
                return
            run_watcher_check(wid)

        if due_ids:
            continue
        _WATCH_WAKE_EVENT.clear()
        _WATCH_WAKE_EVENT.wait(timeout=max(1.0, min(next_wait or 60.0, 300.0)))


def _sync_watcher_thread_state() -> None:
    """Starts the lazy watcher thread ONLY when >= 1 rule is enabled; wakes/stops it otherwise."""
    global _WATCH_THREAD
    with _STATE_LOCK:
        state = _load_state_unlocked()
        has_enabled = any(r.get("enabled") for r in state["watchers"].values())

    with _WATCH_THREAD_LOCK:
        if has_enabled:
            if _WATCH_THREAD is None or not _WATCH_THREAD.is_alive():
                _WATCH_STOP_EVENT.clear()
                _WATCH_WAKE_EVENT.clear()
                _WATCH_THREAD = threading.Thread(target=_watcher_loop, name="UnleashAccountWatcher", daemon=True)
                _WATCH_THREAD.start()
            else:
                _WATCH_WAKE_EVENT.set()
        else:
            _WATCH_WAKE_EVENT.set()


def resume_enabled_watchers() -> int:
    """Starts the lazy watcher thread on server boot ONLY if >= 1 persisted rule is enabled."""
    with _STATE_LOCK:
        state = _load_state_unlocked()
        count = sum(1 for r in state["watchers"].values() if r.get("enabled"))
    if count > 0:
        _sync_watcher_thread_state()
    return count


def emit_default_watcher_notification(payload: Dict[str, Any]) -> None:
    """
    Delivers a matched watcher event to Studio's live SSE stream AND paired Mobile PWA push
    without crashing if either subsystem is unavailable.
    """
    label = str(payload.get("label") or "Account Watcher")
    summary = str(payload.get("summary") or "New matching event detected.")
    account_id = str(payload.get("account_id") or "")
    rule_id = str(payload.get("rule_id") or "")
    auto_stopped = bool(payload.get("auto_stopped", False))

    try:
        from backend.core.background_jobs import _publish_job_event
        _publish_job_event({
            "type": "account_watcher_match",
            "id": rule_id,
            "account_id": account_id,
            "label": label,
            "summary": summary,
            "status": "completed" if auto_stopped else "matched",
            "auto_stopped": auto_stopped,
        })
    except Exception:
        pass

    try:
        from backend.api import mobile_router
        mobile_router.enqueue_mobile_event(
            kind="message",
            title=f"Watch match: {label}",
            body=summary,
            priority="normal",
            send_push=True,
            alert_key=f"watch:{rule_id}",
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Approval-Gated Write Actions (never executes without explicit Approve!)
# ---------------------------------------------------------------------------

def list_actions() -> List[Dict[str, Any]]:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        items = list(state["actions"].values())
        items.sort(key=lambda x: float(x.get("created_at") or 0.0), reverse=True)
        return items


def queue_write_action(
    *,
    account_id: str,
    summary: str,
    method: str = "POST",
    path: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Queues an approval-gated write action (`status="pending_approval"`). NEVER executes on queue."""
    meth = str(method or "POST").upper().strip()
    if meth not in VALID_HTTP_METHODS:
        raise ValueError(f"Unsupported HTTP method '{meth}'.")
    clean_summary = _sanitize_untrusted_text(summary, max_len=240)
    if not clean_summary:
        raise ValueError("Action summary is required.")

    with _STATE_LOCK:
        state = _load_state_unlocked()
        acct = state["accounts"].get(account_id)
        if not acct:
            raise ValueError(f"Account '{account_id}' not found.")
        if acct.get("connector_type") != "api_token":
            raise ValueError(f"Queued REST actions require an api_token account (got '{acct.get('connector_type')}').")
        # Validate target URL eagerly so unsafe destinations can't even be queued
        _join_api_url(str(acct.get("base_url") or ""), path)
        action_id = f"act-{uuid.uuid4().hex[:8]}"
        record = {
            "id": action_id,
            "account_id": account_id,
            "summary": clean_summary,
            "method": meth,
            "path": str(path or "").strip(),
            "payload": payload if isinstance(payload, dict) else {},
            "status": "pending_approval",
            "created_at": time.time(),
            "resolved_at": None,
            "result_status": None,
            "result_summary": None,
        }
        state["actions"][action_id] = record
        _save_state_unlocked(state)
        return dict(record)


def approve_action(action_id: str) -> Dict[str, Any]:
    """Executes a previously queued `pending_approval` action after explicit user approval."""
    with _STATE_LOCK:
        state = _load_state_unlocked()
        act = state["actions"].get(action_id)
        if not act:
            return {"status": "error", "error": f"Action '{action_id}' not found."}
        if act.get("status") != "pending_approval":
            return {"status": "error", "error": f"Action '{action_id}' is already '{act.get('status')}'."}
        acct = state["accounts"].get(act["account_id"])
        if not acct:
            return {"status": "error", "error": f"Account '{act['account_id']}' no longer exists."}
        act_copy = dict(act)
        acct_copy = dict(acct)

    status_code, body = _api_request_json(
        acct_copy,
        act_copy["method"],
        act_copy["path"],
        payload=act_copy.get("payload") if act_copy["method"] in ("POST", "PUT", "PATCH") else None,
    )
    ok = 200 <= status_code < 300
    summary = _sanitize_untrusted_text(
        f"HTTP {status_code}: {body.get('error') or json.dumps(body, ensure_ascii=False)}"
        if isinstance(body, dict) else f"HTTP {status_code}",
        max_len=240,
    )

    with _STATE_LOCK:
        state = _load_state_unlocked()
        if action_id in state["actions"]:
            state["actions"][action_id]["status"] = "executed" if ok else "failed"
            state["actions"][action_id]["resolved_at"] = time.time()
            state["actions"][action_id]["result_status"] = status_code
            state["actions"][action_id]["result_summary"] = summary
            _save_state_unlocked(state)
            return {"status": "ok" if ok else "error", "action": dict(state["actions"][action_id])}

    return {"status": "ok" if ok else "error", "result_status": status_code, "result_summary": summary}


def reject_action(action_id: str) -> Dict[str, Any]:
    with _STATE_LOCK:
        state = _load_state_unlocked()
        act = state["actions"].get(action_id)
        if not act:
            return {"status": "error", "error": f"Action '{action_id}' not found."}
        if act.get("status") != "pending_approval":
            return {"status": "error", "error": f"Action '{action_id}' is already '{act.get('status')}'."}
        act["status"] = "rejected"
        act["resolved_at"] = time.time()
        _save_state_unlocked(state)
        return {"status": "ok", "action": dict(act)}


def open_browser_login_window(account_id: str) -> Dict[str, Any]:
    """
    Launches a visible Playwright Chromium window with a dedicated persistent profile
    so the user can sign in once manually for a `browser_session` connector.
    Passwords are NEVER requested, stored, or exposed to any LLM.
    """
    import importlib.util

    with _STATE_LOCK:
        state = _load_state_unlocked()
        acct = state["accounts"].get(account_id)
        if not acct:
            return {"status": "error", "error": f"Account '{account_id}' not found."}
        if acct.get("connector_type") != "browser_session":
            return {"status": "error", "error": "Open Login Window is only for browser_session accounts."}
        login_url = _validate_url(str(acct.get("login_url") or acct.get("origin") or ""))
        profile_key = str(acct.get("profile_key") or f"profile_{account_id}")
        # Keep profile strictly inside DATA_DIR/browser_profiles
        safe_key = _normalize_id(profile_key, fallback_prefix="profile")
        profile_dir = DATA_DIR / "browser_profiles" / safe_key

    if importlib.util.find_spec("playwright") is None:
        from backend.core.runtime_diagnostics import record_diagnostic
        record_diagnostic(
            "Playwright Browser Engine",
            "blocked",
            "Playwright is not installed when opening Browser Login window.",
            fallback="Browser session login aborted.",
            fix_hint="pip install playwright && playwright install chromium",
        )
        return {
            "status": "error",
            "error": "Playwright is not installed. Run `pip install playwright && playwright install chromium`.",
        }

    profile_dir.mkdir(parents=True, exist_ok=True)

    def _launch() -> None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(user_data_dir=str(profile_dir), headless=False)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
                # Keep browser alive until user closes the window
                ctx.wait_for_event("close", timeout=0)
        except Exception:
            pass

    threading.Thread(target=_launch, name=f"UnleashLogin-{account_id}", daemon=True).start()
    return {
        "status": "ok",
        "account_id": account_id,
        "login_url": login_url,
        "profile_dir": str(profile_dir),
        "message": "Opened visible login window. Sign in manually and close the window when done.",
    }

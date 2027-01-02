"""
Strictly localhost-only FastAPI router for Unleash-Agent Connected Accounts Hub.

Security:
- Every endpoint blocks remote and reverse-proxied callers (matching `images_router.py`).
- Raw API tokens and email app passwords are NEVER returned by any endpoint.
- Mutating account write actions are queued as `pending_approval` and execute ONLY on
  explicit `POST /api/accounts/actions/{action_id}/approve`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.core import account_hub
from backend.core import event_collector
from backend.core import os_notification_listener

router = APIRouter(prefix="/api/accounts", tags=["Connected Accounts"])


def _require_strict_localhost(request: Request) -> None:
    try:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="Connected Accounts is strictly localhost-only.")
        if (
            request.headers.get("X-Forwarded-For")
            or request.headers.get("Tailscale-User-Login")
            or request.headers.get("Tailscale-Headers-Info")
        ):
            raise HTTPException(status_code=403, detail="Proxied access to Connected Accounts is blocked.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail="Access denied.")


class UpsertAccountRequest(BaseModel):
    id: Optional[str] = None
    label: str
    preset_id: Optional[str] = None
    connector_type: str
    secret: Optional[str] = None
    # api_token fields
    base_url: Optional[str] = None
    auth_header: Optional[str] = None
    auth_scheme: Optional[str] = None
    verify_path: Optional[str] = None
    default_poll_path: Optional[str] = None
    user_field: Optional[str] = None
    extra_headers: Optional[Dict[str, str]] = None
    # imap_smtp fields
    email_address: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    # mcp fields
    command: Optional[str] = None
    args: Optional[List[str]] = None
    server_url: Optional[str] = None
    # browser_session fields
    login_url: Optional[str] = None
    origin: Optional[str] = None


class CreateWatcherRequest(BaseModel):
    id: Optional[str] = None
    account_id: str
    label: str
    kind: Optional[str] = None
    endpoint_or_folder: Optional[str] = None
    contains: Optional[str] = ""
    sender_filter: Optional[str] = ""
    interval_sec: Optional[int] = 900
    one_shot: bool = True
    enabled: bool = True


class ToggleWatcherRequest(BaseModel):
    enabled: bool


class QueueActionRequest(BaseModel):
    account_id: str
    summary: str
    method: str = "POST"
    path: str = ""
    payload: Optional[Dict[str, Any]] = None


class TriageConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    skip_bulk_headers: Optional[bool] = None
    poll_interval_sec: Optional[int] = None
    poll_path: Optional[str] = None
    items_path: Optional[str] = None
    imap_idle: Optional[bool] = None
    muted_senders: Optional[List[str]] = None
    webhook_secret: Optional[str] = None


class MuteSenderRequest(BaseModel):
    sender: str


class OsNotificationsConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    ignored_apps: Optional[List[str]] = None
    poll_interval_sec: Optional[float] = None


@router.get("/presets")
def get_presets(request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return {"presets": account_hub.load_presets()}


@router.get("/")
def get_accounts(request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return {"accounts": account_hub.list_accounts()}


@router.post("/")
def save_account(request: Request, req: UpsertAccountRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        acct = account_hub.upsert_account(req.model_dump(exclude_none=True))
        return {"status": "ok", "account": acct}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/{account_id}")
def remove_account(request: Request, account_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    deleted = account_hub.delete_account(account_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Account '{account_id}' not found.")
    return {"status": "ok", "deleted": account_id}


@router.post("/{account_id}/test")
def test_account(request: Request, account_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return account_hub.test_account_connection(account_id)


@router.get("/watchers")
def get_watchers(request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return account_hub.list_watchers()


@router.post("/watchers")
def add_watcher(request: Request, req: CreateWatcherRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        watcher = account_hub.upsert_watcher(req.model_dump(exclude_none=True))
        return {"status": "ok", "watcher": watcher}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.patch("/watchers/{watch_id}")
def toggle_watcher(request: Request, watch_id: str, req: ToggleWatcherRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    watcher = account_hub.update_watcher_enabled(watch_id, req.enabled)
    if not watcher:
        raise HTTPException(status_code=404, detail=f"Watcher '{watch_id}' not found.")
    return {"status": "ok", "watcher": watcher}


@router.delete("/watchers/{watch_id}")
def remove_watcher(request: Request, watch_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    deleted = account_hub.delete_watcher(watch_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Watcher '{watch_id}' not found.")
    return {"status": "ok", "deleted": watch_id}


@router.post("/watchers/{watch_id}/check-now")
def check_watcher_now(request: Request, watch_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return account_hub.run_watcher_check(watch_id)


@router.get("/actions")
def get_actions(request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return {"actions": account_hub.list_actions()}


@router.post("/actions")
def create_action(request: Request, req: QueueActionRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        act = account_hub.queue_write_action(
            account_id=req.account_id,
            summary=req.summary,
            method=req.method,
            path=req.path,
            payload=req.payload,
        )
        return {"status": "ok", "action": act}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/actions/{action_id}/approve")
def approve_pending_action(request: Request, action_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    res = account_hub.approve_action(action_id)
    if res.get("status") != "ok":
        return res
    return res


@router.post("/actions/{action_id}/reject")
def reject_pending_action(request: Request, action_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    res = account_hub.reject_action(action_id)
    if res.get("status") != "ok":
        raise HTTPException(status_code=400, detail=res.get("error", "Cannot reject action."))
    return res


@router.get("/events")
def get_triaged_events(request: Request, priority: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return {"events": event_collector.list_triaged_events(priority=priority, limit=limit)}


@router.post("/{account_id}/triage")
def update_account_triage(request: Request, account_id: str, req: TriageConfigRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        acct = event_collector.configure_account_triage(account_id, req.model_dump(exclude_none=True))
        return {"status": "ok", "account": acct}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{account_id}/mute")
def mute_account_sender(request: Request, account_id: str, req: MuteSenderRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    try:
        return event_collector.mute_sender(account_id, req.sender)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{account_id}/poll-now")
def poll_account_now(request: Request, account_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return event_collector.poll_api_account_once(account_id)


@router.post("/webhook/{account_id}")
async def receive_signed_webhook(account_id: str, request: Request) -> Dict[str, Any]:
    """External webhook receiver strictly authenticated via HMAC-SHA256 signature."""
    raw_body = await request.body()
    sig = (
        request.headers.get("X-Hub-Signature-256")
        or request.headers.get("X-Unleash-Signature-256")
        or request.headers.get("X-Signature-256")
        or ""
    )
    status_code, resp = event_collector.ingest_signed_webhook(account_id, raw_body, sig)
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=resp.get("error", "Webhook rejected."))
    return resp


@router.get("/os-notifications")
def get_os_notifications(request: Request) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return os_notification_listener.get_os_notification_status()


@router.post("/os-notifications")
def update_os_notifications(request: Request, req: OsNotificationsConfigRequest) -> Dict[str, Any]:
    _require_strict_localhost(request)
    return os_notification_listener.configure_os_notifications(req.model_dump(exclude_none=True))


@router.post("/{account_id}/open-login")
def open_account_login(request: Request, account_id: str) -> Dict[str, Any]:
    _require_strict_localhost(request)
    res = account_hub.open_browser_login_window(account_id)
    if res.get("status") != "ok":
        raise HTTPException(status_code=400, detail=res.get("error", "Cannot open login window."))
    return res

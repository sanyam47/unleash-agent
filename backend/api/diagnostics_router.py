"""
Strictly localhost-only FastAPI router for Runtime Diagnostics & Fallbacks Log.

Security:
- Blocks remote and reverse-proxied callers (matching `accounts_router.py`).
- Returns only local readiness checks, fallback events, and install hints (no secrets).
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request

from backend.core import runtime_diagnostics

router = APIRouter(prefix="/api/system/diagnostics", tags=["System Diagnostics"])


def _require_strict_localhost(request: Request) -> None:
    try:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="System Diagnostics is strictly localhost-only.")
        if (
            request.headers.get("X-Forwarded-For")
            or request.headers.get("Tailscale-User-Login")
            or request.headers.get("Tailscale-Headers-Info")
        ):
            raise HTTPException(status_code=403, detail="Proxied access to System Diagnostics is blocked.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=403, detail="Access denied.")


@router.get("")
@router.get("/")
def get_system_diagnostics(
    request: Request,
    probe: bool = Query(default=True, description="Run on-demand readiness probes (0% background polling)."),
    limit: int = Query(default=100, ge=1, le=200),
):
    _require_strict_localhost(request)
    events = runtime_diagnostics.list_diagnostics(limit=limit)
    readiness = runtime_diagnostics.probe_system_readiness() if probe else []
    summary = runtime_diagnostics.summarize_diagnostics(readiness, events)
    return {
        "readiness": readiness,
        "events": events,
        "summary": summary,
    }


@router.delete("")
@router.delete("/")
def clear_system_diagnostics(request: Request):
    _require_strict_localhost(request)
    removed = runtime_diagnostics.clear_diagnostics()
    return {"status": "ok", "removed": removed}

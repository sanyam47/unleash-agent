"""
REST API for querying replayable RunTracer observability logs, active PTY sessions,
live eval scorecards, and aggregated harness metrics.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query

from backend.core.run_tracer import get_run_trace, get_traces_summary, list_runs


router = APIRouter(prefix="/api/traces", tags=["traces"])
_EVALS_DIR = Path(__file__).resolve().parent.parent / "data" / "evals"


@router.get("/runs")
def api_list_trace_runs(
    limit: int = Query(default=50, ge=1, le=500),
    tier: Optional[str] = Query(default=None),
    model: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
):
    """Returns paginated recent harness execution runs."""
    runs = list_runs(limit=limit, tier=tier, model=model, status=status)
    return {"status": "success", "count": len(runs), "runs": runs}


@router.get("/runs/{run_id}")
def api_get_trace_run(run_id: str):
    """Returns full replayable event timeline and unified file diffs for a single run."""
    data = get_run_trace(run_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Trace run '{run_id}' not found.")
    return {"status": "success", **data}


@router.get("/summary")
def api_get_traces_summary(days: int = Query(default=7, ge=1, le=365)):
    """Returns aggregated completion rates, step counts, latencies, and error metrics per tier & model."""
    return {"status": "success", **get_traces_summary(days=days)}


@router.get("/pty")
def api_list_pty_sessions(project_name: Optional[str] = Query(default=None)):
    """Lists active and buffered persistent PTY sessions managed by PTYSessionManager."""
    from backend.core.pty_manager import get_pty_manager
    sessions = get_pty_manager().list_sessions(project_name=project_name)
    return {"status": "success", "count": len(sessions), "sessions": sessions}


@router.post("/pty/{project_name}/{session_id}/kill")
def api_kill_pty_session(project_name: str, session_id: str):
    """Terminates a running persistent PTY session and its child process tree."""
    from backend.core.pty_manager import get_pty_manager
    res = get_pty_manager().kill_session(project_name=project_name, session_id=session_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error") or "PTY session not found.")
    return res


@router.get("/evals")
def api_list_eval_reports(limit: int = Query(default=20, ge=1, le=100)):
    """Lists recent saved evaluation scorecards from backend/data/evals."""
    reports: List[Dict[str, Any]] = []
    if _EVALS_DIR.exists():
        files = sorted(_EVALS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for f in files[:limit]:
            try:
                data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict):
                    reports.append(
                        {
                            "file": f.name,
                            "model": data.get("model"),
                            "timestamp": data.get("timestamp") or f.stat().st_mtime,
                            "summary": data.get("summary") or {},
                        }
                    )
            except Exception:
                continue
    return {"status": "success", "count": len(reports), "reports": reports}

"""
REST API for querying replayable RunTracer observability logs and aggregated harness metrics.
"""

from fastapi import APIRouter, HTTPException, Query
from typing import Optional

from backend.core.run_tracer import get_run_trace, get_traces_summary, list_runs


router = APIRouter(prefix="/api/traces", tags=["traces"])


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

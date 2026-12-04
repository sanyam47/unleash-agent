"""
REST & WebSocket API for querying replayable RunTracer observability logs,
interactive live PTY terminal sessions, inline file diff accept/rollback actions,
live eval scorecards, and aggregated harness metrics.
"""

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from backend.core.run_tracer import get_run_trace, get_traces_summary, list_runs


router = APIRouter(prefix="/api/traces", tags=["traces"])
_EVALS_DIR = Path(__file__).resolve().parent.parent / "data" / "evals"


class PtyStartRequest(BaseModel):
    project_name: str = "default"
    session_id: Optional[str] = "ui_shell"
    command: Optional[str] = None


class PtyInputRequest(BaseModel):
    text: str
    append_newline: bool = True
    wait_ms: int = 250


class DiffActionRequest(BaseModel):
    project_name: str
    run_id: str
    file_path: str
    action: str  # "accept" | "reject" | "rollback"
    before_content: Optional[str] = None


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


@router.post("/pty/start")
def api_start_pty_session(req: PtyStartRequest):
    """Starts or attaches a persistent interactive PTY session inside the project's sandboxed workspace."""
    from backend.core.agent_tools import get_project_dir, sanitize_project_name
    from backend.core.pty_manager import get_pty_manager

    clean_proj = sanitize_project_name(req.project_name or "default")
    sid = str(req.session_id or "ui_shell").strip() or "ui_shell"
    pdir = get_project_dir(clean_proj)
    mgr = get_pty_manager()
    sess = mgr.get_or_create(
        project_name=clean_proj,
        session_id=sid,
        cwd=str(pdir),
        workspace_root=str(pdir),
        allow_host_escape=False,
    )
    if req.command and req.command.strip():
        res = sess.start_background(req.command.strip(), cwd=str(pdir))
        return {"status": res.get("status", "running"), "project_name": clean_proj, **res}

    sess.ensure_started()
    snap = sess.read_output(tail_lines=80)
    return {
        "status": "success",
        "project_name": clean_proj,
        "session_id": sid,
        "pid": sess.pid,
        "alive": sess.is_alive(),
        "cwd": sess.cwd,
        "isolation": sess.isolation_engine,
        "next_offset": snap.get("next_offset", 0),
        "output": snap.get("output", ""),
    }


@router.get("/pty/{project_name}/{session_id}/output")
def api_read_pty_output(
    project_name: str,
    session_id: str,
    since_offset: Optional[int] = Query(default=None),
    tail_lines: int = Query(default=120, ge=1, le=2000),
):
    from backend.core.pty_manager import get_pty_manager
    res = get_pty_manager().read_output(project_name, session_id, since_offset=since_offset, tail_lines=tail_lines)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error") or "PTY session not found.")
    return res


@router.post("/pty/{project_name}/{session_id}/input")
def api_send_pty_input(project_name: str, session_id: str, req: PtyInputRequest):
    from backend.core.pty_manager import get_pty_manager, validate_sandboxed_command

    mgr = get_pty_manager()
    sessions = mgr.list_sessions(project_name=project_name)
    match = next((s for s in sessions if s.get("session_id") == session_id), None)
    cwd = match.get("cwd") if match else None
    if req.append_newline and req.text.strip():
        safety = validate_sandboxed_command(req.text.strip(), cwd=cwd, workspace_root=cwd, allow_host_escape=False)
        if not safety.get("allowed"):
            raise HTTPException(status_code=403, detail=safety.get("error") or "Command blocked by sandbox policy.")
    res = mgr.send_input(project_name, session_id, req.text, append_newline=req.append_newline, wait_ms=req.wait_ms)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error") or "PTY send_input failed.")
    return res


@router.post("/pty/{project_name}/{session_id}/kill")
def api_kill_pty_session(project_name: str, session_id: str):
    """Terminates a running persistent PTY session and its child process tree."""
    from backend.core.pty_manager import get_pty_manager
    res = get_pty_manager().kill_session(project_name=project_name, session_id=session_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error") or "PTY session not found.")
    return res


@router.websocket("/ws/pty/{project_name}/{session_id}")
async def ws_pty_terminal(websocket: WebSocket, project_name: str, session_id: str):
    """Full-duplex WebSocket bridge between browser xterm.js and PTYSessionManager."""
    from backend.core.agent_tools import get_project_dir, sanitize_project_name
    from backend.core.pty_manager import get_pty_manager, validate_sandboxed_command

    await websocket.accept()
    clean_proj = sanitize_project_name(project_name or "default")
    sid = str(session_id or "ui_shell").strip() or "ui_shell"
    pdir = get_project_dir(clean_proj)

    mgr = get_pty_manager()
    sess = mgr.get_or_create(
        project_name=clean_proj,
        session_id=sid,
        cwd=str(pdir),
        workspace_root=str(pdir),
        allow_host_escape=False,
    )
    await asyncio.to_thread(sess.ensure_started)

    initial = await asyncio.to_thread(sess.read_output, None, 100)
    offset = int(initial.get("next_offset") or 0)
    await websocket.send_json({
        "type": "ready",
        "project_name": clean_proj,
        "session_id": sid,
        "cwd": sess.cwd,
        "isolation": sess.isolation_engine,
        "alive": sess.is_alive(),
        "offset": offset,
        "data": initial.get("output") or "",
    })

    stop_event = asyncio.Event()

    async def _pump_output():
        nonlocal offset
        try:
            while not stop_event.is_set():
                snap = await asyncio.to_thread(sess.read_output, offset, 200)
                chunk = snap.get("output") or ""
                new_off = int(snap.get("next_offset") or offset)
                if chunk or new_off != offset:
                    offset = new_off
                    await websocket.send_json({
                        "type": "output",
                        "data": chunk,
                        "offset": offset,
                        "alive": bool(snap.get("alive")),
                        "cwd": snap.get("cwd") or sess.cwd,
                    })
                await asyncio.sleep(0.05)
        except Exception:
            stop_event.set()

    pump_task = asyncio.create_task(_pump_output())
    try:
        while True:
            raw = await websocket.receive_text()
            msg_type = "input"
            data_str = raw
            append_nl = False
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    msg_type = str(parsed.get("type") or "input")
                    data_str = str(parsed.get("data") if "data" in parsed else (parsed.get("command") or ""))
                    append_nl = bool(parsed.get("append_newline", msg_type == "command"))
            except Exception:
                pass

            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            if not data_str and not append_nl:
                continue

            if msg_type == "command" or append_nl:
                cmd_clean = data_str.strip()
                if cmd_clean:
                    safety = validate_sandboxed_command(
                        cmd_clean,
                        cwd=sess.cwd,
                        workspace_root=str(pdir),
                        allow_host_escape=False,
                    )
                    if not safety.get("allowed"):
                        await websocket.send_json({
                            "type": "error",
                            "data": f"\r\n\x1b[31m[SANDBOX BLOCK] {safety.get('error', 'Command denied.')}\x1b[0m\r\n",
                        })
                        continue
            await asyncio.to_thread(sess.send_input, data_str, append_nl, 40)
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        pump_task.cancel()
        try:
            await pump_task
        except BaseException:
            pass


@router.post("/diff/action")
def api_diff_action(req: DiffActionRequest):
    """Accepts or rolls back a specific file diff emitted by a traced agent run."""
    from backend.core.agent_tools import get_project_dir, sanitize_project_name
    from backend.core.pty_manager import is_within_workspace

    act = str(req.action or "").strip().lower()
    if act not in ("accept", "reject", "rollback"):
        raise HTTPException(status_code=400, detail="action must be 'accept', 'reject', or 'rollback'.")

    clean_proj = sanitize_project_name(req.project_name or "default")
    pdir = get_project_dir(clean_proj).resolve()
    rel = str(req.file_path or "").replace("\\", "/").lstrip("./")
    if not rel:
        raise HTTPException(status_code=400, detail="Missing file_path.")
    target = (pdir / rel).resolve()
    if not is_within_workspace(target, pdir):
        raise HTTPException(status_code=403, detail="Target path outside project workspace.")

    if act == "accept":
        return {"status": "success", "action": "accepted", "file_path": rel, "project_name": clean_proj}

    # Resolve original before_content from the payload or the stored trace event
    before_txt = req.before_content
    if before_txt is None and req.run_id:
        trace_data = get_run_trace(req.run_id)
        if trace_data:
            for ev in trace_data.get("events") or []:
                if isinstance(ev, dict) and ev.get("event") == "file_diff" and str(ev.get("file_path") or "").replace("\\", "/").lstrip("./") == rel:
                    if "before_content" in ev:
                        before_txt = str(ev.get("before_content") or "")
                        break

    if before_txt is None:
        raise HTTPException(status_code=404, detail=f"Original snapshot content for '{rel}' not found in trace '{req.run_id}'.")

    if before_txt == "" and target.exists():
        # File did not exist prior to the edit; rollback removes it cleanly
        target.unlink()
        return {"status": "success", "action": "rolled_back_deleted", "file_path": rel, "project_name": clean_proj}

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(before_txt, encoding="utf-8")
    return {"status": "success", "action": "rolled_back", "file_path": rel, "project_name": clean_proj}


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
                    summary = data.get("summary") or {}
                    if not summary and "pass_at_1" in data:
                        summary = {
                            "pass_at_1": round(float(data.get("pass_at_1", 0.0) or 0.0) * 100.0, 1),
                            "passed": int(data.get("passed_tasks", 0) or 0),
                            "total": int(data.get("total_tasks", 0) or 0),
                            "avg_steps": data.get("avg_steps"),
                            "avg_time_sec": data.get("avg_elapsed_sec"),
                            "by_category": data.get("by_category") or {},
                        }
                    reports.append(
                        {
                            "file": f.name,
                            "model": data.get("model"),
                            "timestamp": data.get("timestamp") or f.stat().st_mtime,
                            "summary": summary,
                        }
                    )
            except Exception:
                continue
    return {"status": "success", "count": len(reports), "reports": reports}

"""
Lightweight, thread-safe Async Background Job Manager for Unleash-Agent.

Allows long-running builds, tests, dev servers, and scripts to run without blocking
the ReAct loop, with rolling output buffers, clean Windows process hiding
(CREATE_NO_WINDOW), stdin forwarding, and safe cancellation.
"""

from __future__ import annotations

import collections
import os
import queue
import secrets
import subprocess
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional

_MAX_BUFFER_LINES = 400
_MAX_RETAINED_JOBS = 30
_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class _BackgroundJob:
    def __init__(
        self,
        job_id: str,
        command: str,
        cwd: Optional[str],
        proc: subprocess.Popen,
        on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.job_id = job_id
        self.command = command
        self.cwd = cwd or os.getcwd()
        self.proc = proc
        self.started_ts = time.time()
        self.finished_ts: Optional[float] = None
        self.status = "running"  # running | completed | failed | killed
        self.exit_code: Optional[int] = None
        self.lines: Deque[str] = collections.deque(maxlen=_MAX_BUFFER_LINES)
        self._lock = threading.Lock()
        self._on_complete = on_complete
        self._reader = threading.Thread(
            target=self._drain_output,
            daemon=True,
            name=f"BgJob-{job_id}",
        )
        self._reader.start()

    def _drain_output(self) -> None:
        try:
            stream = self.proc.stdout
            if stream is not None:
                for raw in iter(stream.readline, ""):
                    if not raw:
                        break
                    with self._lock:
                        self.lines.append(raw.rstrip("\r\n"))
        except Exception:
            pass
        finally:
            try:
                rc = self.proc.wait(timeout=5.0)
            except Exception:
                rc = self.proc.poll()
            with self._lock:
                self.exit_code = rc
                self.finished_ts = time.time()
                if self.status == "running":
                    self.status = "completed" if rc == 0 else "failed"
            snap = self.snapshot(tail_lines=20)
            _publish_job_event(snap)
            if self._on_complete is not None:
                try:
                    self._on_complete(snap)
                except Exception:
                    pass

    def snapshot(self, tail_lines: int = 40) -> Dict[str, Any]:
        with self._lock:
            now = self.finished_ts if self.finished_ts is not None else time.time()
            n = max(1, min(_MAX_BUFFER_LINES, int(tail_lines or 40)))
            tail = list(self.lines)[-n:]
            return {
                "job_id": self.job_id,
                "command": self.command,
                "cwd": self.cwd,
                "pid": self.proc.pid,
                "status": self.status,
                "exit_code": self.exit_code,
                "duration_sec": round(max(0.0, now - self.started_ts), 2),
                "output_tail": "\n".join(tail),
                "buffered_lines": len(self.lines),
            }


_JOBS_LOCK = threading.RLock()
_JOBS: Dict[str, _BackgroundJob] = {}
_JOB_ORDER: List[str] = []
_SUBS_LOCK = threading.Lock()
_EVENT_SUBS: List["queue.Queue[Dict[str, Any]]"] = []


def subscribe_job_events() -> "queue.Queue[Dict[str, Any]]":
    """Subscribes a consumer queue to background-job completion events."""
    q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=64)
    with _SUBS_LOCK:
        _EVENT_SUBS.append(q)
    return q


def unsubscribe_job_events(q: "queue.Queue[Dict[str, Any]]") -> None:
    """Removes a subscriber queue cleanly."""
    with _SUBS_LOCK:
        try:
            _EVENT_SUBS.remove(q)
        except ValueError:
            pass


def _publish_job_event(event: Dict[str, Any]) -> None:
    """Broadcasts a job or subagent completion snapshot to all connected SSE listeners."""
    with _SUBS_LOCK:
        subs = list(_EVENT_SUBS)
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            pass


def publish_background_event(event: Dict[str, Any]) -> None:
    """Public helper allowing subagent completion cards to share the live SSE wakeup stream."""
    _publish_job_event(event)


def _prune_old_jobs_unlocked() -> None:
    if len(_JOB_ORDER) <= _MAX_RETAINED_JOBS:
        return
    idx = 0
    while len(_JOB_ORDER) > _MAX_RETAINED_JOBS and idx < len(_JOB_ORDER):
        jid = _JOB_ORDER[idx]
        j = _JOBS.get(jid)
        if j is not None and j.status == "running":
            idx += 1
            continue
        _JOB_ORDER.pop(idx)
        _JOBS.pop(jid, None)


def start_background_job(
    command: str,
    cwd: Optional[str] = None,
    on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Starts a shell command asynchronously without blocking the caller."""
    cmd = (command or "").strip()
    if not cmd:
        return {"status": "error", "error": "Command is required."}
    target_cwd = cwd if (cwd and os.path.isdir(cwd)) else None
    try:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=target_cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_WIN_NO_WINDOW,
        )
    except Exception as exc:
        return {"status": "error", "error": f"Failed to start background job: {exc}"}

    job_id = f"bg_{int(time.time())}_{secrets.token_hex(3)}"
    job = _BackgroundJob(job_id, cmd, target_cwd, proc, on_complete=on_complete)
    with _JOBS_LOCK:
        _JOBS[job_id] = job
        _JOB_ORDER.append(job_id)
        _prune_old_jobs_unlocked()
    return {"ok": True, **job.snapshot(tail_lines=5)}


def get_background_job_status(job_id: str, tail_lines: int = 40) -> Dict[str, Any]:
    """Returns live status and rolling output tail for a background job."""
    with _JOBS_LOCK:
        job = _JOBS.get((job_id or "").strip())
    if job is None:
        return {"status": "error", "error": f"Unknown job_id: {job_id}"}
    return job.snapshot(tail_lines=tail_lines)


def list_background_jobs() -> Dict[str, Any]:
    """Lists all active and recent background jobs."""
    with _JOBS_LOCK:
        items = [_JOBS[jid].snapshot(tail_lines=5) for jid in reversed(_JOB_ORDER) if jid in _JOBS]
    return {"status": "success", "jobs": items}


def send_background_job_input(job_id: str, text: str) -> Dict[str, Any]:
    """Forwards a line of input to a running background job's stdin."""
    with _JOBS_LOCK:
        job = _JOBS.get((job_id or "").strip())
    if job is None:
        return {"status": "error", "error": f"Unknown job_id: {job_id}"}
    if job.status != "running" or job.proc.stdin is None:
        return {"status": "error", "error": f"Job {job_id} is not accepting input (status={job.status})."}
    try:
        payload = text if text.endswith("\n") else (text + "\n")
        job.proc.stdin.write(payload)
        job.proc.stdin.flush()
        return {"status": "success", "job_id": job_id, "sent": True}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def kill_background_job(job_id: str) -> Dict[str, Any]:
    """Cleanly terminates a running background job."""
    with _JOBS_LOCK:
        job = _JOBS.get((job_id or "").strip())
    if job is None:
        return {"status": "error", "error": f"Unknown job_id: {job_id}"}
    with job._lock:
        if job.status == "running":
            job.status = "killed"
    try:
        job.proc.terminate()
        try:
            job.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            job.proc.kill()
    except Exception:
        pass
    return {"ok": True, **job.snapshot(tail_lines=10)}

"""Shared Task & Artifact Board for coordinated multi-agent execution.

Allows coordinator and worker subagents to publish named artifacts (contracts, specs,
findings), coordinate task dependencies (`depends_on`), and track per-task status
cleanly across execution waves.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class BoardTask:
    task_id: str
    prompt: str
    depends_on: List[str] = field(default_factory=list)
    status: str = "pending"  # pending | in_progress | completed | failed | blocked
    owner: str = ""
    result_summary: str = ""
    created_files: List[str] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "prompt": self.prompt[:300],
            "depends_on": list(self.depends_on),
            "status": self.status,
            "owner": self.owner,
            "result_summary": self.result_summary[:1200],
            "created_files": list(self.created_files),
            "updated_at": round(self.updated_at, 3),
        }


class SubagentBoard:
    """Thread-safe shared task DAG, artifact store, and note log scoped to a project."""

    def __init__(self, project_name: str):
        self.project_name = project_name
        self._lock = threading.RLock()
        self._tasks: Dict[str, BoardTask] = {}
        self._task_order: List[str] = []
        self._artifacts: Dict[str, Dict[str, Any]] = {}
        self._notes: List[Dict[str, Any]] = []

    def upsert_task(
        self,
        task_id: str,
        prompt: str,
        depends_on: Optional[List[str]] = None,
        owner: str = "",
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("task_id is required")
        with self._lock:
            existing = self._tasks.get(tid)
            if existing is None:
                t = BoardTask(
                    task_id=tid,
                    prompt=str(prompt or ""),
                    depends_on=[str(d).strip() for d in (depends_on or []) if str(d).strip()],
                    owner=str(owner or ""),
                    status=status or "pending",
                )
                self._tasks[tid] = t
                self._task_order.append(tid)
                return t.to_dict()
            if prompt:
                existing.prompt = str(prompt)
            if depends_on is not None:
                existing.depends_on = [str(d).strip() for d in depends_on if str(d).strip()]
            if owner:
                existing.owner = str(owner)
            if status:
                existing.status = str(status)
            existing.updated_at = time.time()
            return existing.to_dict()

    def update_task_status(
        self,
        task_id: str,
        status: str,
        result_summary: Optional[str] = None,
        created_files: Optional[List[str]] = None,
        owner: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(str(task_id or "").strip())
            if t is None:
                return None
            t.status = str(status)
            if result_summary is not None:
                t.result_summary = str(result_summary)
            if created_files is not None:
                t.created_files = list(created_files)
            if owner is not None:
                t.owner = str(owner)
            t.updated_at = time.time()
            return t.to_dict()

    def get_task(self, task_id: str) -> Optional[BoardTask]:
        with self._lock:
            return self._tasks.get(str(task_id or "").strip())

    def ready_tasks(self, only_ids: Optional[set[str]] = None) -> List[BoardTask]:
        """Returns pending tasks whose dependencies have all completed."""
        with self._lock:
            ready: List[BoardTask] = []
            for tid in self._task_order:
                if only_ids is not None and tid not in only_ids:
                    continue
                t = self._tasks[tid]
                if t.status != "pending":
                    continue
                deps = [self._tasks.get(d) for d in t.depends_on]
                # If a dependency failed/blocked, mark this downstream task blocked too
                if any(d_obj is not None and d_obj.status in ("failed", "blocked") for d_obj in deps):
                    t.status = "blocked"
                    t.result_summary = "Blocked by failed upstream dependency."
                    t.updated_at = time.time()
                    continue
                if all(d_obj is not None and d_obj.status == "completed" for d_obj in deps):
                    ready.append(t)
            return ready

    def publish_artifact(
        self,
        name: str,
        content: Any,
        author: str = "agent",
        artifact_type: str = "text",
    ) -> Dict[str, Any]:
        key = str(name or "").strip()
        if not key:
            raise ValueError("Artifact name is required")
        with self._lock:
            entry = {
                "name": key,
                "artifact_type": str(artifact_type or "text"),
                "author": str(author or "agent"),
                "content": str(content if isinstance(content, str) else content)[:32000],
                "updated_at": round(time.time(), 3),
            }
            self._artifacts[key] = entry
            return dict(entry)

    def read_artifact(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._artifacts.get(str(name or "").strip())
            return dict(item) if item is not None else None

    def post_note(self, author: str, message: str) -> Dict[str, Any]:
        with self._lock:
            item = {
                "id": len(self._notes) + 1,
                "author": str(author or "agent"),
                "message": str(message or "")[:1200],
                "ts": round(time.time(), 3),
            }
            self._notes.append(item)
            if len(self._notes) > 100:
                self._notes = self._notes[-100:]
            return item

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "project_name": self.project_name,
                "tasks": [self._tasks[tid].to_dict() for tid in self._task_order],
                "artifacts": {k: dict(v) for k, v in self._artifacts.items()},
                "notes": list(self._notes[-20:]),
            }

    def format_upstream_context(self, depends_on: List[str], max_chars: int = 2400) -> str:
        """Formats completed dependency outputs and shared artifacts for a downstream worker."""
        with self._lock:
            sections: List[str] = []
            for dep_id in depends_on:
                dep = self._tasks.get(dep_id)
                if dep and dep.status == "completed":
                    files_str = f" | files={dep.created_files}" if dep.created_files else ""
                    sections.append(f"- Dependency [{dep.task_id}]{files_str}: {dep.result_summary[:600]}")
            if self._artifacts:
                art_lines = [
                    f"- Artifact '{k}' (by {v.get('author', 'agent')}): {str(v.get('content', ''))[:450]}"
                    for k, v in list(self._artifacts.items())[-6:]
                ]
                sections.append("Published Shared Artifacts:\n" + "\n".join(art_lines))
            if self._notes:
                note_lines = [f"- [{n['author']}] {n['message'][:200]}" for n in self._notes[-5:]]
                sections.append("Recent Board Notes:\n" + "\n".join(note_lines))
            joined = "\n\n".join(sections)
            return joined[:max_chars]


_BOARDS_LOCK = threading.Lock()
_BOARDS: Dict[str, SubagentBoard] = {}


def get_subagent_board(project_name: str) -> SubagentBoard:
    key = str(project_name or "default").strip().lower() or "default"
    with _BOARDS_LOCK:
        board = _BOARDS.get(key)
        if board is None:
            board = SubagentBoard(key)
            _BOARDS[key] = board
        return board


def reset_subagent_board(project_name: str) -> None:
    key = str(project_name or "default").strip().lower() or "default"
    with _BOARDS_LOCK:
        _BOARDS.pop(key, None)

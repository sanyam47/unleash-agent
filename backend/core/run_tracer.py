"""
Structured Run Observability & Replayable Trace Store for Unleash-Agent.

Writes:
1. Full append-only per-run event timeline (`YYYY-MM-DD/{run_id}.jsonl`)
   covering LLM requests/responses, tool calls/results, unified file diffs,
   gate triggers, context compaction, exceptions (with tracebacks), and run summary.
2. SQLite WAL index (`runs.db`) for fast querying, filtering, and aggregation
   across harness tiers (`compact`, `balanced`, `frontier`) and models.

All persisted strings pass through `SecretScrubber` so credentials/tokens never
leak into trace files or query endpoints.
"""

import difflib
import json
import logging
import os
import sqlite3
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


logger = logging.getLogger("UnleashAgent.RunTracer")

_DEFAULT_TRACE_DIR = Path(__file__).resolve().parent.parent / "data" / "traces"
_THREAD_TRACER = threading.local()
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()

_EDIT_TOOL_NAMES = {
    "edit_file",
    "edit_project_file",
    "patch_project_file",
    "write_file",
    "write_project_file",
    "append_project_file",
    "delete_file",
    "delete_project_file",
}


def get_trace_base_dir(trace_dir: Optional[Path] = None) -> Path:
    if trace_dir is not None:
        base = Path(trace_dir)
    else:
        env_dir = os.environ.get("UNLEASH_TRACE_DIR", "").strip()
        base = Path(env_dir) if env_dir else _DEFAULT_TRACE_DIR
    base.mkdir(parents=True, exist_ok=True)
    return base


def _get_db_path(trace_dir: Optional[Path] = None) -> Path:
    return get_trace_base_dir(trace_dir) / "runs.db"


@contextmanager
def _db_conn(trace_dir: Optional[Path] = None):
    db_path = _get_db_path(trace_dir)
    db_key = str(db_path.resolve())
    with _DB_INIT_LOCK:
        need_init = (db_key not in _INITIALIZED_DBS) or (not db_path.exists())
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        if need_init:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    duration_ms REAL DEFAULT 0.0,
                    model TEXT NOT NULL,
                    harness_tier TEXT NOT NULL,
                    project_name TEXT,
                    prompt_preview TEXT,
                    status TEXT NOT NULL DEFAULT 'running',
                    step_count INTEGER DEFAULT 0,
                    eval_tokens INTEGER DEFAULT 0,
                    tool_calls_count INTEGER DEFAULT 0,
                    tool_errors_count INTEGER DEFAULT 0,
                    format_repairs_count INTEGER DEFAULT 0,
                    gate_blocks_count INTEGER DEFAULT 0,
                    trace_path TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_runs_tier_model ON runs(harness_tier, model);
                """
            )
            conn.commit()
            _INITIALIZED_DBS.add(db_key)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _scrub_text_safe(text: str) -> str:
    if not text:
        return text
    try:
        from backend.core.secret_scrubber import SecretScrubber
        scrubbed, _ = SecretScrubber.scrub_text(text)
        return scrubbed
    except Exception:
        return text


def set_active_tracer(tracer: Optional["RunTracer"]) -> Optional["RunTracer"]:
    prev = getattr(_THREAD_TRACER, "current", None)
    _THREAD_TRACER.current = tracer
    return prev


def get_active_tracer() -> Optional["RunTracer"]:
    return getattr(_THREAD_TRACER, "current", None)


class RunTracer:
    """Thread-safe structured telemetry collector for a single harness execution."""

    def __init__(
        self,
        model: str,
        harness_tier: str,
        project_name: str,
        user_prompt: str,
        context_window: int = 0,
        obs_char_cap: int = 0,
        active_tools: Optional[List[str]] = None,
        trace_dir: Optional[Path] = None,
        run_id: Optional[str] = None,
    ) -> None:
        self.run_id = run_id or f"run_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        self.model = str(model or "unknown")
        self.harness_tier = str(harness_tier or "unknown")
        self.project_name = str(project_name or "default")
        self.started_at = time.time()
        self._perf_t0 = time.perf_counter()
        self._trace_dir = get_trace_base_dir(trace_dir)
        day_dir = self._trace_dir / datetime.now(timezone.utc).strftime("%Y-%m-%d")
        day_dir.mkdir(parents=True, exist_ok=True)
        self.trace_path = day_dir / f"{self.run_id}.jsonl"
        self._lock = threading.Lock()
        self._closed = False

        self.tool_calls_count = 0
        self.tool_errors_count = 0
        self.format_repairs_count = 0
        self.gate_blocks_count = 0
        self.total_prompt_tokens = 0
        self.total_cached_tokens = 0
        self._streamed_any_llm_text = False
        self._before_snapshots: Dict[str, Optional[str]] = {}

        prompt_clean = _scrub_text_safe(str(user_prompt or ""))
        self._prompt_preview = prompt_clean[:240]

        try:
            with _db_conn(self._trace_dir) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO runs (
                        run_id, started_at, model, harness_tier, project_name,
                        prompt_preview, status, trace_path
                    ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?)
                    """,
                    (
                        self.run_id,
                        self.started_at,
                        self.model,
                        self.harness_tier,
                        self.project_name,
                        self._prompt_preview,
                        str(self.trace_path),
                    ),
                )
        except Exception as exc:
            logger.warning("[RunTracer] Failed to insert run row %s: %s", self.run_id, exc)

        self._emit(
            "run_start",
            {
                "model": self.model,
                "harness_tier": self.harness_tier,
                "project_name": self.project_name,
                "context_window": int(context_window or 0),
                "obs_char_cap": int(obs_char_cap or 0),
                "active_tools_count": len(active_tools or []),
                "active_tools": list(active_tools or []),
                "prompt": prompt_clean[:4000],
            },
        )

    def _emit(self, event_type: str, payload: Dict[str, Any], step: Optional[int] = None) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "elapsed_ms": round((time.perf_counter() - self._perf_t0) * 1000.0, 2),
            "run_id": self.run_id,
            "event": event_type,
        }
        if step is not None:
            record["step"] = int(step)
        record.update(payload)

        try:
            raw_line = json.dumps(record, default=str, ensure_ascii=False)
            clean_line = _scrub_text_safe(raw_line)
            with self._lock:
                with open(self.trace_path, "a", encoding="utf-8") as fh:
                    fh.write(clean_line + "\n")
        except Exception as exc:
            logger.warning("[RunTracer] Failed writing %s event for %s: %s", event_type, self.run_id, exc)

    def record_llm_request(
        self,
        step: int,
        messages: List[Dict[str, Any]],
        tools_enabled: bool,
        max_tokens: Optional[int] = None,
    ) -> None:
        total_chars = sum(len(str(m.get("content") or "")) for m in (messages or []))
        self._emit(
            "llm_request",
            {
                "message_count": len(messages or []),
                "approx_input_chars": total_chars,
                "tools_enabled": bool(tools_enabled),
                "max_tokens": int(max_tokens or 0),
            },
            step=step,
        )

    def record_llm_response(self, step: int, resp: Dict[str, Any], latency_ms: float) -> None:
        content = str((resp or {}).get("content") or "")
        native_calls = (resp or {}).get("tool_calls") or []
        prompt_tok = int((resp or {}).get("prompt_tokens", 0) or 0)
        cached_tok = int((resp or {}).get("cached_tokens", 0) or 0)
        cache_create_tok = int((resp or {}).get("cache_creation_tokens", 0) or 0)
        self.total_prompt_tokens += prompt_tok
        self.total_cached_tokens += cached_tok
        if content.strip():
            self._streamed_any_llm_text = True
        self._emit(
            "llm_response",
            {
                "latency_ms": round(float(latency_ms), 2),
                "eval_tokens": int((resp or {}).get("eval_count", 0) or 0),
                "prompt_tokens": prompt_tok,
                "cached_tokens": cached_tok,
                "cache_creation_tokens": cache_create_tok,
                "native_tool_calls_count": len(native_calls),
                "native_tools_unsupported": bool((resp or {}).get("native_tools_unsupported", False)),
                "content_preview": content[:800],
                "content_chars": len(content),
            },
            step=step,
        )

    def capture_file_before(self, proj_dir: Path, tool_name: str, args: Dict[str, Any]) -> None:
        if tool_name not in _EDIT_TOOL_NAMES:
            return
        rel = str((args or {}).get("file_path") or (args or {}).get("path") or (args or {}).get("filename") or "").strip()
        if not rel:
            return
        try:
            p = (proj_dir / rel).resolve()
            if p.exists() and p.is_file() and p.stat().st_size <= 250_000:
                self._before_snapshots[rel] = p.read_text(encoding="utf-8", errors="replace")
            else:
                self._before_snapshots[rel] = ""
        except Exception as exc:
            logger.debug("[RunTracer] Snapshot read skipped for %s: %s", rel, exc)

    def record_tool_call(self, step: int, tool_name: str, args: Optional[Dict[str, Any]]) -> None:
        self.tool_calls_count += 1
        safe_args: Dict[str, Any] = {}
        for k, v in (args or {}).items():
            s_val = str(v)
            safe_args[str(k)] = (s_val[:1000] + "...[truncated]") if len(s_val) > 1000 else v
        self._emit("tool_call", {"tool": str(tool_name), "args": safe_args}, step=step)

    def record_tool_result(
        self,
        step: int,
        tool_name: str,
        result: Dict[str, Any],
        latency_ms: float,
        proj_dir: Optional[Path] = None,
        args: Optional[Dict[str, Any]] = None,
    ) -> None:
        res = result if isinstance(result, dict) else {"status": "success", "result": result}
        is_err = res.get("status") == "error" or (isinstance(res.get("exit_code"), int) and res.get("exit_code") != 0)
        if is_err:
            self.tool_errors_count += 1

        preview = json.dumps(res, default=str, ensure_ascii=False)
        self._emit(
            "tool_result",
            {
                "tool": str(tool_name),
                "status": str(res.get("status") or "unknown"),
                "exit_code": res.get("exit_code"),
                "latency_ms": round(float(latency_ms), 2),
                "obs_chars": len(preview),
                "error": str(res.get("error") or res.get("stderr") or "")[:600] if is_err else "",
                "result_preview": preview[:1200],
            },
            step=step,
        )

        if (not is_err) and (tool_name in _EDIT_TOOL_NAMES) and proj_dir is not None:
            rel = str((args or {}).get("file_path") or (args or {}).get("path") or (args or {}).get("filename") or "").strip()
            if rel and rel in self._before_snapshots:
                before_txt = self._before_snapshots.pop(rel) or ""
                try:
                    p = (proj_dir / rel).resolve()
                    after_txt = p.read_text(encoding="utf-8", errors="replace") if (p.exists() and p.is_file() and p.stat().st_size <= 250_000) else ""
                except Exception:
                    after_txt = ""
                if before_txt != after_txt:
                    diff_lines = list(
                        difflib.unified_diff(
                            before_txt.splitlines(),
                            after_txt.splitlines(),
                            fromfile=f"a/{rel}",
                            tofile=f"b/{rel}",
                            lineterm="",
                        )
                    )
                    diff_text = "\n".join(diff_lines[:160])
                    if len(diff_lines) > 160:
                        diff_text += f"\n... (+{len(diff_lines) - 160} more diff lines)"
                    self._emit(
                        "file_diff",
                        {
                            "file_path": rel,
                            "project_name": self.project_name,
                            "unified_diff": diff_text,
                            "before_content": _scrub_text_safe(before_txt[:32000]),
                            "after_content": _scrub_text_safe(after_txt[:32000]),
                        },
                        step=step,
                    )

    def record_gate_trigger(self, step: int, gate_type: str, detail: str) -> None:
        self.gate_blocks_count += 1
        if gate_type == "format_repair":
            self.format_repairs_count += 1
        self._emit(
            "gate_trigger",
            {"gate_type": str(gate_type), "detail": str(detail or "")[:600]},
            step=step,
        )

    def record_compaction(self, step: int, before_msgs: int, after_msgs: int) -> None:
        if before_msgs > after_msgs:
            self._emit(
                "compaction",
                {
                    "before_msgs": int(before_msgs),
                    "after_msgs": int(after_msgs),
                    "omitted_count": int(before_msgs - after_msgs),
                },
                step=step,
            )

    def record_exception(self, stage: str, exc: BaseException, step: Optional[int] = None) -> None:
        tb_str = traceback.format_exc()
        logger.warning("[RunTracer:%s] Non-fatal exception at stage=%s step=%s: %s", self.run_id, stage, step, exc)
        self._emit(
            "exception",
            {
                "stage": str(stage),
                "exc_type": type(exc).__name__,
                "message": str(exc)[:600],
                "traceback": tb_str[:2500],
            },
            step=step,
        )

    def call_traced_llm(
        self,
        call_fn,
        step: int,
        model: str,
        messages: List[Dict[str, Any]],
        *,
        temperature: float,
        context_window: int,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Executes `call_unified_chat` with request/response telemetry and mock-signature compatibility."""
        if step > 1 and self._streamed_any_llm_text:
            try:
                from backend.core.cloud_llm_client import get_thread_token_callback
                tok_cb = get_thread_token_callback()
                if callable(tok_cb):
                    tok_cb("\n\n")
            except Exception:
                pass
        self.record_llm_request(step, messages, tools_enabled=bool(tools), max_tokens=max_tokens)
        t0 = time.perf_counter()
        try:
            resp = call_fn(
                model,
                messages,
                temperature=temperature,
                context_window=context_window,
                tools=tools,
                max_tokens=max_tokens,
            )
        except TypeError as kw_err:
            if "unexpected keyword argument" in str(kw_err):
                resp = call_fn(
                    model,
                    messages,
                    temperature=temperature,
                    context_window=context_window,
                )
            else:
                raise
        self.record_llm_response(step, resp, (time.perf_counter() - t0) * 1000.0)
        return resp

    def dispatch_traced_tool(
        self,
        dispatch_fn,
        step: int,
        tool_name: str,
        args: Optional[Dict[str, Any]],
        context: Dict[str, Any],
        proj_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Executes `dispatch_tool` with before/after file diff capture and exception tracing."""
        clean_args = args or {}
        if proj_dir is not None:
            self.capture_file_before(proj_dir, tool_name, clean_args)
        self.record_tool_call(step, tool_name, clean_args)
        t0 = time.perf_counter()
        try:
            res = dispatch_fn(tool_name, clean_args, context)
        except Exception as exc:
            self.record_exception(f"dispatch_tool:{tool_name}", exc, step=step)
            res = {"status": "error", "error": str(exc)}
        if not isinstance(res, dict):
            res = {"status": "success", "result": res}
        self.record_tool_result(
            step,
            tool_name,
            res,
            (time.perf_counter() - t0) * 1000.0,
            proj_dir=proj_dir,
            args=clean_args,
        )
        return res

    def finalize_result(
        self,
        result: Dict[str, Any],
        *,
        eval_tokens: int = 0,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Completes the run trace and injects `run_id` / `trace_path` into the unified return payload."""
        steps_list = result.get("steps") or []
        self.finish_run(
            status=str(result.get("status") or "completed"),
            step_count=len(steps_list),
            eval_tokens=int(eval_tokens or (result.get("telemetry") or {}).get("eval_tokens", 0) or 0),
            created_files=result.get("created_files") or [],
            extra=extra,
        )
        result["run_id"] = self.run_id
        result["trace_path"] = str(self.trace_path)
        return result

    def finish_run(
        self,
        status: str,
        step_count: int,
        eval_tokens: int,
        created_files: Optional[List[str]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> str:
        if self._closed:
            return self.run_id
        self._closed = True
        ended_at = time.time()
        dur_ms = round((time.perf_counter() - self._perf_t0) * 1000.0, 2)
        payload: Dict[str, Any] = {
            "status": str(status or "completed"),
            "duration_ms": dur_ms,
            "step_count": int(step_count or 0),
            "eval_tokens": int(eval_tokens or 0),
            "prompt_tokens": self.total_prompt_tokens,
            "cached_tokens": self.total_cached_tokens,
            "cache_hit_rate": round(self.total_cached_tokens / self.total_prompt_tokens, 4) if self.total_prompt_tokens else 0.0,
            "tool_calls_count": self.tool_calls_count,
            "tool_errors_count": self.tool_errors_count,
            "format_repairs_count": self.format_repairs_count,
            "gate_blocks_count": self.gate_blocks_count,
            "created_files": list(created_files or []),
        }
        if extra:
            payload.update(extra)
        self._emit("run_end", payload)

        try:
            with _db_conn(self._trace_dir) as conn:
                conn.execute(
                    """
                    UPDATE runs SET
                        ended_at = ?,
                        duration_ms = ?,
                        status = ?,
                        step_count = ?,
                        eval_tokens = ?,
                        tool_calls_count = ?,
                        tool_errors_count = ?,
                        format_repairs_count = ?,
                        gate_blocks_count = ?
                    WHERE run_id = ?
                    """,
                    (
                        ended_at,
                        dur_ms,
                        str(status or "completed"),
                        int(step_count or 0),
                        int(eval_tokens or 0),
                        self.tool_calls_count,
                        self.tool_errors_count,
                        self.format_repairs_count,
                        self.gate_blocks_count,
                        self.run_id,
                    ),
                )
        except Exception as exc:
            logger.warning("[RunTracer] Failed updating final run row %s: %s", self.run_id, exc)
        return self.run_id


def list_runs(
    limit: int = 50,
    tier: Optional[str] = None,
    model: Optional[str] = None,
    status: Optional[str] = None,
    trace_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if tier:
        clauses.append("harness_tier = ?")
        params.append(tier.strip())
    if model:
        clauses.append("model = ?")
        params.append(model.strip())
    if status:
        clauses.append("status = ?")
        params.append(status.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit or 50), 500))
    params.append(safe_limit)
    with _db_conn(trace_dir) as conn:
        rows = conn.execute(
            f"""
            SELECT run_id, started_at, ended_at, duration_ms, model, harness_tier,
                   project_name, prompt_preview, status, step_count, eval_tokens,
                   tool_calls_count, tool_errors_count, format_repairs_count,
                   gate_blocks_count, trace_path
            FROM runs
            {where}
            ORDER BY started_at DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
    return [dict(r) for r in rows]


def get_run_trace(run_id: str, trace_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    with _db_conn(trace_dir) as conn:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (str(run_id),)).fetchone()
    if not row:
        return None
    meta = dict(row)
    events: List[Dict[str, Any]] = []
    tpath = Path(meta.get("trace_path") or "")
    if tpath.exists():
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception as exc:
                events.append({"event": "corrupt_line", "error": str(exc), "raw": line[:200]})
    return {"run": meta, "events": events}


def get_traces_summary(days: int = 7, trace_dir: Optional[Path] = None) -> Dict[str, Any]:
    cutoff = time.time() - (max(1, int(days or 7)) * 86400.0)
    with _db_conn(trace_dir) as conn:
        rows = conn.execute(
            """
            SELECT
                harness_tier,
                model,
                COUNT(*) AS total_runs,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_runs,
                SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_runs,
                ROUND(AVG(step_count), 2) AS avg_steps,
                ROUND(AVG(duration_ms), 2) AS avg_duration_ms,
                ROUND(AVG(eval_tokens), 1) AS avg_eval_tokens,
                SUM(tool_calls_count) AS total_tool_calls,
                SUM(tool_errors_count) AS total_tool_errors,
                SUM(format_repairs_count) AS total_format_repairs,
                SUM(gate_blocks_count) AS total_gate_blocks
            FROM runs
            WHERE started_at >= ?
            GROUP BY harness_tier, model
            ORDER BY total_runs DESC
            """,
            (cutoff,),
        ).fetchall()

    by_tier_model = []
    total_all = 0
    completed_all = 0
    for r in rows:
        item = dict(r)
        tot = int(item.get("total_runs") or 0)
        comp = int(item.get("completed_runs") or 0)
        tc = int(item.get("total_tool_calls") or 0)
        te = int(item.get("total_tool_errors") or 0)
        total_all += tot
        completed_all += comp
        item["completion_rate"] = round(comp / tot, 4) if tot else 0.0
        item["tool_error_rate"] = round(te / tc, 4) if tc else 0.0
        by_tier_model.append(item)

    return {
        "days": int(days or 7),
        "total_runs": total_all,
        "completed_runs": completed_all,
        "overall_completion_rate": round(completed_all / total_all, 4) if total_all else 0.0,
        "breakdown": by_tier_model,
    }

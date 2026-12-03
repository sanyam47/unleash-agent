"""
Unmocked Live Eval Runner for Unleash-Agent.

Executes real deterministic tasks against real local Ollama or Cloud BYOK models,
grades outcomes purely via assertions, records full RunTracer telemetry links,
saves JSON evaluation reports, and diffs against previous baseline reports.

Usage:
    python -m backend.evals.run_evals --model dolphin3:latest --limit 6
    python -m backend.evals.run_evals --model dolphin3:latest --compare backend/data/evals/prev.json
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

from backend.evals.tasks import EvalTask, get_eval_tasks


_EVAL_OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "evals"


def _cleanup_temp_workspace_entry(proj_name: str) -> None:
    try:
        from backend.core import agent_tools as at
        at._CUSTOM_WORKSPACE_REGISTRY.pop(proj_name, None)
        reg_file = at.get_workspace_registry_file()
        if reg_file.exists():
            try:
                data = json.loads(reg_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and proj_name in data:
                    data.pop(proj_name, None)
                    reg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
            except Exception:
                pass
    except Exception:
        pass


def compare_eval_reports(current: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Any]:
    """Computes regressions, improvements, and pass@1 delta against a baseline JSON report."""
    base_by_id = {r["task_id"]: r for r in baseline.get("results", []) if isinstance(r, dict) and r.get("task_id")}
    regressions: List[str] = []
    improvements: List[str] = []
    for cur in current.get("results", []):
        tid = cur.get("task_id")
        if tid not in base_by_id:
            continue
        prev_pass = bool(base_by_id[tid].get("passed"))
        now_pass = bool(cur.get("passed"))
        if prev_pass and not now_pass:
            regressions.append(tid)
        elif (not prev_pass) and now_pass:
            improvements.append(tid)

    cur_rate = float(current.get("pass_at_1", 0.0) or 0.0)
    base_rate = float(baseline.get("pass_at_1", 0.0) or 0.0)
    return {
        "baseline_pass_at_1": base_rate,
        "current_pass_at_1": cur_rate,
        "delta": round(cur_rate - base_rate, 4),
        "regressions": regressions,
        "improvements": improvements,
    }


def run_eval_suite(
    model: str,
    *,
    category: str = "all",
    task_id: Optional[str] = None,
    limit: Optional[int] = None,
    timeout_sec: int = 120,
    tier_hint: str = "auto",
    compare_path: Optional[Path] = None,
    out_path: Optional[Path] = None,
) -> Dict[str, Any]:
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.agent_tools import register_custom_workspace
    from backend.core.cloud_llm_client import is_cloud_model
    from backend.core.permission_controller import LocalPermissionController

    if not is_cloud_model(model):
        try:
            from backend.api.chat_router import ensure_ollama_daemon
            ensure_ollama_daemon()
        except Exception:
            pass

    all_tasks: List[EvalTask] = get_eval_tasks()
    selected = [
        t for t in all_tasks
        if (category == "all" or t.category == category)
        and (not task_id or t.task_id == task_id)
    ]
    if limit is not None and limit > 0:
        selected = selected[: int(limit)]

    prev_perm_mode = LocalPermissionController.get_mode(force_reload=True)
    LocalPermissionController.set_mode("turbo")
    results: List[Dict[str, Any]] = []
    print(f"[EVAL] Starting {len(selected)} unmocked task(s) | model={model} | category={category} | timeout={timeout_sec}s")

    try:
        for idx, task in enumerate(selected, start=1):
            tmp_dir = Path(tempfile.mkdtemp(prefix=f"unleash_eval_{task.task_id}_"))
            proj_name = f"eval_{task.task_id}_{int(time.time() * 1000)}"
            state: Dict[str, Any] = {}
            t0 = time.perf_counter()
            passed = False
            reason = ""
            res: Dict[str, Any] = {}

            try:
                state = task.setup_fn(tmp_dir) or {}
                register_custom_workspace(proj_name, tmp_dir)
                prompt = task.prompt_builder(tmp_dir, state)

                import threading
                from backend.core.execution_controller import AgentExecutionController
                from backend.core.pty_manager import get_pty_manager

                agent_mode = None if tier_hint == "auto" else ("frontier" if tier_hint == "frontier" else None)
                res_box: Dict[str, Any] = {}
                err_box: List[BaseException] = []

                def _run_eval_target():
                    try:
                        res_box["result"] = run_agentic_react_loop(
                            model=model,
                            user_prompt=prompt,
                            project_name=proj_name,
                            max_steps=task.max_steps or 14,
                            agent_mode=agent_mode,
                        )
                    except BaseException as exc:
                        err_box.append(exc)

                t_worker = threading.Thread(target=_run_eval_target, daemon=True)
                t_worker.start()
                t_worker.join(timeout=timeout_sec)

                if t_worker.is_alive():
                    try:
                        AgentExecutionController.request_cancel(proj_name)
                    except Exception:
                        pass
                    try:
                        get_pty_manager().kill_session(proj_name, "default")
                    except Exception:
                        pass
                    t_worker.join(timeout=2.0)
                    res = {"status": "timeout", "steps": [], "telemetry": {}}
                    reason = f"Timed out after {timeout_sec}s"
                elif err_box:
                    raise err_box[0]
                else:
                    res = res_box.get("result") or {"status": "error", "steps": [], "telemetry": {}}

                if not reason:
                    passed, reason = task.grade_fn(tmp_dir, res, state)
            except Exception as exc:
                passed = False
                reason = f"Eval exception: {type(exc).__name__}: {exc}"
            finally:
                if task.cleanup_fn:
                    try:
                        task.cleanup_fn(state)
                    except Exception:
                        pass
                _cleanup_temp_workspace_entry(proj_name)
                shutil.rmtree(tmp_dir, ignore_errors=True)

            elapsed_s = round(time.perf_counter() - t0, 2)
            tel = res.get("telemetry") or {}
            row = {
                "task_id": task.task_id,
                "category": task.category,
                "passed": bool(passed),
                "reason": reason,
                "status": res.get("status", "unknown"),
                "harness_tier": res.get("harness_tier", "unknown"),
                "steps": len(res.get("steps") or []),
                "eval_tokens": int(tel.get("eval_tokens", 0) or 0),
                "elapsed_sec": elapsed_s,
                "run_id": res.get("run_id"),
                "trace_path": res.get("trace_path"),
            }
            results.append(row)
            tag = "PASS" if passed else "FAIL"
            print(
                f"  [{idx}/{len(selected)}] {tag} {task.task_id} "
                f"(tier={row['harness_tier']} steps={row['steps']} time={elapsed_s}s run_id={row['run_id']}) -> {reason}"
            )
    finally:
        LocalPermissionController.set_mode(prev_perm_mode)

    passed_count = sum(1 for r in results if r["passed"])
    total_count = len(results)
    pass_at_1 = round(passed_count / total_count, 4) if total_count else 0.0
    avg_steps = round(sum(r["steps"] for r in results) / total_count, 2) if total_count else 0.0
    avg_sec = round(sum(r["elapsed_sec"] for r in results) / total_count, 2) if total_count else 0.0
    total_tokens = sum(r["eval_tokens"] for r in results)

    report: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "category": category,
        "total_tasks": total_count,
        "passed_tasks": passed_count,
        "pass_at_1": pass_at_1,
        "avg_steps": avg_steps,
        "avg_elapsed_sec": avg_sec,
        "total_eval_tokens": total_tokens,
        "results": results,
    }

    if compare_path and Path(compare_path).exists():
        try:
            baseline = json.loads(Path(compare_path).read_text(encoding="utf-8"))
            report["comparison"] = compare_eval_reports(report, baseline)
        except Exception as exc:
            report["comparison_error"] = str(exc)

    _EVAL_OUT_DIR.mkdir(parents=True, exist_ok=True)
    save_target = Path(out_path) if out_path else (_EVAL_OUT_DIR / f"eval_{int(time.time())}.json")
    save_target.parent.mkdir(parents=True, exist_ok=True)
    save_target.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["report_path"] = str(save_target)

    print(
        f"\n[EVAL SCORECARD] pass@1={pass_at_1*100:.1f}% ({passed_count}/{total_count}) "
        f"| avg_steps={avg_steps} | avg_time={avg_sec}s | tokens={total_tokens} | saved={save_target}"
    )
    if "comparison" in report:
        cmp_info = report["comparison"]
        print(
            f"[BASELINE DIFF] delta={cmp_info['delta']*100:+.1f}% "
            f"| regressions={cmp_info['regressions']} | improvements={cmp_info['improvements']}"
        )
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Unleash-Agent Unmocked Live Eval Runner")
    parser.add_argument("--model", required=True, help="Ollama or Cloud model name (e.g. dolphin3:latest, cloud:gemini:gemini-2.5-pro)")
    parser.add_argument("--category", default="all", choices=["all", "coding", "generation", "tools", "grounding"])
    parser.add_argument("--task", default=None, help="Run a single task_id")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of tasks")
    parser.add_argument("--timeout", type=int, default=120, help="Per-task wall-clock timeout in seconds")
    parser.add_argument("--tier", default="auto", choices=["auto", "compact", "balanced", "frontier"])
    parser.add_argument("--compare", default=None, help="Path to baseline eval JSON report for regression diffing")
    parser.add_argument("--out", default=None, help="Explicit output JSON report path")
    args = parser.parse_args(argv)

    rep = run_eval_suite(
        model=args.model,
        category=args.category,
        task_id=args.task,
        limit=args.limit,
        timeout_sec=args.timeout,
        tier_hint=args.tier,
        compare_path=Path(args.compare) if args.compare else None,
        out_path=Path(args.out) if args.out else None,
    )
    return 0 if rep["passed_tasks"] == rep["total_tasks"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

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
        lock = getattr(at, "_WORKSPACE_REGISTRY_LOCK", None)
        if lock is not None:
            lock.acquire()
        try:
            at._CUSTOM_WORKSPACE_REGISTRY.pop(proj_name, None)
            reg_file = at.get_workspace_registry_file()
            if reg_file.exists():
                try:
                    data = at._read_registry_dict_safe(reg_file) if hasattr(at, "_read_registry_dict_safe") else json.loads(reg_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and proj_name in data:
                        data.pop(proj_name, None)
                        if hasattr(at, "_write_registry_dict_atomic"):
                            at._write_registry_dict_atomic(reg_file, data)
                        else:
                            reg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
                except Exception:
                    pass
        finally:
            if lock is not None:
                lock.release()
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
    save_baseline: Optional[Path] = None,
    min_pass_rate: Optional[float] = None,
    fail_on_regression: bool = False,
    workers: int = 1,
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
    worker_count = max(1, min(int(workers or 1), 8))
    results_by_idx: Dict[int, Dict[str, Any]] = {}
    import threading
    print_lock = threading.Lock()
    print(f"[EVAL] Starting {len(selected)} unmocked task(s) | model={model} | category={category} | timeout={timeout_sec}s | workers={worker_count}")

    def _run_one_task(idx: int, task: EvalTask) -> Dict[str, Any]:
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"unleash_eval_{task.task_id}_"))
        proj_name = f"eval_{task.task_id}_{int(time.time() * 1000)}_{idx}"
        state: Dict[str, Any] = {}
        t0 = time.perf_counter()
        passed = False
        reason = ""
        res: Dict[str, Any] = {}

        try:
            state = task.setup_fn(tmp_dir) or {}
            register_custom_workspace(proj_name, tmp_dir)
            prompt = task.prompt_builder(tmp_dir, state)

            from backend.core.execution_controller import AgentExecutionController
            from backend.core.pty_manager import get_pty_manager

            agent_mode = None if tier_hint == "auto" else ("frontier" if tier_hint == "frontier" else tier_hint)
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
            try:
                from backend.core.lsp_client import get_lsp_manager
                get_lsp_manager().shutdown_workspace(tmp_dir)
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
        tag = "PASS" if passed else "FAIL"
        with print_lock:
            print(
                f"  [{idx}/{len(selected)}] {tag} {task.task_id} "
                f"(tier={row['harness_tier']} steps={row['steps']} time={elapsed_s}s run_id={row['run_id']}) -> {reason}",
                flush=True,
            )
        return row

    try:
        if worker_count == 1:
            for idx, task in enumerate(selected, start=1):
                results_by_idx[idx] = _run_one_task(idx, task)
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                fut_map = {
                    pool.submit(_run_one_task, idx, task): idx
                    for idx, task in enumerate(selected, start=1)
                }
                for fut, idx in fut_map.items():
                    results_by_idx[idx] = fut.result()
        results: List[Dict[str, Any]] = [results_by_idx[i] for i in sorted(results_by_idx)]
    finally:
        LocalPermissionController.set_mode(prev_perm_mode)

    passed_count = sum(1 for r in results if r["passed"])
    total_count = len(results)
    pass_at_1 = round(passed_count / total_count, 4) if total_count else 0.0
    avg_steps = round(sum(r["steps"] for r in results) / total_count, 2) if total_count else 0.0
    avg_sec = round(sum(r["elapsed_sec"] for r in results) / total_count, 2) if total_count else 0.0
    total_tokens = sum(r["eval_tokens"] for r in results)

    by_category: Dict[str, Dict[str, Any]] = {}
    for r in results:
        cat = str(r.get("category") or "unknown")
        bucket = by_category.setdefault(cat, {"passed": 0, "total": 0})
        bucket["total"] += 1
        if r.get("passed"):
            bucket["passed"] += 1
    for cat, bucket in by_category.items():
        bucket["pass_at_1"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0

    report: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "category": category,
        "total_tasks": total_count,
        "passed_tasks": passed_count,
        "pass_at_1": pass_at_1,
        "by_category": by_category,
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

    if save_baseline:
        bl_target = Path(save_baseline)
        bl_target.parent.mkdir(parents=True, exist_ok=True)
        bl_target.write_text(json.dumps(report, indent=2), encoding="utf-8")
        report["baseline_saved_path"] = str(bl_target)

    gate_passed = True
    gate_reasons: List[str] = []
    if min_pass_rate is not None and pass_at_1 < float(min_pass_rate):
        gate_passed = False
        gate_reasons.append(f"pass@1 {pass_at_1:.4f} < min_pass_rate {float(min_pass_rate):.4f}")
    if fail_on_regression and report.get("comparison", {}).get("regressions"):
        gate_passed = False
        gate_reasons.append(f"regressions detected: {report['comparison']['regressions']}")
    report["gate_passed"] = gate_passed
    report["gate_reasons"] = gate_reasons

    cat_summary = ", ".join(
        f"{c}={b['passed']}/{b['total']}({b['pass_at_1']*100:.0f}%)"
        for c, b in sorted(by_category.items())
    )
    print(
        f"\n[EVAL SCORECARD] pass@1={pass_at_1*100:.1f}% ({passed_count}/{total_count}) "
        f"| by_category=[{cat_summary}] "
        f"| avg_steps={avg_steps} | avg_time={avg_sec}s | tokens={total_tokens} | saved={save_target}"
    )
    if save_baseline:
        print(f"[BASELINE SAVED] {save_baseline}")
    if "comparison" in report:
        cmp_info = report["comparison"]
        print(
            f"[BASELINE DIFF] delta={cmp_info['delta']*100:+.1f}% "
            f"| regressions={cmp_info['regressions']} | improvements={cmp_info['improvements']}"
        )
    if not gate_passed:
        print(f"[GATE FAILED] {'; '.join(gate_reasons)}")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Unleash-Agent Unmocked Live Eval Runner")
    parser.add_argument("--model", required=True, help="Ollama or Cloud model name (e.g. dolphin3:latest, cloud:groq:qwen/qwen3.8-27b)")
    parser.add_argument("--category", default="all", choices=["all", "coding", "generation", "tools", "grounding", "repo_bench"])
    parser.add_argument("--task", default=None, help="Run a single task_id")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of tasks")
    parser.add_argument("--timeout", type=int, default=120, help="Per-task wall-clock timeout in seconds")
    parser.add_argument("--tier", default="auto", choices=["auto", "compact", "balanced", "frontier"])
    parser.add_argument("--compare", default=None, help="Path to baseline eval JSON report for regression diffing")
    parser.add_argument("--out", default=None, help="Explicit output JSON report path")
    parser.add_argument("--save-baseline", default=None, help="Save resulting scorecard as a pinned baseline JSON")
    parser.add_argument("--min-pass-rate", type=float, default=None, help="Regression gate minimum pass@1 (0.0-1.0)")
    parser.add_argument("--fail-on-regression", action="store_true", help="Exit non-zero if any baseline task regresses")
    parser.add_argument("--workers", type=int, default=1, help="Concurrent evaluation workers (1-8)")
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
        save_baseline=Path(args.save_baseline) if args.save_baseline else None,
        min_pass_rate=args.min_pass_rate,
        fail_on_regression=args.fail_on_regression,
        workers=args.workers,
    )
    if not rep.get("gate_passed", True):
        return 2
    if args.min_pass_rate is not None or args.fail_on_regression:
        return 0
    return 0 if rep["passed_tasks"] == rep["total_tasks"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

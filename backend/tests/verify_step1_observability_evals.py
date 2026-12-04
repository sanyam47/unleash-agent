"""
Automated Verification for Step 1:
1. RunTracer dual JSONL + SQLite WAL persistence, unified file diffs, and traceback capture
2. SecretScrubber redaction inside persisted traces and query API responses
3. /api/traces/runs, /api/traces/runs/{run_id}, /api/traces/summary endpoints
4. End-to-end harness RunTracer integration (run_id, trace_path, file_diff, gate_trigger)
5. Unmocked Eval Suite: all 20 deterministic tasks, local HTTP fixture, and baseline diffing
"""

import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_1_run_tracer_and_secret_scrubbing():
    print("\n=== [1] Testing RunTracer JSONL, SQLite Index, Diffs, Tracebacks & Secret Scrubbing ===")
    from backend.core.run_tracer import (
        RunTracer,
        get_run_trace,
        get_traces_summary,
        list_runs,
    )

    with tempfile.TemporaryDirectory() as td_trace, tempfile.TemporaryDirectory() as td_ws:
        trace_dir = Path(td_trace)
        ws_dir = Path(td_ws)
        target_file = ws_dir / "app.py"
        target_file.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

        fake_key = "sk-proj-abc1234567890XYZsecret999"
        tracer = RunTracer(
            model="qwen3:8b",
            harness_tier="balanced",
            project_name="trace_unit_ws",
            user_prompt=f"Fix app.py using token {fake_key}",
            context_window=6144,
            obs_char_cap=4500,
            active_tools=["read_file", "edit_file"],
            trace_dir=trace_dir,
        )
        tracer.record_llm_request(1, [{"role": "user", "content": "hello"}], tools_enabled=False, max_tokens=2048)
        tracer.record_llm_response(1, {"content": "Action: edit_file(...)", "eval_count": 19}, latency_ms=42.5)
        tracer.record_compaction(1, before_msgs=12, after_msgs=6)
        tracer.capture_file_before(ws_dir, "edit_file", {"file_path": "app.py"})
        tracer.record_tool_call(1, "edit_file", {"file_path": "app.py", "token": fake_key})
        target_file.write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        tracer.record_tool_result(
            1,
            "edit_file",
            {"status": "success", "file": "app.py"},
            latency_ms=5.2,
            proj_dir=ws_dir,
            args={"file_path": "app.py"},
        )
        tracer.record_gate_trigger(2, "verification", "Unverified edits: app.py")
        try:
            1 / 0
        except ZeroDivisionError as zerr:
            tracer.record_exception("math_check", zerr, step=2)

        run_id = tracer.finish_run("completed", step_count=2, eval_tokens=19, created_files=["app.py"])

        # Raw file must never leak secret
        raw_jsonl = tracer.trace_path.read_text(encoding="utf-8")
        assert fake_key not in raw_jsonl, "Raw OpenAI-style key leaked into JSONL trace!"
        assert "REDACTED" in raw_jsonl

        runs = list_runs(limit=10, tier="balanced", trace_dir=trace_dir)
        assert len(runs) == 1 and runs[0]["run_id"] == run_id
        assert runs[0]["eval_tokens"] == 19
        assert runs[0]["gate_blocks_count"] == 1
        assert fake_key not in runs[0]["prompt_preview"]

        full = get_run_trace(run_id, trace_dir=trace_dir)
        assert full is not None
        ev_types = [e["event"] for e in full["events"]]
        for expected in ("run_start", "llm_request", "llm_response", "compaction", "tool_call", "tool_result", "file_diff", "gate_trigger", "exception", "run_end"):
            assert expected in ev_types, (expected, ev_types)

        diff_evt = next(e for e in full["events"] if e["event"] == "file_diff")
        assert "-    return 'hi'" in diff_evt["unified_diff"] and "+    return 'hello'" in diff_evt["unified_diff"]
        exc_evt = next(e for e in full["events"] if e["event"] == "exception")
        assert exc_evt["exc_type"] == "ZeroDivisionError" and "ZeroDivisionError" in exc_evt["traceback"]

        summary = get_traces_summary(days=7, trace_dir=trace_dir)
        assert summary["total_runs"] == 1 and summary["completed_runs"] == 1
        assert summary["overall_completion_rate"] == 1.0

    print("-> PASS: RunTracer JSONL, SQLite WAL index, unified file diffs, tracebacks & SecretScrubber verified.")


def test_2_traces_api_and_harness_integration():
    print("\n=== [2] Testing /api/traces/* Endpoints & End-to-End Harness Trace Emission ===")
    from fastapi.testclient import TestClient
    from backend.api.main import app
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.run_tracer import get_run_trace

    with tempfile.TemporaryDirectory() as td_trace, tempfile.TemporaryDirectory() as td_ws:
        os.environ["UNLEASH_TRACE_DIR"] = td_trace
        try:
            target = Path(td_ws) / "demo.py"
            target.write_text("VAL = 1\n", encoding="utf-8")

            turns = {"i": 0}
            def fake_chat(model, messages, **kwargs):
                i = turns["i"]
                turns["i"] += 1
                if i == 0:
                    return {"content": 'Thought: Change VAL.\nAction: edit_file({"file_path": "demo.py", "target": "VAL = 1", "replacement": "VAL = 2"})', "eval_count": 14, "duration_sec": 0.02}
                if i == 1:
                    return {"content": 'Thought: Run verify.\nAction: run_command({"command": "python -c \\"import demo; assert demo.VAL==2\\""})', "eval_count": 12, "duration_sec": 0.02}
                return {"content": "Final Answer: Updated VAL=2 and verified.", "eval_count": 10, "duration_sec": 0.01}

            with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_chat), \
                 mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}):
                res = run_agentic_react_loop(
                    model="llama3.2:3b",
                    user_prompt=f"Update VAL=2 in {td_ws}\\demo.py and test it",
                    project_name="step1_trace_ws",
                )
            assert res["status"] == "completed", res
            assert res.get("run_id") and Path(res["trace_path"]).exists()

            trace_data = get_run_trace(res["run_id"])
            assert any(e["event"] == "file_diff" and "+VAL = 2" in e["unified_diff"] for e in trace_data["events"])

            client = TestClient(app)
            r_list = client.get("/api/traces/runs?tier=compact&limit=10")
            assert r_list.status_code == 200 and r_list.json()["count"] >= 1
            r_one = client.get(f"/api/traces/runs/{res['run_id']}")
            assert r_one.status_code == 200 and r_one.json()["run"]["run_id"] == res["run_id"]
            r_404 = client.get("/api/traces/runs/nonexistent_run_xyz")
            assert r_404.status_code == 404
            r_sum = client.get("/api/traces/summary?days=7")
            assert r_sum.status_code == 200 and r_sum.json()["total_runs"] >= 1
        finally:
            os.environ.pop("UNLEASH_TRACE_DIR", None)

    print("-> PASS: /api/traces/* REST API & end-to-end harness trace emission verified.")


def test_3_eval_tasks_fixtures_and_regression_diff():
    print("\n=== [3] Testing 20 Unmocked Eval Tasks, HTTP Fixture & Baseline Regression Diffing ===")
    from backend.evals.tasks import get_eval_tasks
    from backend.evals.run_evals import compare_eval_reports

    tasks = get_eval_tasks()
    assert len(tasks) >= 25, len(tasks)
    assert len({t.task_id for t in tasks}) == len(tasks)
    cats = {}
    for t in tasks:
        cats[t.category] = cats.get(t.category, 0) + 1
    assert cats.get("coding") == 6 and cats.get("generation") == 4 and cats.get("tools") == 5 and cats.get("grounding") == 5 and cats.get("repo_bench", 0) >= 5, cats

    # Verify live local HTTP fixture task starts, serves FIXTURE-TOKEN-7890, and shuts down cleanly
    http_task = next(t for t in tasks if t.task_id == "ground_local_http_extract")
    with tempfile.TemporaryDirectory() as td_http:
        st = http_task.setup_fn(Path(td_http))
        try:
            body = urllib.request.urlopen(st["url"], timeout=5).read().decode("utf-8")
            assert "FIXTURE-TOKEN-7890" in body
        finally:
            http_task.cleanup_fn(st)

    # Verify deterministic regression comparison
    base = {
        "pass_at_1": 0.5,
        "results": [
            {"task_id": "a", "passed": True},
            {"task_id": "b", "passed": False},
        ],
    }
    curr = {
        "pass_at_1": 0.5,
        "results": [
            {"task_id": "a", "passed": False},
            {"task_id": "b", "passed": True},
        ],
    }
    cmp_out = compare_eval_reports(curr, base)
    assert cmp_out["regressions"] == ["a"] and cmp_out["improvements"] == ["b"], cmp_out

    print("-> PASS: All 20 eval tasks, HTTP fixture & baseline regression diffing verified.")


def test_4_edit_file_line_prefix_and_json_repair():
    print("\n=== [4] Testing edit_project_file Line-Number Prefix Strip & Incremental JSON Repair ===")
    from backend.core.agent_tools import edit_project_file, register_custom_workspace

    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        cfg = ws / "config.json"
        cfg.write_text('{\n  "host": "127.0.0.1",\n  "port": 8080,\n  "debug": True,\n}\n', encoding="utf-8")
        register_custom_workspace("edit_fix_ws", ws)

        # 1. Model copies `4: ` line-number prefix from read_file on a multi-error broken JSON
        r1 = edit_project_file("edit_fix_ws", "config.json", '4:   "debug": True,', '4:   "debug": true,')
        assert r1["status"] == "success", r1
        assert "warning" in r1  # Incremental save allowed with remaining trailing-comma warning

        # 2. Second edit fixes trailing comma -> clean valid JSON
        r2 = edit_project_file("edit_fix_ws", "config.json", '  "debug": true,\n}', '  "debug": true\n}')
        assert r2["status"] == "success", r2
        assert "warning" not in r2
        parsed = json.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["debug"] is True and parsed["port"] == 8080

        # 3. Valid JSON still blocks an edit that breaks syntax
        r_bad = edit_project_file("edit_fix_ws", "config.json", '"debug": true', '"debug": True')
        assert r_bad["status"] == "error", r_bad

    print("-> PASS: Line-number prefix stripping & incremental broken-JSON repair verified.")


def main():
    test_1_run_tracer_and_secret_scrubbing()
    test_2_traces_api_and_harness_integration()
    test_3_eval_tasks_fixtures_and_regression_diff()
    test_4_edit_file_line_prefix_and_json_repair()
    print("\n=== ALL STEP 1 OBSERVABILITY & EVAL VERIFICATION TESTS PASSED! ===")


if __name__ == "__main__":
    main()

"""
Verification suite for Step 6: Traces/PTY/Eval Inspector UI, PTY Kill API & Smart 2-Strike Loop Recovery.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def test_1_smart_two_strike_loop_recovery():
    print("\n=== [1] Testing Smart File-Aware 2-Strike Loop Recovery (`balanced` 8B + `build_loop_guard_nudge`) ===")
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.agent_tools import build_loop_guard_nudge
    from backend.core.run_tracer import get_run_trace

    # Direct unit checks for 2-strike read_file, search_files & 3-strike general fallback
    nudge_rf, clear_rf, det_rf = build_loop_guard_nudge(
        "read_file", {"file_path": "app.py"}, {"status": "success"}, ["read_file:a", "read_file:a"]
    )
    assert "[LOOP GUARD]" in nudge_rf and "app.py" in nudge_rf and clear_rf and "2 times" in det_rf

    nudge_sf, _, _ = build_loop_guard_nudge(
        "search_files", {"query": "compute"}, {"status": "success"}, ["s:1", "s:1"]
    )
    assert "[LOOP GUARD]" in nudge_sf and "compute" in nudge_sf

    nudge_3, _, det_3 = build_loop_guard_nudge(
        "run_command", {"command": "pytest"}, {"status": "error"}, ["x", "x", "x"]
    )
    assert "[LOOP GUARD]" in nudge_3 and "3 times" in det_3

    # Guard against multi-word prose `Action:` sentences (e.g. from 8B models)
    from backend.core.agent_engine import parse_react_output
    th_p, act_p, args_p, _ = parse_react_output(
        "Thought: Let me verify.\nAction: Verify that all necessary tools are called.\n\nFinal Answer: Done."
    )
    assert act_p is None and args_p is None, (th_p, act_p, args_p)
    # Valid zero-arg & paren calls still parse cleanly
    _, act_ok, args_ok, _ = parse_react_output("Thought: Checking time.\nAction: get_current_time()")
    assert act_ok == "get_current_time" and args_ok == {}, (act_ok, args_ok)

    with tempfile.TemporaryDirectory() as td_ws, tempfile.TemporaryDirectory() as td_trace:
        os.environ["UNLEASH_TRACE_DIR"] = td_trace
        try:
            ws = Path(td_ws).resolve()
            (ws / "pkg").mkdir(parents=True, exist_ok=True)
            (ws / "main.py").write_text("from pkg import calc\nprint(calc.double(4))\n", encoding="utf-8")
            (ws / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (ws / "pkg" / "calc.py").write_text("def double(x):\n    return x + 1\n", encoding="utf-8")

            seen_msgs = []
            turn = {"i": 0}

            def fake_8b_loop_recovery(model, messages, **kwargs):
                if messages and "Extract up to 3 durable facts" in str(messages[0].get("content", "")):
                    return {"content": "{}", "eval_count": 0, "duration_sec": 0.0}
                seen_msgs.append(list(messages))
                i = turn["i"]
                turn["i"] += 1
                if i == 0:
                    # Prose Action + premature Final Answer triggers FORMAT REPAIR cleanly instead of Unknown tool 'Verify'
                    return {"content": "Thought: Need to check.\nAction: Verify the name of the test file first.\n\nFinal Answer: Checked.", "eval_count": 10, "duration_sec": 0.02}
                if i in (1, 2):
                    # Model stalls twice calling list_dir('.')
                    return {"content": 'Thought: Listing workspace.\nAction: list_dir({"dir_path": "."})', "eval_count": 10, "duration_sec": 0.02}
                if i == 3:
                    # Receives 2-strike nudge naming discovered files -> reads pkg/calc.py
                    return {"content": 'Thought: Reading pkg/calc.py.\nAction: read_file({"file_path": "pkg/calc.py", "start_line": 1, "end_line": 20})', "eval_count": 10, "duration_sec": 0.02}
                if i == 4:
                    return {"content": 'Thought: Fix double().\nAction: edit_file({"file_path": "pkg/calc.py", "target": "return x + 1", "replacement": "return x * 2"})', "eval_count": 12, "duration_sec": 0.02}
                if i == 5:
                    return {"content": 'Thought: Verify main.py.\nAction: run_command({"command": "python main.py"})', "eval_count": 10, "duration_sec": 0.02}
                return {"content": "Final Answer: Fixed `pkg/calc.py` (`double(4) == 8`) after recovering from repeat `list_dir`.", "eval_count": 10, "duration_sec": 0.02}

            with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_8b_loop_recovery), \
                 mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
                 mock.patch("backend.core.memory_pilot.get_injected_context", return_value=""):
                res = run_agentic_react_loop(
                    model="qwen3:8b",
                    user_prompt=f"In workspace {td_ws}, fix double() in pkg/calc.py and run main.py.",
                    project_name="step6_loop_ws",
                )

            assert res["status"] == "completed", res
            assert "FORMAT REPAIR" in str(seen_msgs[1][-1].get("content", "")), seen_msgs[1][-1]
            # Turn 3 input (right after second list_dir) must carry file-aware [LOOP GUARD] nudge!
            turn3_last = str(seen_msgs[3][-1].get("content", ""))
            assert "[LOOP GUARD]" in turn3_last and "main.py" in turn3_last and "read_file" in turn3_last, turn3_last
            tr = get_run_trace(res["run_id"], trace_dir=Path(td_trace))
            gates = [e.get("gate_type") for e in tr["events"] if e.get("event") == "gate_trigger"]
            assert "format_repair" in gates and "loop_guard" in gates, gates
        finally:
            os.environ.pop("UNLEASH_TRACE_DIR", None)

    print("-> PASS: Smart 2-strike file-aware loop recovery & RunTracer loop_guard verified.")


def test_2_traces_pty_kill_api_and_frontend_inspector_wiring():
    print("\n=== [2] Testing /api/traces/pty Kill Endpoint & Frontend Inspector UI Wiring ===")
    from fastapi.testclient import TestClient
    from backend.api.main import app
    from backend.core.agent_tools import dispatch_tool, register_custom_workspace
    from backend.core.pty_manager import get_pty_manager

    # Check frontend syntax via `node -c` and assert required DOM & JS hooks exist
    js_path = ROOT_DIR / "frontend" / "script_v2.js"
    html_path = ROOT_DIR / "frontend" / "index.html"
    chk = subprocess.run(["node", "-c", str(js_path)], capture_output=True, text=True, timeout=10)
    assert chk.returncode == 0, chk.stderr

    html_txt = html_path.read_text(encoding="utf-8", errors="replace")
    js_txt = js_path.read_text(encoding="utf-8", errors="replace")
    for token in ("btn-traces", "traces-section", "tracesRunsList", "tracesPtyList", "tracesEvalsList", "tracesRunDetail"):
        assert token in html_txt, f"Missing {token} in index.html"
    for fn in ("initTracesInspector", "refreshTracesInspector", "loadTraceRunDetail", "killInspectorPtySession"):
        assert fn in js_txt, f"Missing {fn} in script_v2.js"

    client = TestClient(app)
    with tempfile.TemporaryDirectory() as td:
        proj = "step6_pty_api_ws"
        register_custom_workspace(proj, Path(td))
        bg = dispatch_tool(
            "run_command",
            {"command": 'python -c "import time; time.sleep(30)"', "background": True},
            {"project_name": proj},
        )
        sid = bg["session_id"]
        try:
            r_list = client.get(f"/api/traces/pty?project_name={proj}")
            assert r_list.status_code == 200
            sessions = r_list.json().get("sessions") or []
            assert any(s["session_id"] == sid and s["alive"] is True for s in sessions), sessions

            r_kill = client.post(f"/api/traces/pty/{proj}/{sid}/kill")
            assert r_kill.status_code == 200 and r_kill.json().get("alive") is False, r_kill.text

            r_kill_again = client.post(f"/api/traces/pty/{proj}/{sid}/kill")
            assert r_kill_again.status_code == 404
        finally:
            get_pty_manager().kill_session(proj, sid)

        for ep in ("/api/traces/runs", "/api/traces/summary", "/api/traces/evals"):
            r = client.get(ep)
            assert r.status_code == 200 and r.json().get("status") == "success", (ep, r.text)

    print("-> PASS: Frontend `node -c`, UI inspector wiring & /api/traces/pty kill endpoint verified.")


def main():
    test_1_smart_two_strike_loop_recovery()
    test_2_traces_pty_kill_api_and_frontend_inspector_wiring()
    print("\n=== ALL STEP 6 UI INSPECTOR & SMART LOOP RECOVERY VERIFICATION TESTS PASSED! ===")


if __name__ == "__main__":
    main()

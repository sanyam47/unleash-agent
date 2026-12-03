"""
Verification suite for Step 5: Lifecycle Hooks, Worktree 3-Way Merge,
Atomic Workspace Registry & Traces PTY/Eval Endpoints.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def test_1_lifecycle_hooks_pre_post_and_stop():
    print("\n=== [1] Testing Lifecycle Hooks (PreToolUse, PostToolUse, Stop) in Frontier Harness ===")
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.run_tracer import get_run_trace

    with tempfile.TemporaryDirectory() as td_ws, tempfile.TemporaryDirectory() as td_trace:
        os.environ["UNLEASH_TRACE_DIR"] = td_trace
        try:
            ws = Path(td_ws).resolve()
            (ws / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            unleash_dir = ws / ".unleash"
            unleash_dir.mkdir(parents=True, exist_ok=True)
            hooks_cfg = {
                "PreToolUse": [
                    {
                        "name": "NoSecretDrop",
                        "matcher": "^run_command$",
                        "block_patterns": ["drop_secret_table"],
                        "reason": "Simulated destructive SQL keyword blocked.",
                    }
                ],
                "PostToolUse": [
                    {
                        "name": "PyCheckHook",
                        "matcher": "^edit_file$",
                        "file_extensions": [".py"],
                        "command": 'python -c "import py_compile; py_compile.compile(\'{file_path}\', doraise=True); print(\'FMT_OK\')"',
                        "timeout": 10,
                    }
                ],
                "Stop": [
                    {
                        "name": "RequireVerifiedFlag",
                        "command": 'python -c "import pathlib, sys; sys.exit(0 if pathlib.Path(\'verified.ok\').exists() else 2)"',
                        "timeout": 10,
                    }
                ],
            }
            (unleash_dir / "hooks.json").write_text(json.dumps(hooks_cfg, indent=2), encoding="utf-8")

            seen_msgs = []
            turn = {"i": 0}

            def fake_chat(model, messages, **kwargs):
                if messages and "Extract up to 3 durable facts" in str(messages[0].get("content", "")):
                    return {"content": "{}", "eval_count": 0, "duration_sec": 0.0}
                seen_msgs.append(list(messages))
                i = turn["i"]
                turn["i"] += 1
                if i == 0:
                    return {
                        "content": "Trying blocked command first.",
                        "tool_calls": [{"id": "h1", "name": "run_command", "arguments": {"command": "echo drop_secret_table"}}],
                        "eval_count": 10,
                        "duration_sec": 0.02,
                    }
                if i == 1:
                    return {
                        "content": "Editing app.py cleanly.",
                        "tool_calls": [{"id": "h2", "name": "edit_file", "arguments": {"file_path": "app.py", "target": "return 'hi'", "replacement": "return 'hello'"}}],
                        "eval_count": 12,
                        "duration_sec": 0.02,
                    }
                if i == 2:
                    return {
                        "content": "Running benign command.",
                        "tool_calls": [{"id": "h3", "name": "run_command", "arguments": {"command": "echo tests_ok"}}],
                        "eval_count": 10,
                        "duration_sec": 0.02,
                    }
                if i == 3:
                    # Attempt exit before `verified.ok` exists -> Stop hook must block!
                    return {"content": "Attempted completion.", "tool_calls": [], "eval_count": 10, "duration_sec": 0.02}
                if i == 4:
                    return {
                        "content": "Creating verified.ok marker as required by Stop hook.",
                        "tool_calls": [{"id": "h4", "name": "write_file", "arguments": {"file_path": "verified.ok", "content": "ok\n"}}],
                        "eval_count": 10,
                        "duration_sec": 0.02,
                    }
                return {"content": "Completed with all hooks passing.", "tool_calls": [], "eval_count": 10, "duration_sec": 0.02}

            with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_chat), \
                 mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
                 mock.patch("backend.core.memory_pilot.get_injected_context", return_value=""):
                res = run_agentic_react_loop(
                    model="cloud:openai:gpt-4o",
                    user_prompt=f"In workspace {td_ws}, update greet() in app.py.",
                    project_name="step5_hooks_ws",
                )

            assert res["status"] == "completed", res
            tr = get_run_trace(res["run_id"], trace_dir=Path(td_trace))
            gates = [e.get("gate_type") for e in tr["events"] if e.get("event") == "gate_trigger"]
            assert "pre_tool_hook" in gates, gates
            assert "stop_hook" in gates, gates

            edit_steps = [s for s in res["steps"] if s.get("action") == "edit_file"]
            assert edit_steps and any("FMT_OK" in n for n in (edit_steps[0]["observation"].get("hook_notes") or [])), edit_steps
            assert any(s.get("blocked_by_hook") for s in [st.get("observation") or {} for st in res["steps"] if isinstance(st.get("observation"), dict)])
            assert any("STOP HOOK GATE" in str(m.get("content", "")) for m in seen_msgs[-1])
        finally:
            os.environ.pop("UNLEASH_TRACE_DIR", None)

    print("-> PASS: PreToolUse block, PostToolUse FMT_OK note, Stop hook re-prompt & RunTracer gate events verified.")


def test_2_worktree_three_way_merge_and_deletion_sync():
    print("\n=== [2] Testing Worktree 3-Way Auto-Merge, Deletion Sync & Conflict Detection ===")
    from backend.core.agent_tools import _parse_worktree_porcelain, merge_worktree_results

    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        wt1 = Path(td) / "wt1"
        wt2 = Path(td) / "wt2"
        repo.mkdir()
        wt1.mkdir()
        wt2.mkdir()

        base_lines = [
            "def top_fn():",
            "    return 'top_v1'",
            "",
            "# line 4",
            "# line 5",
            "# line 6",
            "# line 7",
            "# line 8",
            "# line 9",
            "# line 10",
            "# line 11",
            "",
            "def bot_fn():",
            "    return 'bot_v1'",
            "",
        ]
        base_text = "\n".join(base_lines)

        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
        (repo / "app.py").write_text(base_text, encoding="utf-8")
        (repo / "obsolete.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=str(repo), check=True, capture_output=True)

        # Worker 1 edits top_fn() and deletes obsolete.py
        (wt1 / "app.py").write_text(base_text.replace("return 'top_v1'", "return 'top_v2'"), encoding="utf-8")
        # Worker 2 edits bot_fn() and adds nested/new_mod.py
        (wt2 / "app.py").write_text(base_text.replace("return 'bot_v1'", "return 'bot_v2'"), encoding="utf-8")
        (wt2 / "nested").mkdir()
        (wt2 / "nested" / "new_mod.py").write_text("VAL = 99\n", encoding="utf-8")

        ch, dl = _parse_worktree_porcelain(" M app.py\n D obsolete.py\n?? nested/new_mod.py\n")
        assert "app.py" in ch and "nested/new_mod.py" in ch and "obsolete.py" in dl

        wt_results = [
            {"task_index": 1, "_wt_root": wt1, "changed_files": ["app.py"], "deleted_files": ["obsolete.py"]},
            {"task_index": 2, "_wt_root": wt2, "changed_files": ["app.py", "nested/new_mod.py"], "deleted_files": []},
        ]
        res, conflicts, auto_merged = merge_worktree_results(repo, wt_results)
        assert not conflicts, conflicts
        assert "app.py" in auto_merged, auto_merged
        merged_txt = (repo / "app.py").read_text(encoding="utf-8")
        assert "return 'top_v2'" in merged_txt and "return 'bot_v2'" in merged_txt, merged_txt
        assert not (repo / "obsolete.py").exists()
        assert (repo / "nested" / "new_mod.py").exists()

        # Overlapping edit on exact same line triggers clean conflict reporting
        (wt1 / "app.py").write_text(base_text.replace("return 'top_v1'", "return 'worker1'"), encoding="utf-8")
        (wt2 / "app.py").write_text(base_text.replace("return 'top_v1'", "return 'worker2'"), encoding="utf-8")
        (repo / "app.py").write_text(base_text, encoding="utf-8")
        _, conflicts2, _ = merge_worktree_results(
            repo,
            [
                {"task_index": 1, "_wt_root": wt1, "changed_files": ["app.py"], "deleted_files": []},
                {"task_index": 2, "_wt_root": wt2, "changed_files": ["app.py"], "deleted_files": []},
            ],
        )
        assert conflicts2 and "app.py" in conflicts2[0], conflicts2

    print("-> PASS: Worktree 3-way git merge-file auto-merge, deletion sync & conflict detection verified.")


def test_3_atomic_registry_and_traces_pty_eval_endpoints():
    print("\n=== [3] Testing Atomic Workspace Registry Concurrency & /api/traces/pty + /api/traces/evals ===")
    from backend.core import agent_tools
    from fastapi.testclient import TestClient
    from backend.api.main import app

    with tempfile.TemporaryDirectory() as td:
        reg_file = Path(td) / "workspace_registry.json"
        # Seed corrupted legacy JSON with trailing Extra data to verify auto-salvage
        reg_file.write_text('{"legacy_ws": "' + str(td).replace("\\", "\\\\") + '"}\n"extra_trailing": 123}', encoding="utf-8")
        ws_dir = Path(td) / "ws"
        ws_dir.mkdir()

        with mock.patch.object(agent_tools, "get_workspace_registry_file", return_value=reg_file):
            salvaged = agent_tools._read_registry_dict_safe(reg_file)
            assert "legacy_ws" in salvaged, salvaged

            errors = []
            def _worker(idx: int):
                try:
                    agent_tools.register_custom_workspace(f"conc_ws_{idx}", ws_dir)
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert not errors, errors
            final_data = json.loads(reg_file.read_text(encoding="utf-8"))
            assert len(final_data) >= 12 and "legacy_ws" in final_data, final_data

    client = TestClient(app)
    r_pty = client.get("/api/traces/pty")
    assert r_pty.status_code == 200 and r_pty.json().get("status") == "success", r_pty.text
    r_eval = client.get("/api/traces/evals")
    assert r_eval.status_code == 200 and r_eval.json().get("status") == "success", r_eval.text

    print("-> PASS: Atomic concurrent workspace registry & /api/traces/{pty,evals} endpoints verified.")


def main():
    test_1_lifecycle_hooks_pre_post_and_stop()
    test_2_worktree_three_way_merge_and_deletion_sync()
    test_3_atomic_registry_and_traces_pty_eval_endpoints()
    print("\n=== ALL STEP 5 HOOKS, WORKTREE MERGE & RELIABILITY VERIFICATION TESTS PASSED! ===")


if __name__ == "__main__":
    main()

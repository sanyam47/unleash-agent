"""Verification suite for Upgrade #5:
- Exact BPE token counting via tiktoken + provider-calibrated prompt deltas
- Decoupled FastAPI cold-startup (no torch/transformers/sentence_transformers in main process)
- Isolated EmbeddingWorkerClient subprocess lifecycle
- Shared SubagentBoard artifact sharing + dependency-DAG wave orchestration in run_subagent_tasks
- Frontier 14-tool schema invariant preserved
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def test_exact_token_budget_and_compaction() -> None:
    from backend.core.agent_engine import compact_frontier_messages
    from backend.core.token_budget import count_messages_tokens, count_text_tokens

    t_simple = count_text_tokens("def verify_jwt_token(token: str) -> bool:\n    return True\n", model="gpt-4o")
    assert t_simple >= 8, f"Expected real tiktoken count >= 8, got {t_simple}"

    msgs = [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": "Inspect the project cleanly."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"file_path": "a.py"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "x = 1\n" * 600},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "name": "read_file", "arguments": {"file_path": "b.py"}}]},
        {"role": "tool", "tool_call_id": "c2", "name": "read_file", "content": "y = 2\n" * 600},
        {"role": "assistant", "content": "All checked cleanly."},
    ]
    res_tik = count_messages_tokens(msgs, model="cloud:openai:gpt-4o")
    assert res_tik["source"] == "tiktoken", res_tik
    assert res_tik["total_tokens"] > 2000, res_tik

    # Provider calibration: if provider reported 3200 prompt tokens at len(msgs)-1, total includes delta
    res_cal = count_messages_tokens(
        msgs,
        model="cloud:gemini:gemini-3.5-flash",
        last_provider_prompt_tokens=3200,
        last_provider_msg_count=len(msgs) - 1,
    )
    assert res_cal["source"] == "provider+tiktoken" and res_cal["total_tokens"] >= 3200, res_cal

    compacted = compact_frontier_messages(
        msgs,
        context_window=3000,
        steps=[{"step": 1, "action": "read_file", "args": {"file_path": "a.py"}, "status": "success"}],
        project_name="tok_test",
        keep_recent_messages=2,
        model="gpt-4o",
    )
    assert len(compacted) < len(msgs), f"Expected compaction under tight budget, got {len(compacted)}/{len(msgs)}"
    print(f"[OK] Exact token_budget ({res_tik['source']}={res_tik['total_tokens']} tok, provider_cal={res_cal['total_tokens']} tok) & compaction passed")


def test_fast_decoupled_api_startup_and_embedding_worker() -> None:
    code = (
        "import sys, time; "
        "t0 = time.perf_counter(); "
        "import backend.api.main; "
        "dt = time.perf_counter() - t0; "
        "heavy = [m for m in ('torch', 'transformers', 'sentence_transformers', 'unsloth') if m in sys.modules]; "
        "print(f'import_sec={dt:.2f} heavy={heavy}'); "
        "assert not heavy, f'Heavy ML libs loaded into API startup: {heavy}'; "
        "assert dt < 12.0, f'API import still slow: {dt:.2f}s'"
    )
    p = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"Startup check failed:\n{p.stdout}\n{p.stderr}"
    print(f"[OK] Decoupled API startup verified ({p.stdout.strip()})")

    from backend.core.embedding_worker import EmbeddingWorkerClient

    worker = EmbeddingWorkerClient()
    try:
        pong = worker.ping()
        assert pong and pong.get("ok") is True, pong
        assert pong.get("pid") != os.getpid(), f"Expected separate worker PID, got same PID {os.getpid()}"
        print(f"[OK] Isolated EmbeddingWorkerClient subprocess verified (worker_pid={pong.get('pid')} != main_pid={os.getpid()})")
    finally:
        worker.shutdown()


def test_shared_subagent_board_and_dag_waves() -> None:
    from backend.core.agent_tools import dispatch_tool, get_tool_schemas, register_custom_workspace
    from backend.core.subagent_board import get_subagent_board, reset_subagent_board

    assert len(get_tool_schemas("frontier")) == 14
    pro_names = {t["name"] for t in get_tool_schemas("frontier_pro")}
    assert "board_publish_artifact" in pro_names and "board_read_board" in pro_names

    with tempfile.TemporaryDirectory() as td:
        proj = "step9_board_ws"
        reset_subagent_board(proj)
        register_custom_workspace(proj, Path(td))

        pub = dispatch_tool(
            "board_publish_artifact",
            {"name": "spec_v1", "content": "endpoint: /v1/orders", "artifact_type": "text", "note": "Spec ready"},
            {"project_name": proj},
        )
        assert pub["status"] == "success" and pub["artifact"]["name"] == "spec_v1", pub

        rb = dispatch_tool("board_read_board", {"artifact_name": "spec_v1"}, {"project_name": proj})
        assert rb["status"] == "success" and "orders" in rb["artifact"]["content"], rb

        exec_order = []
        seen_prompts = {}

        def _fake_subagent_loop(**kwargs):
            prompt = kwargs["user_prompt"]
            if "StepDesign" in prompt:
                exec_order.append("design")
                seen_prompts["design"] = prompt
                return {"status": "completed", "reply": "DESIGN_DONE: schema fields id,total", "steps": [{}], "created_files": ["schema.json"]}
            if "StepImplA" in prompt:
                exec_order.append("impl_a")
                seen_prompts["impl_a"] = prompt
                return {"status": "completed", "reply": "IMPL_A_DONE", "steps": [{}], "created_files": ["api.py"]}
            exec_order.append("verify")
            seen_prompts["verify"] = prompt
            return {"status": "completed", "reply": "VERIFY_DONE", "steps": [{}], "created_files": []}

        with mock.patch("backend.core.agent_engine.run_agentic_react_loop", side_effect=_fake_subagent_loop):
            dag_res = dispatch_tool(
                "run_subagent_tasks",
                {
                    "tasks": [
                        {"id": "verify", "task": "StepVerify all outputs", "depends_on": ["impl_a"]},
                        {"id": "design", "task": "StepDesign data schema", "depends_on": []},
                        {"id": "impl_a", "task": "StepImplA write api", "depends_on": ["design"]},
                    ],
                    "parallel": False,
                },
                {"project_name": proj, "model": "cloud:openai:gpt-4o"},
            )

        assert dag_res["status"] == "success" and exec_order == ["design", "impl_a", "verify"], (dag_res, exec_order)
        assert "DESIGN_DONE" in seen_prompts["impl_a"] and "spec_v1" in seen_prompts["impl_a"], seen_prompts["impl_a"]
        assert "IMPL_A_DONE" in seen_prompts["verify"], seen_prompts["verify"]
        snap = dag_res["board_snapshot"]
        assert all(t["status"] == "completed" for t in snap["tasks"]), snap

        # Test failed dependency blocks downstream task cleanly
        reset_subagent_board(proj)
        board = get_subagent_board(proj)
        board.upsert_task("up", "Upstream broken", depends_on=[])
        board.upsert_task("down", "Downstream blocked", depends_on=["up"])
        board.update_task_status("up", "failed", "Boom")
        ready = board.ready_tasks()
        assert ready == [] and board.get_task("down").status == "blocked"
        print("[OK] Shared SubagentBoard artifacts, DAG wave ordering & upstream blocking passed")


if __name__ == "__main__":
    test_exact_token_budget_and_compaction()
    test_fast_decoupled_api_startup_and_embedding_worker()
    test_shared_subagent_board_and_dag_waves()
    print("\nALL UPGRADE #5 TOKEN BUDGET, STARTUP & SUBAGENT BOARD CHECKS PASSED!")

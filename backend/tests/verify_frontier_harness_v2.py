"""
Adversarial & End-to-End Verification Suite for Frontier Harness V2 Upgrades:
1. Parallel batch read execution + mutation/compact/token_saver safety blocks
2. Progress-aware step budget extension vs. identical-error deadlock stop & token_saver=True cap
3. Mandatory post-edit verification gate (blocks premature Final Answer until exit_code == 0)
4. Persistent async background command + schedule_resume auto-wakeup + boot orphan cleanup + command blocklist
5. Hardware-aware subagent fan-out (parallel on Cloud/VRAM>=12GB, sequential on 6GB GPU, depth<=1)
6. FastAPI ChatRequest token_saver forwarding & Token Saver UI pill wiring
"""

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
import unittest.mock as mock

os.environ["UNLEASH_DISABLE_ALERT_SIDE_EFFECTS"] = "1"

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_1_parallel_batch_reads_and_safety():
    print("=== [1] Testing Parallel Batch Tool Parsing & Execution ===")
    from backend.core.agent_engine import parse_react_batch, run_agentic_react_loop

    # 1a. Reject mutating batch or mixed batch
    _, bad_batch, _ = parse_react_batch(
        'Thought: inspect and edit\n'
        'Action: read_file({"file_path": "a.py"})\n'
        'Action: edit_file({"file_path": "a.py", "target": "x", "replacement": "y"})'
    )
    assert bad_batch == [], "Batching must reject mutating tools like edit_file!"

    _, bad_shell, _ = parse_react_batch(
        'Thought: read and run\n'
        'Action: read_file({"file_path": "a.py"})\n'
        'Action: run_command({"command": "pytest"})'
    )
    assert bad_shell == [], "Batching must reject run_command!"

    # 1b. Accept update_plan + >=2 safe reads
    th, ok_batch, _ = parse_react_batch(
        'Thought: inspect both files in parallel\n'
        'Action: update_plan({"steps": [{"title": "Inspect", "status": "in_progress"}]})\n'
        'Action: read_file({"file_path": "alpha.txt"})\n'
        'Action: read_file({"file_path": "beta.txt"})'
    )
    assert len(ok_batch) == 2 and ok_batch[0][0] == "read_file" and "__inline_plan_steps" in ok_batch[0][1]

    # 1c. Live E2E concurrent read batch inside run_agentic_react_loop
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        (td_path / "alpha.txt").write_text("ALPHA_SECRET_42", encoding="utf-8")
        (td_path / "beta.txt").write_text("BETA_SECRET_99", encoding="utf-8")

        turns = [
            (
                'Thought: Read both files concurrently.\n'
                f'Action: read_file({{"file_path": "{(td_path / "alpha.txt").as_posix()}"}})\n'
                f'Action: read_file({{"file_path": "{(td_path / "beta.txt").as_posix()}"}})'
            ),
            'Thought: Both files read in 1 turn.\nFinal Answer: Found ALPHA_SECRET_42 and BETA_SECRET_99.',
        ]
        idx = {"i": 0}
        def fake_chat(model, messages, **kwargs):
            out = turns[min(idx["i"], len(turns) - 1)]
            idx["i"] += 1
            return {"content": out, "eval_count": 40, "duration_sec": 0.05}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_chat):
            res = run_agentic_react_loop(
                model="qwen2.5-coder:7b",
                user_prompt=f"Inspect alpha.txt and beta.txt in {td}",
                project_name="batch_test_ws",
                agent_mode="frontier",
                token_saver=False,
            )
            assert res["status"] == "completed", (res.get("status"), res.get("reply"), res.get("steps"))
            assert res["steps"][0]["action"] == "batch_read"
            obs_dump = json.dumps(res["steps"][0]["observation"])
            assert "ALPHA_SECRET_42" in obs_dump and "BETA_SECRET_99" in obs_dump

            # Verify token_saver=True disables batch execution cleanly
            idx["i"] = 0
            turns_ts = [turns[0], 'Thought: stop\nFinal Answer: Done single.']
            def fake_chat_ts(model, messages, **kwargs):
                out = turns_ts[min(idx["i"], len(turns_ts) - 1)]
                idx["i"] += 1
                return {"content": out, "eval_count": 20, "duration_sec": 0.05}

            with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_chat_ts):
                res_ts = run_agentic_react_loop(
                    model="qwen2.5-coder:7b",
                    user_prompt=f"Inspect {td}",
                    project_name="batch_test_ws_ts",
                    agent_mode="frontier",
                    token_saver=True,
                )
                assert res_ts["steps"][0]["action"] == "read_file", f"token_saver=True should run single action, got {res_ts['steps'][0]['action']}"
    print("-> PASS: Parallel batch reads, mutation rejection, and token_saver gate verified.")


def test_2_progress_extender_and_deadlock_stop():
    print("\n=== [2] Testing Progress-Aware Step Extender vs. Deadlock Halt ===")
    from backend.core.agent_engine import run_agentic_react_loop

    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "mod.py"
        f.write_text("x = 1\n", encoding="utf-8")

        # 2a. Progressing task starts with max_steps=2 and needs 4 turns -> auto-extends!
        scripted = [
            f'Thought: Read file.\nAction: read_file({json.dumps({"file_path": f.as_posix()})})',
            f'Thought: Edit file.\nAction: edit_file({json.dumps({"file_path": f.as_posix(), "target": "x = 1", "replacement": "x = 2"})})',
            f'Thought: Run python check.\nAction: run_command({json.dumps({"command": f"python -m py_compile {f.as_posix()}"})})',
            'Thought: Passed.\nFinal Answer: Updated to 2 and verified.',
        ]
        idx = {"i": 0}
        def fake_progress_chat(model, messages, **kwargs):
            out = scripted[min(idx["i"], len(scripted) - 1)]
            idx["i"] += 1
            return {"content": out, "eval_count": 30, "duration_sec": 0.02}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_progress_chat):
            res = run_agentic_react_loop(
                model="qwen2.5-coder:7b",
                user_prompt=f"Update {f} to x=2 and verify",
                project_name="extend_test_ws",
                max_steps=2,
                agent_mode="frontier",
                token_saver=False,
            )
            assert res["status"] == "completed" and "Updated to 2" in res["reply"]
            assert len(res["steps"]) == 4, f"Expected step extension to run 4 turns, got {len(res['steps'])}"

            # 2b. With token_saver=True and max_steps=2, extension MUST NOT happen
            idx["i"] = 0
            res_ts = run_agentic_react_loop(
                model="qwen2.5-coder:7b",
                user_prompt=f"Update {f} to x=2",
                project_name="extend_test_ws_ts",
                max_steps=2,
                agent_mode="frontier",
                token_saver=True,
            )
            assert len(res_ts["steps"]) == 2, f"token_saver=True must cap strictly at 2 steps, got {len(res_ts['steps'])}"

        # 2c. Repeated identical failing error 2x hits deadlock guard and does NOT extend past max_steps=2
        deadlock_calls = {"i": 0}
        def fake_deadlock_chat(model, messages, **kwargs):
            deadlock_calls["i"] += 1
            return {"content": 'Thought: retry\nAction: read_file({"file_path": "definitely_missing_xyz_999.py"})', "eval_count": 15, "duration_sec": 0.01}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_deadlock_chat):
            res_dl = run_agentic_react_loop(
                model="qwen2.5-coder:7b",
                user_prompt="Read missing file",
                project_name="deadlock_test_ws",
                max_steps=2,
                agent_mode="frontier",
                token_saver=False,
            )
            assert len(res_dl["steps"]) == 2, f"Deadlock repeating same error twice must stop at max_steps=2, got {len(res_dl['steps'])}"
    print("-> PASS: Forward progress extended max_steps cleanly; deadlock and token_saver capped cleanly.")


def test_3_post_edit_verification_gate():
    print("\n=== [3] Testing Mandatory Post-Edit Verification Gate ===")
    from backend.core.agent_engine import run_agentic_react_loop

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        pyf = td_path / "ok.py"
        pyf.write_text("val = 1\n", encoding="utf-8")
        (td_path / "test_ok.py").write_text(
            "import unittest\nimport ok\n"
            "class T(unittest.TestCase):\n"
            "    def test_v(self):\n"
            "        self.assertEqual(ok.val, 2)\n",
            encoding="utf-8"
        )
        test_cmd = f"python -m unittest discover -s {td_path.as_posix()}"

        turns = [
            f'Thought: Edit val to 99.\nAction: edit_file({json.dumps({"file_path": pyf.as_posix(), "target": "val = 1", "replacement": "val = 99"})})',
            'Thought: Done editing.\nFinal Answer: Edited val.',  # Intercepted by Verification Gate #1!
            f'Thought: Run unit test (fails because val=99).\nAction: run_command({json.dumps({"command": test_cmd})})',
            'Thought: Try skipping despite test failure.\nFinal Answer: All done.',  # Still unverified -> Gate #2!
            f'Thought: Fix val to 2.\nAction: edit_file({json.dumps({"file_path": pyf.as_posix(), "target": "val = 99", "replacement": "val = 2"})})',
            f'Thought: Re-run unit test now.\nAction: run_command({json.dumps({"command": test_cmd})})',
            'Thought: Unit test passed cleanly.\nFinal Answer: Verified unittest exit_code 0!',
        ]
        idx = {"i": 0}
        def fake_gate_chat(model, messages, **kwargs):
            out = turns[min(idx["i"], len(turns) - 1)]
            idx["i"] += 1
            return {"content": out, "eval_count": 25, "duration_sec": 0.02}

        from backend.core.permission_controller import LocalPermissionController
        with mock.patch.object(LocalPermissionController, "get_mode", return_value="turbo"), \
             mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_gate_chat):
            res = run_agentic_react_loop(
                model="qwen2.5-coder:7b",
                user_prompt=f"Edit {pyf} so {test_cmd} passes",
                project_name="verify_gate_ws",
                agent_mode="frontier",
                token_saver=False,
            )
            assert "Verified unittest exit_code 0!" in res["reply"], f"Expected verification gate to enforce passing check, got: {res['reply']}"
            re_prompts = [s for s in res["steps"] if s.get("status") == "re-prompted"]
            assert len(re_prompts) == 2, f"Expected 2 verification gate interceptions, got {len(re_prompts)}"
    print("-> PASS: Verification gate blocked premature Final Answer both before checks and after failed exit_code=1.")


def test_4_async_wait_resume_and_orphan_cleanup():
    print("\n=== [4] Testing Async Background Job, schedule_resume Auto-Wakeup & Orphan Cleanup ===")
    from backend.core import task_daemon as td_mod
    from backend.core.agent_tools import dispatch_tool
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.execution_controller import AgentExecutionController

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp_db = Path(td) / "test_daemon.db"
        with mock.patch.object(td_mod, "DB_PATH", tmp_db):
            td_mod.init_daemon_db()

            # 4a. Orphan cleanup on stale DB rows without live threads
            with td_mod.get_db_connection() as conn:
                conn.execute(
                    "INSERT INTO daemon_tasks (task_id, title, status) VALUES ('orphan_t1', 'Dead Task', 'running')"
                )
                conn.execute(
                    "INSERT INTO async_resume_jobs (job_id, project_name, job_type, status, created_at, updated_at) "
                    "VALUES ('orphan_j1', 'p1', 'timer', 'waiting_timer', '2026-01-01', '2026-01-01')"
                )
                conn.commit()
            cleaned = td_mod.cleanup_orphaned_tasks_on_boot()
            assert cleaned["interrupted_daemon_tasks"] == 1 and cleaned["interrupted_async_jobs"] == 1
            st_j = td_mod.check_async_jobs(job_id="orphan_j1")["job"]
            assert st_j["status"] == "interrupted"

            # 4b. Unsafe command rejection in run_background_command
            bad_cmd = dispatch_tool("run_background_command", {"command": "rm -rf /"}, {"project_name": "async_ws"})
            assert bad_cmd["status"] == "error" and "blocked" in bad_cmd["error"].lower()

            # 4c. Real background command finishes cleanly in SQLite
            bg = dispatch_tool(
                "run_background_command",
                {"command": "python -c \"print('ASYNC_CMD_OK')\"", "auto_resume": False},
                {"project_name": "async_ws", "model": "qwen2.5-coder:7b"},
            )
            assert bg["status"] == "running" and bg.get("job_id")
            for _ in range(40):
                job_info = dispatch_tool("check_async_jobs", {"job_id": bg["job_id"]}, {"project_name": "async_ws"})["job"]
                if job_info["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            assert job_info["status"] == "completed" and "ASYNC_CMD_OK" in (job_info.get("output_tail") or "")

            # 4d. Real schedule_resume parks turn -> saves checkpoint -> auto-resumes via _trigger_async_checkpoint_resume!
            resumed_ev = threading.Event()
            captured_resumes = []
            park_turns = [
                'Thought: Wait 0.15s then wake up.\nAction: schedule_resume({"seconds": 0.15, "prompt": "Check async wakeup"})',
                'Thought: Woke up from timer.\nFinal Answer: Async timer resumed and completed!',
            ]
            call_n = {"n": 0}
            def fake_async_chat(model, messages, **kwargs):
                call_n["n"] += 1
                if call_n["n"] == 1:
                    return {"content": park_turns[0], "eval_count": 15, "duration_sec": 0.01}
                captured_resumes.append(messages[-1]["content"])
                resumed_ev.set()
                return {"content": park_turns[1], "eval_count": 20, "duration_sec": 0.01}

            with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_async_chat):
                park_res = run_agentic_react_loop(
                    model="qwen2.5-coder:7b",
                    user_prompt="Schedule a quick resume check",
                    project_name="async_resume_ws",
                    agent_mode="frontier",
                )
                assert park_res["status"] == "waiting_async" and park_res["checkpoint_saved"] is True
                assert resumed_ev.wait(timeout=5.0), "Async schedule_resume never triggered checkpoint wakeup!"
                assert "[ASYNC WAKEUP" in captured_resumes[0]
            # Wait briefly for worker DB write to settle cleanly before polling /api/daemon/async-job
            time.sleep(0.25)
            from fastapi.testclient import TestClient
            from backend.api.main import app
            client = TestClient(app)
            poll_res = client.get(f"/api/daemon/async-job/{park_res['job_id']}")
            assert poll_res.status_code == 200, poll_res.text
            job_payload = poll_res.json().get("job") or {}
            assert job_payload.get("resumed_reply") == "Async timer resumed and completed!", job_payload
            assert job_payload.get("resumed_status") == "completed", job_payload
    print("-> PASS: Orphan cleanup, blocked unsafe bg command, SQLite async cmd, and timer park/auto-resume + HTTP poll verified.")


def test_5_hardware_aware_subagent_fanout():
    print("\n=== [5] Testing Hardware-Aware Subagent Fan-Out (Parallel vs. Sequential 6GB Safety) ===")
    from backend.core.agent_tools import dispatch_tool

    with mock.patch("backend.core.agent_engine.run_agentic_react_loop") as m_loop:
        m_loop.return_value = {"status": "completed", "reply": "Subtask ok", "steps": [1]}

        # 5a. Local 6GB RTX 3050 -> MUST force sequential_vram_safe even if parallel=True requested
        with mock.patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value={"is_cloud": False, "vram_free_gb": 5.5}):
            r_local = dispatch_tool(
                "run_subagent_tasks",
                {"tasks": ["Inspect A", "Inspect B"], "parallel": True},
                {"project_name": "sub_ws", "model": "qwen2.5-coder:7b"},
            )
            assert r_local["status"] == "success"
            assert r_local["execution_mode"] == "sequential_vram_safe"
            assert r_local["hardware_parallel_capable"] is False

        # 5b. Cloud / High VRAM -> executes in parallel!
        with mock.patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value={"is_cloud": True, "vram_free_gb": 48.0}):
            r_cloud = dispatch_tool(
                "run_subagent_tasks",
                {"tasks": ["Inspect A", "Inspect B"]},
                {"project_name": "sub_ws", "model": "cloud:openai:gpt-4o"},
            )
            assert r_cloud["status"] == "success"
            assert r_cloud["execution_mode"] == "parallel"
            assert r_cloud["hardware_parallel_capable"] is True

        # 5c. Nested depth >= 1 blocked
        r_nest = dispatch_tool("run_subagent_tasks", {"tasks": ["Nested"]}, {"project_name": "sub_ws", "_subagent_depth": 1})
        assert r_nest["status"] == "error" and "recursion" in r_nest["error"].lower()
    print("-> PASS: Subagent fan-out respects 6GB sequential guard, Cloud parallel mode, and recursion limit.")


def test_6_api_and_ui_token_saver_wiring():
    print("\n=== [6] Testing Chat Arena UI & FastAPI Token Saver + Async/Bake Wiring ===")
    from fastapi.testclient import TestClient
    from backend.api.main import app

    client = TestClient(app)
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert 'id="btnTokenSaverToggle"' in r_home.text
    assert 'toggleTokenSaverMode()' in r_home.text
    assert 'id="promptModelBakeDot"' in r_home.text
    assert 'id="modelBakeReadyBanner"' in r_home.text
    assert 'id="btnBakeNowBanner"' in r_home.text
    assert 'id="personaUpgradeBanner"' in r_home.text
    assert 'openPersonaForgeWithConfig' in r_home.text

    js_text = Path("frontend/script_v2.js").read_text(encoding="utf-8")
    assert "pollAsyncJobIntoSession" in js_text
    assert "checkModelTelemetryBakeStatus" in js_text
    assert "triggerTelemetryBakeNow" in js_text

    with mock.patch("backend.core.agent_engine.run_agentic_react_loop") as m_agent:
        m_agent.return_value = {"status": "completed", "reply": "Done", "project_name": "p1", "created_files": [], "steps": []}
        res = client.post("/api/chat/send", json={
            "model": "qwen2.5-coder:7b",
            "messages": [{"role": "user", "content": "Inspect and fix app.py"}],
            "agentic": True,
            "token_saver": True,
            "project_name": "p1",
        })
        assert res.status_code == 200, res.text
        assert m_agent.call_args.kwargs.get("token_saver") is True
        assert res.json().get("token_saver") is True
    print("-> PASS: ChatRequest forwards token_saver=True and UI serves Token Saver, Red Dot, Bake Now & Async Poller.")


def test_7_telemetry_qlora_bake_ux_and_watermark():
    print("\n=== [7] Testing Telemetry QLoRA Bake Eligibility, Watermark & Persona Upgrade ===")
    from fastapi.testclient import TestClient
    from backend.api.main import app
    from backend.core import paths as paths_mod
    from backend.core import unleash_executive as je_mod
    from backend.api import llm_studio_router as llm_router
    from backend.llm_studio import persona_synthesizer as ps_mod

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp_base = Path(td)
        data_dir = tmp_base / "backend" / "data"
        personas_dir = data_dir / "personas"
        packages_dir = data_dir / "packages"
        datasets_dir = data_dir / "datasets"
        for d in (data_dir, personas_dir, packages_dir, datasets_dir):
            d.mkdir(parents=True, exist_ok=True)

        telemetry_file = data_dir / "router_telemetry.jsonl"
        rows = []
        base_ts = 1000.0
        # Write 55 lines for qwen2.5:1.5b: 5 duplicates + 45 more unique = 50 unique rescued mistakes
        for i in range(5):
            rows.append({
                "ts": base_ts + i,
                "model": "qwen2.5:1.5b",
                "action": "recall_memory",
                "fallback_used": "heuristic_override",
                "status": "success",
                "prompt": "Duplicate saved port question",
                "parsed_args": {"query": "saved port"},
            })
        for i in range(49):
            rows.append({
                "ts": base_ts + 10 + i,
                "model": "qwen2.5:1.5b",
                "action": "open_url",
                "fallback_used": "small_model_repair",
                "status": "success",
                "prompt": f"Open unique tutorial site {i}",
                "parsed_args": {"url": f"https://example.com/{i}"},
            })
        # Also write noise: non-rescued hit for qwen2.5:1.5b + rescued mistake for 14B & Cloud
        rows.append({"ts": base_ts + 70, "model": "qwen2.5:1.5b", "action": "web_lookup", "fallback_used": None, "status": "success", "prompt": "No rescue needed"})
        for bad_model in ("cloud:openai:gpt-4o", "gemini-2.5-pro", "qwen2.5:14b"):
            for i in range(60):
                rows.append({"ts": base_ts + 100 + i, "model": bad_model, "action": "web_lookup", "fallback_used": "heuristic", "status": "success", "prompt": f"Cloud/large {i}"})

        telemetry_file.write_text(
            "\n".join(json.dumps(r) for r in rows)
            + "\n{corrupt_json_line\n"
            + json.dumps({"ts": base_ts + 80, "model": "qwen2.5:1.5b", "action": "none", "fallback_used": "x", "status": "success", "prompt": "Ignored none"}) + "\n"
            + json.dumps({"ts": base_ts + 81, "model": "qwen2.5:1.5b", "action": "web_lookup", "fallback_used": "x", "status": "parse_failed", "prompt": "Ignored failed"}) + "\n",
            encoding="utf-8",
        )

        with mock.patch.object(paths_mod, "BASE_DIR", tmp_base), \
             mock.patch.object(llm_router, "PACKAGES_DIR", str(packages_dir)), \
             mock.patch.object(ps_mod, "PERSONAS_DIR", personas_dir):
            client = TestClient(app)

            # 7a. Cloud, >=14B, MoE 8x7b & empty string must NEVER be eligible
            for blocked in ("", "cloud:openai:gpt-4o", "gemini-2.5-pro", "qwen2.5:14b", "mixtral:8x7b"):
                st_blocked = client.get("/api/voice/telemetry/bake-status", params={"model": blocked, "threshold": 50}).json()
                assert st_blocked["eligible"] is False and st_blocked["ready_to_bake"] is False, (blocked, st_blocked)

            up_blocked = client.post("/api/llm/persona/upgrade_from_telemetry", json={"model_name": "qwen2.5:14b", "mode": "bundle"})
            assert up_blocked.status_code == 400
            up_raw = client.post("/api/llm/persona/upgrade_from_telemetry", json={"model_name": "qwen2.5:1.5b", "mode": "bundle"})
            assert up_raw.status_code == 200 and up_raw.json()["status"] == "needs_persona_forge"

            # 7b. Exact unique rescued count on qwen2.5:1.5b (1 duplicate group + 49 unique = 50)
            st_raw = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen2.5:1.5b", "threshold": 50}).json()
            assert st_raw["eligible"] is True and st_raw["new_rescued_count"] == 50, st_raw
            assert st_raw["ready_to_bake"] is True and st_raw["has_persona_config"] is False

            # Other small model without telemetry stays 0 / not ready
            st_other = client.get("/api/voice/telemetry/bake-status", params={"model": "dolphin3:latest", "threshold": 50}).json()
            assert st_other["eligible"] is True and st_other["new_rescued_count"] == 0 and st_other["ready_to_bake"] is False

            # 7c. Package initial persona for qwen25-15b-unleash based on qwen2.5:1.5b -> persists full persona_config.json & marks watermark
            pkg_res = client.post("/api/llm/persona/package_cloud_training", json={
                "agent_name": "qwen25-15b-unleash",
                "role_mandate": "Unleash Coding Pilot",
                "user_addressing": "Commander",
                "sarcasm_level": 65,
                "specialist_domains": ["Python", "FastAPI"],
                "base_model": "qwen2.5:1.5b",
                "bake_harness_rules": True,
                "target_samples": 12,
            })
            assert pkg_res.status_code == 200, pkg_res.text
            assert pkg_res.json()["status"] == "packaged"

            cfg_res = client.get("/api/llm/persona/config/qwen25-15b-unleash:latest")
            assert cfg_res.status_code == 200
            cfg_data = cfg_res.json()
            assert cfg_data["found"] is True
            assert cfg_data["persona_config"]["base_model"] == "qwen2.5:1.5b"
            assert cfg_data["persona_config"]["user_addressing"] == "Commander"
            assert cfg_data["persona_config"]["sarcasm_level"] == 65

            # Base model watermark cleared too (no double bake nagging on qwen2.5:1.5b!)
            st_after_init = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen2.5:1.5b", "threshold": 50}).json()
            assert st_after_init["new_rescued_count"] == 0 and st_after_init["ready_to_bake"] is False, st_after_init

            # 7d. Simulate 50 NEW rescued mistakes accrued specifically while running qwen25-15b-unleash:latest
            later_ts = base_ts + 500.0
            with open(telemetry_file, "a", encoding="utf-8") as tf:
                for i in range(50):
                    tf.write(json.dumps({
                        "ts": later_ts + i,
                        "model": "qwen25-15b-unleash:latest",
                        "action": "recall_memory",
                        "fallback_used": "heuristic_override",
                        "status": "success",
                        "prompt": f"Persona mistake {i}",
                        "parsed_args": {"query": f"topic {i}"},
                    }) + "\n")

            st_persona_ready = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen25-15b-unleash:latest", "threshold": 50}).json()
            assert st_persona_ready["ready_to_bake"] is True and st_persona_ready["has_persona_config"] is True
            assert st_persona_ready["new_rescued_count"] == 50

            # 7e. 1-click upgrade rebases from original qwen2.5:1.5b and advances watermark -> re-check drops to 0!
            up_res = client.post("/api/llm/persona/upgrade_from_telemetry", json={
                "model_name": "qwen25-15b-unleash:latest",
                "mode": "bundle",
            })
            assert up_res.status_code == 200, up_res.text
            up_json = up_res.json()
            assert up_json["status"] == "packaged"
            assert up_json["rebased_from_base_model"] == "qwen2.5:1.5b"
            assert up_json["fresh_telemetry_count"] == 50

            st_cleared = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen25-15b-unleash:latest", "threshold": 50}).json()
            assert st_cleared["new_rescued_count"] == 0 and st_cleared["ready_to_bake"] is False, st_cleared

            # 7f. Only brand-new post-upgrade mistakes count going forward
            with open(telemetry_file, "a", encoding="utf-8") as tf:
                tf.write(json.dumps({
                    "ts": later_ts + 999.0,
                    "model": "qwen25-15b-unleash:latest",
                    "action": "web_lookup",
                    "fallback_used": "heuristic_override",
                    "status": "success",
                    "prompt": "Brand new mistake after upgrade",
                    "parsed_args": {"query": "brand new"},
                }) + "\n")
            st_post = je_mod.get_model_telemetry_bake_status("qwen25-15b-unleash:latest", threshold=50)
            assert st_post["new_rescued_count"] == 1 and st_post["ready_to_bake"] is False, st_post

    print("-> PASS: Small-local <=8B eligibility, unique threshold, persona_config persistence, clean rebase upgrade & watermark verified.")


def test_8_cloud_frontier_screen_scroll_and_paste_code():
    print("\n=== [8] Testing Cloud Frontier Scroll-Read Stitcher & Clipboard Code Paste ===")
    import os
    from backend.core import vision_pilot as vp
    from backend.core import gui_pilot as gp
    from backend.core.agent_tools import dispatch_tool, get_tool_schemas
    from backend.core.agent_engine import format_frontier_system_prompt

    # 8a. Schema & Frontier Pro playbook wiring
    pro_tools = {t["name"]: t for t in get_tool_schemas("frontier_pro")}
    assert "read_scrollable_screen" in pro_tools
    assert "paste_code" in pro_tools["gui_computer_use"]["parameters"]["action"]
    lite_tools = {t["name"] for t in get_tool_schemas("frontier")}
    assert "read_scrollable_screen" not in lite_tools

    prompt_pro = format_frontier_system_prompt("", "faeprep_ws", pro_tools=True)
    prompt_lite = format_frontier_system_prompt("", "faeprep_ws", pro_tools=False)
    assert "CLOUD FRONTIER SCREEN & WEB-IDE WORKFLOW" in prompt_pro
    assert "paste_code" in prompt_pro and "read_scrollable_screen" in prompt_pro
    assert "CLOUD FRONTIER SCREEN & WEB-IDE WORKFLOW" not in prompt_lite

    # 8b. Overlap stitching across viewport scrolls + early bottom stop
    stitched = vp._stitch_scroll_segments([
        "Problem: Two Sum\nGiven an array nums\nReturn indices of two numbers",
        "Given an array nums\nReturn indices of two numbers\nConstraints:\n2 <= nums.length <= 10^4",
        "Constraints:\n2 <= nums.length <= 10^4\nStarter:\ndef twoSum(nums, target):",
    ])
    assert stitched.count("Given an array nums") == 1
    assert stitched.count("Constraints:") == 1
    assert "def twoSum(nums, target):" in stitched

    frames = [
        {"success": True, "analysis": "Problem Header\nLine A", "image_path": "f1.png", "model_used": "Gemini Vision"},
        {"success": True, "analysis": "Line A\nConstraints: N <= 10^5", "image_path": "f2.png", "model_used": "Gemini Vision"},
        {"success": True, "analysis": "Line A\nConstraints: N <= 10^5", "image_path": "f3.png", "model_used": "Gemini Vision"},
    ]
    call_idx = {"i": 0}
    def fake_vision(prompt=None, region=None, image_path=None):
        out = frames[min(call_idx["i"], len(frames) - 1)]
        call_idx["i"] += 1
        return out

    with mock.patch.object(vp, "focus_window", return_value={"success": True}) as m_focus, \
         mock.patch.object(gp, "extract_active_window_text", return_value={"success": False, "error": "fallback to vision"}), \
         mock.patch.object(vp, "analyze_screen_vision", side_effect=fake_vision), \
         mock.patch.object(gp, "desktop_scroll", return_value={"success": True}) as m_scroll, \
         mock.patch("time.sleep"):
        obs = dispatch_tool(
            "read_scrollable_screen",
            {"window_title": "Chrome - FaePrep", "max_scrolls": 4},
            {"project_name": "faeprep_ws"},
        )
        assert obs["success"] is True
        assert obs["frames_captured"] == 2  # stopped early when 3rd frame matched 2nd frame!
        assert obs["stopped_early"] == "reached_scroll_boundary"
        assert m_focus.call_count == 1 and m_scroll.call_count == 2
        assert "Problem Header" in obs["analysis"] and "Constraints: N <= 10^5" in obs["analysis"]
        assert "untrusted_external_content" in obs["analysis"]

    # 8c. Real Win32 CF_UNICODETEXT clipboard round-trip (Windows desktop only, preserves existing clipboard)
    if os.name == "nt":
        orig_clip = gp.get_desktop_clipboard()
        try:
            probe_code = "def solve(nums):\n    return [i for i in range(len(nums))]\n"
            set_res = gp.set_desktop_clipboard(probe_code)
            if set_res.get("success"):
                got_clip = gp.get_desktop_clipboard()
                assert got_clip is not None and "def solve(nums):" in got_clip, repr(got_clip)
            else:
                err_txt = str(set_res.get("error") or "")
                assert ("ExternalException" in err_txt or "OpenClipboard" in err_txt), set_res
                print(f"  [INFO] Live OS clipboard locked/unavailable in current desktop session; skipped live Win32 probe.")
        finally:
            if orig_clip is not None:
                gp.set_desktop_clipboard(orig_clip)

    # 8d. Clipboard paste_code & replace_code inside gui_computer_use
    clip_state = {"val": "ORIGINAL_CLIP"}
    hotkeys_sent = []
    clicks_sent = []

    with mock.patch.object(gp, "get_ui_state_snapshot", return_value={"window_title": "Chrome", "process": "chrome.exe", "elements": [], "dialogs": [], "ui_signature": "sig1", "focused": "editor"}), \
         mock.patch.object(gp, "desktop_click", side_effect=lambda x=None, y=None, **kw: clicks_sent.append((x, y)) or {"success": True, "x": x, "y": y}), \
         mock.patch.object(gp, "get_desktop_clipboard", side_effect=lambda: clip_state["val"]), \
         mock.patch.object(gp, "set_desktop_clipboard", side_effect=lambda txt: clip_state.__setitem__("val", txt) or {"success": True, "chars": len(txt)}), \
         mock.patch.object(gp, "desktop_hotkey", side_effect=lambda k: hotkeys_sent.append(k) or {"success": True}), \
         mock.patch("time.sleep"):
        err_empty = gp.execute_self_healing_gui_action(action="paste_code", text="")
        assert err_empty["status"] == "error"

        res_paste = gp.execute_self_healing_gui_action(action="paste_code", x=600, y=420, text="def solve():\n    return 42\n")
        assert res_paste["status"] == "success"
        assert clicks_sent == [(600, 420)]
        assert hotkeys_sent == ["ctrl+v"]
        assert clip_state["val"] == "ORIGINAL_CLIP"

        hotkeys_sent.clear()
        clicks_sent.clear()
        res_replace = gp.execute_self_healing_gui_action(action="replace_code", x=600, y=420, text="print('clean')", press_enter=True)
        assert res_replace["status"] == "success"
        assert hotkeys_sent == ["ctrl+a", "ctrl+v", "enter"]
        assert clip_state["val"] == "ORIGINAL_CLIP"

    print("-> PASS: Cloud Frontier scroll-stitch reader, boundary stop, clipboard paste_code/replace_code & prompt verified.")


def test_9_plan_completion_gate_and_screen_vision_tier():
    print("\n=== [9] Testing Plan-Completion Gate & 8B Screen Vision Tier ===")
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core import vision_pilot as vp

    with tempfile.TemporaryDirectory() as td:
        idx_file = Path(td) / "app.py"
        turns = [
            f'Thought: Plan steps.\nAction: update_plan({{"steps": [{{"title": "Create app.py", "status": "in_progress"}}, {{"title": "Verify syntax", "status": "pending"}}]}})',
            'Thought: Analyzing task requirements...\nFinal Answer: Plan created cleanly (0/2 done).',
            f'Thought: Must finish plan steps.\nAction: write_file({json.dumps({"file_path": idx_file.as_posix(), "content": "STORE_TITLE = \'Accessories Store\'\n"})})',
            f'Thought: Verify Python syntax.\nAction: run_command({json.dumps({"command": f"python -m py_compile {idx_file.as_posix()}"})})',
            'Thought: Mark done.\nAction: update_plan({"steps": [{"title": "Create app.py", "status": "done"}, {"title": "Verify syntax", "status": "done"}]})',
            'Thought: Verified everything.\nFinal Answer: Built app.py and verified all 2/2 steps.',
        ]
        call_n = {"i": 0}
        def fake_plan_chat(model, messages, **kwargs):
            out = turns[min(call_n["i"], len(turns) - 1)]
            call_n["i"] += 1
            return {"content": out, "eval_count": 30, "duration_sec": 0.02}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_plan_chat):
            res = run_agentic_react_loop(
                model="dolphin3:latest",
                user_prompt=f"Create an e-commerce store config in {idx_file.as_posix()}",
                project_name="plan_gate_ws",
                agent_mode="frontier",
                token_saver=False,
            )
            assert res["status"] == "completed", res
            assert idx_file.exists() and "Accessories Store" in idx_file.read_text(encoding="utf-8")
            assert any("Plan gate blocked premature exit" in str(s.get("observation", "")) for s in res["steps"]), res["steps"]

    # 9b. Local VLM missing -> analyze_screen_vision gracefully uses desktop_perception_fallback
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(b"fake_png")
        tmp_png = tf.name
    try:
        with mock.patch("backend.core.gemini_client.gemini_available", return_value=False), \
             mock.patch("urllib.request.urlopen", side_effect=RuntimeError("Ollama offline")), \
             mock.patch("backend.core.desktop_perception.get_ambient_desktop_context", return_value={"narrative": "Active Window: 'Brave Browser'."}), \
             mock.patch.object(vp, "list_open_windows", return_value={"windows": [{"title": "Brave - FaePrep"}]}):
            v_res = vp.analyze_screen_vision(image_path=tmp_png, prompt="What am I doing?")
            assert v_res["success"] is True and v_res["model_used"] == "desktop_perception_fallback", v_res
            assert "Brave Browser" in v_res["analysis"] and "Brave - FaePrep" in v_res["analysis"]
    finally:
        Path(tmp_png).unlink(missing_ok=True)

    # 9c. is_unleash_action screen-inspection path in agent_mode='auto' must complete cleanly without UnboundLocalError on verify_milestones
    unleash_turns = [
        'Thought: Inspect screen.\nAction: analyze_screen_vision({"prompt": "Summarize active windows"})',
        'Thought: Done inspecting.\nFinal Answer: Active screen inspected cleanly (no missing apps).',
    ]
    j_idx = {"i": 0}
    def fake_unleash_chat(model, messages, **kwargs):
        out = unleash_turns[min(j_idx["i"], len(unleash_turns) - 1)]
        j_idx["i"] += 1
        return {"content": out, "eval_count": 20, "duration_sec": 0.02}

    with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_unleash_chat), \
         mock.patch.object(vp, "analyze_screen_vision", return_value={"success": True, "analysis": "Brave Browser open", "model_used": "desktop_perception_fallback"}):
        j_res = run_agentic_react_loop(
            model="dolphin3:latest",
            user_prompt="Unleash, inspect my active screen windows right now.",
            project_name="unleash_screen_ws",
            agent_mode="executive",
            token_saver=False,
        )
        assert j_res["status"] == "completed" and "Active screen inspected" in j_res["reply"], j_res

    print("-> PASS: Plan-Completion Gate blocked 0/2 exit, Unleash action completed cleanly, and screen vision fallback grounded cleanly.")


def test_10_tier_adaptive_routing_lazy_ctx_and_clipboard_read():
    print("\n=== [10] Testing Tier-Adaptive Intent Gate, Lazy Telemetry, 6K VRAM Headroom & Clipboard Read ===")
    from backend.core.intent_gate import classify_user_action_intent_adaptive
    from backend.core.adaptive_tier import (
        resolve_ollama_num_ctx,
        get_runtime_capabilities,
        get_realtime_gpu_headroom_mb,
    )
    from backend.core import gui_pilot as gp
    from backend.core import vision_pilot as vp
    from backend.core.agent_engine import format_frontier_system_prompt
    from backend.core.agent_tools import dispatch_tool

    # 10a. Tier-adaptive intent_gate: small models (<=8B) keep unleash_os_action regex hijack,
    # while frontier/cloud models (>=14B) drop brittle OS phrase regexes & let the LLM decide tools.
    s_hit, s_cat = classify_user_action_intent_adaptive("check my screen", is_frontier_tier=False)
    assert s_hit is True and s_cat == "unleash_os_action", (s_hit, s_cat)

    f_hit, f_cat = classify_user_action_intent_adaptive("check my screen", is_frontier_tier=True)
    assert f_hit is True and f_cat == "frontier_task", (f_hit, f_cat)

    # Guardrails still hold for both tiers (stop, short typo, greeting, pure factual conceptual inquiry)
    assert classify_user_action_intent_adaptive("stop", is_frontier_tier=True) == (True, "unleash_stop")
    assert classify_user_action_intent_adaptive("9", is_frontier_tier=True)[0] is False
    assert classify_user_action_intent_adaptive("hi", is_frontier_tier=True)[0] is False
    assert classify_user_action_intent_adaptive("what is polymorphism in python?", is_frontier_tier=True)[0] is False

    # 10b. Runtime capability 1-line env header + 6GB GPU free-VRAM 6K headroom
    caps = get_runtime_capabilities(force_refresh=True)
    assert "env_header" in caps and "[ENV:" in caps["env_header"], caps
    assert "OS=" in caps["env_header"] and "GUI=" in caps["env_header"] and "Browser=" in caps["env_header"], caps

    mock_smi_high = mock.MagicMock(returncode=0, stdout="NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144, 4500, 1644\n")
    with mock.patch("subprocess.run", return_value=mock_smi_high):
        hd_high = get_realtime_gpu_headroom_mb()
        assert hd_high["dynamic_context_window"] == 6144, hd_high
        ctx_high = resolve_ollama_num_ctx("qwen3:8b", requested_ctx=6144)
        assert ctx_high["allocated_ctx"] == 6144, ctx_high

    mock_smi_low = mock.MagicMock(returncode=0, stdout="NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144, 2500, 3644\n")
    with mock.patch("subprocess.run", return_value=mock_smi_low):
        hd_low = get_realtime_gpu_headroom_mb()
        assert hd_low["dynamic_context_window"] == 4096, hd_low
        ctx_low = resolve_ollama_num_ctx("qwen3:8b", requested_ctx=6144)
        assert ctx_low["allocated_ctx"] == 4096, ctx_low

    # Frontier system prompt includes [ENV: ...] capability header cleanly
    sys_prompt = format_frontier_system_prompt("You are Unleash-Agent.", "default", pro_tools=True)
    assert "[ENV:" in sys_prompt and 'extract_mode="auto"' in sys_prompt

    # 10c. Lazy telemetry gating in chat_router: skip sensory dump on pure coding requests,
    # include it only when hardware/system/telemetry keywords are asked.
    from fastapi.testclient import TestClient
    from backend.api.main import app
    client = TestClient(app)

    seen_prompts = []
    def fake_chat_echo(model, messages, **kwargs):
        if messages and messages[0].get("role") == "system":
            seen_prompts.append(messages[0]["content"])
        return {"content": "Answer from model.", "eval_count": 10, "duration_sec": 0.05}

    with mock.patch("backend.core.cloud_llm_client.call_cloud_llm_chat", side_effect=fake_chat_echo), \
         mock.patch("backend.core.workstation_sensors.get_ambient_sensory_summary", return_value="GPU_TEMP: 65C | BAT: 92%") as m_sens:
        r_code = client.post("/api/chat/send", json={
            "model": "cloud:openai:gpt-4o",
            "messages": [{"role": "user", "content": "explain binary search complexity"}],
            "agentic": False,
        })
        assert r_code.status_code == 200, r_code.text
        assert m_sens.call_count == 0
        assert seen_prompts and "[ENV:" in seen_prompts[-1] and "LIVE WORKSTATION TELEMETRY" not in seen_prompts[-1], (
            len(seen_prompts),
            r_code.json(),
            seen_prompts[-1][-500:] if seen_prompts else None,
        )

        r_hw = client.post("/api/chat/send", json={
            "model": "cloud:openai:gpt-4o",
            "messages": [{"role": "user", "content": "check my battery and gpu temp"}],
            "agentic": False,
        })
        assert r_hw.status_code == 200, r_hw.text
        assert m_sens.call_count >= 1
        assert "LIVE WORKSTATION TELEMETRY" in seen_prompts[-1]

    # 10d. Lossless clipboard extraction preserves original clipboard + short-circuits VLM scroll capture
    sample_page = (
        "Problem 200: Number of Islands\n"
        "Given an m x n 2D binary grid representing a map of '1's (land) and '0's (water).\n"
        "Constraints: 1 <= m, n <= 300."
    )
    clip_box = {"val": "USER_IMPORTANT_CLIPBOARD"}
    def fake_get_clip():
        return clip_box["val"]
    def fake_set_clip(val):
        clip_box["val"] = val
        return {"success": True, "chars": len(val)}
    def fake_hotkey(k):
        if k in ("ctrl+c", "command+c"):
            clip_box["val"] = sample_page
        return {"success": True}

    with mock.patch.object(gp, "get_desktop_clipboard", side_effect=fake_get_clip), \
         mock.patch.object(gp, "set_desktop_clipboard", side_effect=fake_set_clip), \
         mock.patch.object(gp, "desktop_hotkey", side_effect=fake_hotkey), \
         mock.patch.object(vp, "analyze_screen_vision", side_effect=AssertionError("Should NOT invoke VLM when clipboard succeeds")), \
         mock.patch.object(gp, "desktop_scroll", side_effect=AssertionError("Should NOT scroll when clipboard succeeds")), \
         mock.patch("time.sleep"):
        obs = dispatch_tool("read_scrollable_screen", {"extract_mode": "auto"}, {"project_name": "clip_ws"})
        assert obs["success"] is True, obs
        assert obs["method"] == "clipboard_lossless"
        assert obs["scrolls_performed"] == 0
        assert "Number of Islands" in obs["analysis"]
        assert clip_box["val"] == "USER_IMPORTANT_CLIPBOARD"

    print("-> PASS: Tier-adaptive intent gate, lazy telemetry, 6K VRAM headroom, [ENV:] header & lossless clipboard verified.")


def test_11_frontier_harness_industry_standard():
    print("\n=== [11] Testing Dedicated Frontier Harness (>=30B/Cloud, Native tool_calls, Structured Compaction & Zero Clamps) ===")
    from backend.core.adaptive_tier import get_model_parameter_profile
    from backend.core.agent_tools import get_openai_tool_definitions
    from backend.core import cloud_llm_client as clc
    from backend.core.agent_engine import run_agentic_react_loop, compact_frontier_messages
    from backend.core.frontier_harness import cap_tool_observation

    # 11a. 30B+ Frontier Cutoff (16B-27B stay in Balanced Tier 2; >=30B & Cloud enter Frontier Tier 3)
    assert get_model_parameter_profile("deepseek-coder:16b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("codestral:22b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("qwen3:30b")["param_tier"] == "frontier"
    assert get_model_parameter_profile("qwen2.5-coder:32b")["param_tier"] == "frontier"
    assert get_model_parameter_profile("cloud:openai:gpt-4o")["param_tier"] == "frontier"

    # 11b. OpenAI JSON-Schema conversion for native tools (includes coding + OS Pilot + Voice/Browser)
    oa_tools = get_openai_tool_definitions(mode="frontier_pro")
    tool_map = {t["function"]["name"]: t["function"] for t in oa_tools}
    for req_tool in (
        "read_scrollable_screen", "run_subagent_tasks",
        "system_control", "list_open_windows", "focus_window", "get_current_time",
        "send_desktop_notification", "prepare_desktop_message", "speak_aloud", "browser_scroll",
    ):
        assert req_tool in tool_map, f"Missing Frontier Pro/OS Pilot tool: {req_tool}"
    assert tool_map["update_plan"]["parameters"]["properties"]["steps"]["type"] == "array"
    assert tool_map["read_file"]["parameters"]["properties"]["start_line"]["type"] == "integer"

    # 11c. cloud_llm_client: Anthropic translation + OpenAI native tool_calls + 503 retry + 400 fallback
    seen_payloads = []
    class FakeResp:
        def __init__(self, status_code, data, text=""):
            self.status_code = status_code
            self._data = data
            self.text = text or json.dumps(data)
            self.request = None
        def raise_for_status(self):
            import httpx
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=httpx.Request("POST", "https://api.example.com"), response=self)
        def json(self):
            return self._data

    call_seq = {"i": 0}
    def fake_post(self_client, url, json=None, headers=None):
        seen_payloads.append((url, json))
        idx = call_seq["i"]
        call_seq["i"] += 1
        if idx == 0:
            return FakeResp(503, {"error": {"message": "Temporarily unavailable"}})
        if idx == 1:
            return FakeResp(200, {
                "choices": [{"message": {
                    "content": "Checking file",
                    "tool_calls": [{"id": "call_abc", "type": "function", "function": {"name": "read_file", "arguments": '{"file_path": "app.py"}'}}]
                }}],
                "usage": {"completion_tokens": 25},
            })
        if idx == 2:
            return FakeResp(200, {
                "content": [
                    {"type": "text", "text": "Inspecting directory"},
                    {"type": "tool_use", "id": "toolu_1", "name": "list_dir", "input": {"dir_path": "."}},
                ],
                "usage": {"output_tokens": 18},
            })
        if idx == 3:
            return FakeResp(400, {"error": {"message": "Unknown field: tools not supported on this endpoint"}})
        return FakeResp(200, {"choices": [{"message": {"content": "Fallback plain answer"}}], "usage": {"completion_tokens": 9}})

    with mock.patch.object(clc, "get_secret", return_value="sk-test-key"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.post", fake_post), \
         mock.patch("time.sleep"):
        # OpenAI native tools + 503 transient retry
        r_oa = clc.call_cloud_llm_chat(
            "cloud:openai:gpt-4o",
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "read app"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "prev", "name": "list_dir", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "prev", "name": "list_dir", "content": "[]"},
            ],
            tools=oa_tools[:3],
        )
        assert r_oa["tool_calls"] and r_oa["tool_calls"][0]["name"] == "read_file"
        assert r_oa["tool_calls"][0]["arguments"] == {"file_path": "app.py"}

        # Anthropic tool_use + tool_result translation
        r_anth = clc.call_cloud_llm_chat(
            "cloud:anthropic:claude-3-5-sonnet-latest",
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "list dir"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "t0", "name": "read_file", "arguments": {"file_path": "a.py"}}]},
                {"role": "tool", "tool_call_id": "t0", "name": "read_file", "content": "x = 1"},
            ],
            tools=oa_tools[:3],
        )
        anth_payload = seen_payloads[-1][1]
        assert "input_schema" in anth_payload["tools"][0]
        assert anth_payload["messages"][1]["content"][0]["type"] == "tool_use"
        assert anth_payload["messages"][2]["content"][0]["type"] == "tool_result"
        assert r_anth["tool_calls"][0]["name"] == "list_dir"

        # Graceful 400 unsupported-tools auto-retry
        r_fb = clc.call_cloud_llm_chat(
            "cloud:openrouter:custom-model",
            [{"role": "user", "content": "hi"}],
            tools=oa_tools[:2],
        )
        assert r_fb["native_tools_unsupported"] is True
        assert r_fb["content"] == "Fallback plain answer"

    # 11d. End-to-End Dedicated Frontier Harness: parallel native reads -> edit -> verification gate -> pass,
    # with zero max_steps=3 clamp on mixed OS+coding prompt & lazy memory gating
    with tempfile.TemporaryDirectory() as td:
        app_py = Path(td) / "calc.py"
        app_py.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

        llm_turns = []
        turn_idx = {"i": 0}
        def fake_frontier_chat(model, messages, **kwargs):
            if messages and "Extract up to 3 durable facts" in str(messages[0].get("content", "")):
                return {"content": "{}", "eval_count": 0, "duration_sec": 0.0}
            llm_turns.append({"sys": messages[0]["content"], "tools_passed": bool(kwargs.get("tools")), "max_tokens": kwargs.get("max_tokens")})
            i = turn_idx["i"]
            turn_idx["i"] += 1
            if i == 0:
                # Parallel read-only native tool_calls
                return {
                    "content": "Inspect workspace and calc.py in parallel.",
                    "tool_calls": [
                        {"id": "c1", "name": "list_dir", "arguments": {"dir_path": "."}},
                        {"id": "c2", "name": "read_file", "arguments": {"file_path": "calc.py"}},
                    ],
                    "eval_count": 30,
                    "duration_sec": 0.05,
                }
            if i == 1:
                return {
                    "content": "Fix bug in calc.py.",
                    "tool_calls": [
                        {"id": "c3", "name": "edit_file", "arguments": {"file_path": "calc.py", "target": "return a - b", "replacement": "return a + b"}},
                    ],
                    "eval_count": 25,
                    "duration_sec": 0.05,
                }
            if i == 2:
                # Try finishing without verification -> Verification Gate should block!
                return {"content": "Fixed add() in calc.py.", "tool_calls": [], "eval_count": 15, "duration_sec": 0.02}
            if i == 3:
                return {
                    "content": "Run assertion test.",
                    "tool_calls": [
                        {"id": "c4", "name": "run_command", "arguments": {"command": 'python -c "import calc; assert calc.add(2, 3) == 5"'}},
                    ],
                    "eval_count": 20,
                    "duration_sec": 0.05,
                }
            return {"content": "Fixed `calc.add` and verified `calc.add(2, 3) == 5` cleanly.", "tool_calls": [], "eval_count": 20, "duration_sec": 0.03}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_frontier_chat), \
             mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
             mock.patch("backend.core.memory_pilot.get_injected_context", return_value="<unleash_memory>SECRET</unleash_memory>") as m_mem:
            res = run_agentic_react_loop(
                model="cloud:openai:gpt-4o",
                user_prompt=f"Check my screen context and fix the bug in {td}\\calc.py",
                project_name="frontier_ind_ws",
            )
            assert res["status"] == "completed", (res.get("status"), res.get("reply"), res.get("steps"))
            assert res.get("harness_tier") == "frontier"
            assert m_mem.call_count == 0  # Lazy memory skipped on coding task!
            assert llm_turns[0]["tools_passed"] is True and llm_turns[0]["max_tokens"] >= 8192
            assert "[ENV:" in llm_turns[0]["sys"]
            assert any(s.get("action") == "batch_read" for s in res["steps"])
            assert any("Verification gate" in str(s.get("observation", "")) for s in res["steps"])
            assert "return a + b" in app_py.read_text(encoding="utf-8")

    # 11e. Observation capping & atomic tool_calls/tool compaction boundary + error preservation
    capped = cap_tool_observation("A" * 15000, max_chars=4000)
    assert len(capped) < 4500 and "OBSERVATION TRUNCATED" in capped

    long_msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "goal"},
        {"role": "assistant", "content": "step1 " + ("x" * 3000)},
        {"role": "user", "content": "obs1 " + ("y" * 3000)},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "k1", "name": "edit_file", "arguments": {"file_path": "a.py"}}]},
        {"role": "tool", "tool_call_id": "k1", "name": "edit_file", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "k2", "name": "run_command", "arguments": {"command": "pytest"}}]},
        {"role": "tool", "tool_call_id": "k2", "name": "run_command", "content": "err " + ("z" * 3000)},
    ]
    sample_steps = [
        {"step": 1, "action": "edit_file", "args": {"file_path": "a.py"}, "observation": {"status": "success", "file": "a.py"}, "status": "success"},
        {"step": 2, "action": "run_command", "args": {"command": "pytest"}, "observation": {"status": "error", "exit_code": 1, "stderr": "AssertionError in test_calc"}, "status": "error"},
    ]
    comp = compact_frontier_messages(long_msgs, context_window=3000, steps=sample_steps, project_name="comp_ws", keep_recent_messages=3)
    # Kept tail starts at index 3; index 3 must NOT be role=="tool" orphaned from its assistant.tool_calls
    assert comp[3].get("role") != "tool", comp[3]
    assert "a.py" in comp[2]["content"] and "AssertionError in test_calc" in comp[2]["content"]

    # 11f. Frontier OS Pilot execution parity via native tool_calls (e.g. list_open_windows + system_control)
    os_turns = {"i": 0}
    def fake_os_pilot_chat(model, messages, **kwargs):
        if messages and "Extract up to 3 durable facts" in str(messages[0].get("content", "")):
            return {"content": "{}", "eval_count": 0, "duration_sec": 0.0}
        idx = os_turns["i"]
        os_turns["i"] += 1
        if idx == 0:
            return {
                "content": "Checking open windows first.",
                "tool_calls": [{"id": "os_1", "name": "list_open_windows", "arguments": {}}],
                "eval_count": 12,
                "duration_sec": 0.02,
            }
        if idx == 1:
            return {
                "content": "Muting audio via system_control.",
                "tool_calls": [{"id": "os_2", "name": "system_control", "arguments": {"action": "volume_mute"}}],
                "eval_count": 14,
                "duration_sec": 0.02,
            }
        return {"content": "Listed windows and muted workstation audio cleanly.", "tool_calls": [], "eval_count": 10, "duration_sec": 0.02}

    with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_os_pilot_chat), \
         mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
         mock.patch("backend.core.vision_pilot.list_open_windows", return_value={"status": "success", "windows": ["Chrome", "VS Code"]}), \
         mock.patch("backend.core.agent_tools.dispatch_tool", wraps=__import__("backend.core.agent_tools", fromlist=["dispatch_tool"]).dispatch_tool) as m_disp:
        with mock.patch("backend.core.unleash_executive.system_control", return_value={"status": "success", "message": "Audio muted."}):
            os_res = run_agentic_react_loop(
                model="cloud:openai:gpt-4o",
                user_prompt="Check what windows are open and mute my volume",
                project_name="frontier_os_ws",
            )
            assert os_res["status"] == "completed" and os_res.get("harness_tier") == "frontier", os_res
            called_tools = [c.args[0] for c in m_disp.call_args_list]
            assert "list_open_windows" in called_tools and "system_control" in called_tools, called_tools

    print("-> PASS: Dedicated Frontier Harness (>=30B/Cloud, native tool_calls, OS Pilot parity, parallel reads & structured compaction) verified.")


def test_12_gemini_direct_worktree_subagents_and_sse_stream():
    print("\n=== [12] Testing Direct Google Gemini API, Worktree Subagents, Static Diagnostics & Live SSE Token Streaming ===")
    import subprocess
    from fastapi.testclient import TestClient
    from backend.api.main import app
    from backend.core import cloud_llm_client as clc
    from backend.core.agent_tools import (
        dispatch_tool,
        get_openai_tool_definitions,
        register_custom_workspace,
        write_project_file,
    )

    # 12a. Direct Gemini REST provider: UI option, functionDeclarations, functionCall extraction, functionResponse
    idx_html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert '<option value="gemini">' in idx_html
    js_txt = Path("frontend/script_v2.js").read_text(encoding="utf-8")
    assert "evName === 'token'" in js_txt

    oa_tools = get_openai_tool_definitions(mode="frontier_pro")[:3]
    captured_gemini = {}
    class FakeGeminiResp:
        status_code = 200
        text = "{}"
        def raise_for_status(self): pass
        def json(self):
            return {
                "candidates": [{"content": {"parts": [
                    {"text": "Checking files."},
                    {"functionCall": {"name": "read_file", "args": {"file_path": "main.py"}}},
                ]}}],
                "usageMetadata": {"candidatesTokenCount": 22},
            }

    def fake_gem_post(self_client, url, json=None, headers=None):
        captured_gemini["url"] = url
        captured_gemini["payload"] = json
        captured_gemini["headers"] = headers
        return FakeGeminiResp()

    with mock.patch.object(clc, "get_secret", return_value="AIza-test-gemini"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.post", fake_gem_post):
        r_gem = clc.call_cloud_llm_chat(
            "cloud:gemini:gemini-2.5-pro",
            [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Inspect main.py"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "g1", "name": "list_dir", "arguments": {"dir_path": "."}}]},
                {"role": "tool", "tool_call_id": "g1", "name": "list_dir", "content": "['main.py']"},
            ],
            tools=oa_tools,
        )
        assert ":generateContent" in captured_gemini["url"]
        assert captured_gemini["headers"]["x-goog-api-key"] == "AIza-test-gemini"
        assert "functionDeclarations" in captured_gemini["payload"]["tools"][0]
        assert captured_gemini["payload"]["contents"][2]["parts"][0]["functionResponse"]["name"] == "list_dir"
        assert r_gem["tool_calls"] and r_gem["tool_calls"][0]["name"] == "read_file"
        assert r_gem["tool_calls"][0]["arguments"] == {"file_path": "main.py"}

    # 12b. Immediate static diagnostics in write_project_file
    with tempfile.TemporaryDirectory() as td_diag:
        register_custom_workspace("diag_ws", td_diag)
        w_bad = write_project_file("diag_ws", "bad_mod.py", "def broken(:\n    return 1\n")
        assert w_bad["status"] == "success" and "Python static diagnostic" in str(w_bad.get("warning", "")), w_bad

    # 12c. Git-worktree isolated parallel writer subagents inside a real git repo
    with tempfile.TemporaryDirectory() as td_git:
        subprocess.run(["git", "-C", td_git, "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", td_git, "config", "user.email", "test@local"], check=True, capture_output=True)
        subprocess.run(["git", "-C", td_git, "config", "user.name", "Test"], check=True, capture_output=True)
        (Path(td_git) / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", td_git, "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", td_git, "commit", "-m", "init"], check=True, capture_output=True)

        register_custom_workspace("wt_repo_ws", td_git)

        def fake_sub_writer(model, user_prompt, project_name=None, **kwargs):
            # Locate isolated worktree directory from scoped prompt
            m = __import__("re").search(r"WORKSPACE:\s*([^\]]+)\]", user_prompt)
            wdir = Path(m.group(1).strip())
            if "alpha.py" in user_prompt:
                (wdir / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
                return {"status": "completed", "reply": "Wrote alpha.py", "created_files": ["alpha.py"], "steps": [1]}
            else:
                (wdir / "beta.py").write_text("BETA = 2\n", encoding="utf-8")
                return {"status": "completed", "reply": "Wrote beta.py", "created_files": ["beta.py"], "steps": [1]}

        with mock.patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value={"is_cloud": True, "vram_free_gb": 48.0}), \
             mock.patch("backend.core.agent_engine.run_agentic_react_loop", side_effect=fake_sub_writer):
            wt_res = dispatch_tool(
                "run_subagent_tasks",
                {"tasks": ["Create alpha.py", "Create beta.py"]},
                {"project_name": "wt_repo_ws", "model": "cloud:gemini:gemini-2.5-pro"},
            )
            assert wt_res["status"] == "success"
            assert wt_res["execution_mode"] == "parallel_worktree", wt_res
            assert (Path(td_git) / "alpha.py").exists() and (Path(td_git) / "beta.py").exists()
            wt_list = subprocess.run(["git", "-C", td_git, "worktree", "list"], capture_output=True, text=True).stdout
            assert "worker_" not in wt_list, wt_list  # Worktrees pruned cleanly!

    # 12d. Live SSE `event: token` streaming on /api/chat/send/stream
    client = TestClient(app)
    class FakeStreamCtx:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "Hello "}}]}'
            yield 'data: {"choices": [{"delta": {"content": "Frontier!"}}]}'
            yield 'data: [DONE]'

    with mock.patch.object(clc, "get_secret", return_value="sk-stream"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.stream", return_value=FakeStreamCtx()):
        sse_res = client.post("/api/chat/send/stream", json={
            "model": "cloud:openai:gpt-4o",
            "messages": [{"role": "user", "content": "explain big-o notation"}],
            "agentic": False,
        })
        assert sse_res.status_code == 200, sse_res.text
        assert "event: token" in sse_res.text and "Hello Frontier!" in sse_res.text, sse_res.text
        assert "event: result" in sse_res.text

    print("-> PASS: Direct Gemini REST tool_calls, static diagnostics, git-worktree subagents & live SSE token streaming verified.")


def test_13_balanced_harness_7b_to_29b_and_toolrag_diet():
    print("\n=== [13] Testing Tier-2 Balanced Harness (7B-29B, <=6B Compact Cutoff, ToolRAG Diet, 4.5K Obs Cap & Hybrid Native/ReAct) ===")
    from backend.core.adaptive_tier import get_model_parameter_profile
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.balanced_harness import BALANCED_CORE_HOT_TOOLS

    # 13a. <=6B compact vs 7B-29B balanced vs >=30B frontier cutoffs
    assert get_model_parameter_profile("qwen2.5:5b")["param_tier"] == "compact"
    assert get_model_parameter_profile("qwen2.5:6b")["param_tier"] == "compact"
    assert get_model_parameter_profile("qwen2.5-coder:7b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("qwen3:8b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("qwen2.5:14b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("gemma2:27b")["param_tier"] == "balanced"
    assert get_model_parameter_profile("qwen3:30b")["param_tier"] == "frontier"

    # 13b. 8B local model: ToolRAG pulls task-specific OS Pilot email tool on top of ~19 pinned hot tools,
    # recovers from 1 broken-JSON format output via FORMAT REPAIR, enforces verification gate, caps oversized reads,
    # skips lazy memory on coding prompt, and stays 100% standalone (zero cloud calls).
    with tempfile.TemporaryDirectory() as td:
        target_f = Path(td) / "mailer.py"
        target_f.write_text("# large header\n" + ("# pad line\n" * 600) + "def status():\n    return 'old'\n", encoding="utf-8")

        seen_calls = []
        seq = {"i": 0}
        def fake_8b_chat(model, messages, **kwargs):
            seen_calls.append({"sys": messages[0]["content"], "tools": kwargs.get("tools"), "last_user": messages[-1]["content"]})
            i = seq["i"]
            seq["i"] += 1
            if i == 0:
                return {"content": 'Action: read_file({"file_path": "mailer.py", "start_line": 1, "end_line": 700})', "eval_count": 15, "duration_sec": 0.04}
            if i == 1:
                # Emit malformed ReAct output without Action:/Final Answer: -> should trigger FORMAT REPAIR nudge cleanly!
                return {"content": 'Thought: Editing file.\n{"file_path": "mailer.py", broken json', "eval_count": 10, "duration_sec": 0.02}
            if i == 2:
                return {"content": 'Thought: Fix status return.\nAction: edit_file({"file_path": "mailer.py", "target": "return \'old\'", "replacement": "return \'ok\'"})', "eval_count": 18, "duration_sec": 0.04}
            if i == 3:
                return {"content": "Final Answer: Fixed mailer.py.", "eval_count": 10, "duration_sec": 0.02}
            if i == 4:
                return {"content": 'Thought: Run check.\nAction: run_command({"command": "python -c \\"import mailer; assert mailer.status()==\'ok\'\\""})', "eval_count": 16, "duration_sec": 0.03}
            return {"content": "Final Answer: Verified `mailer.status() == 'ok'` cleanly.", "eval_count": 14, "duration_sec": 0.02}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_8b_chat), \
             mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
             mock.patch("backend.core.memory_pilot.get_injected_context", return_value="<unleash_memory>NOISE</unleash_memory>") as m_mem, \
             mock.patch("backend.core.agent_engine.execute_cloud_targeted_repair", side_effect=AssertionError("Tier 2 must NOT call Tier 3 Cloud!")):
            res_8b = run_agentic_react_loop(
                model="qwen3:8b",
                user_prompt=f"Fix mailer.py in {td} and prepare email status check",
                project_name="bal_8b_ws",
            )
            assert res_8b["status"] == "completed", res_8b
            assert res_8b.get("harness_tier") == "balanced"
            assert res_8b["active_tool_count"] <= len(BALANCED_CORE_HOT_TOOLS) + 5
            assert res_8b["active_tool_count"] >= len(BALANCED_CORE_HOT_TOOLS)
            assert m_mem.call_count == 0
            assert "[ENV:" in seen_calls[0]["sys"] and seen_calls[0]["tools"] is None
            assert "OBSERVATION TRUNCATED" in seen_calls[1]["last_user"]
            assert "FORMAT REPAIR" in seen_calls[2]["last_user"]
            assert any("Verification gate" in str(s.get("observation", "")) for s in res_8b["steps"])
            assert "return 'ok'" in target_f.read_text(encoding="utf-8")

    # 13c. 14B model attempts native Ollama `tools`, and falls back cleanly to ReAct if native_tools_unsupported=True
    b14_calls = []
    b14_idx = {"i": 0}
    def fake_14b_chat(model, messages, **kwargs):
        b14_calls.append({"tools": kwargs.get("tools")})
        i = b14_idx["i"]
        b14_idx["i"] += 1
        if i == 0:
            return {"content": 'Thought: Done reading.\nFinal Answer: First step fallback test.', "native_tools_unsupported": True, "eval_count": 10, "duration_sec": 0.02}
        return {"content": "Final Answer: Fallback ReAct OK.", "eval_count": 10, "duration_sec": 0.02}

    with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_14b_chat):
        res_14b = run_agentic_react_loop(
            model="qwen2.5:14b",
            user_prompt="Summarize directory status",
            project_name="bal_14b_ws",
        )
        assert res_14b["status"] == "completed" and res_14b.get("harness_tier") == "balanced"
        # 22 BALANCED_CORE_HOT_TOOLS (incl. generate_image) + top_k=5 ToolRAG = 27 max
        assert b14_calls[0]["tools"] and len(b14_calls[0]["tools"]) <= 27

    # 13d. Offline local Ollama NDJSON streaming -> `event: token` on /api/chat/send/stream (zero Cloud calls)
    from fastapi.testclient import TestClient
    from backend.api.main import app
    client = TestClient(app)

    class FakeOllamaStream:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return b'{"models": [{"name": "qwen3:8b"}]}'
        def __iter__(self):
            yield b'{"message": {"content": "Offline "}, "done": false}\n'
            yield b'{"message": {"content": "Ollama!"}, "done": true, "eval_count": 4, "eval_duration": 10000000}\n'

    with mock.patch("backend.api.chat_router.check_ollama_alive", return_value=True), \
         mock.patch("urllib.request.urlopen", side_effect=lambda *a, **kw: FakeOllamaStream()):
        ol_sse = client.post("/api/chat/send/stream", json={
            "model": "qwen3:8b",
            "messages": [{"role": "user", "content": "explain quicksort"}],
            "agentic": False,
        })
        assert ol_sse.status_code == 200, ol_sse.text
        assert "event: token" in ol_sse.text and "Offline Ollama!" in ol_sse.text, ol_sse.text

    print("-> PASS: Tier-2 Balanced Harness (<=6B/7B-29B cutoffs, ToolRAG ~19+5 diet, 4.5K cap, repair, 14B hybrid & offline Ollama SSE) verified.")


def test_14_compact_harness_tier1_and_dynamic_expansion():
    print("\n=== [14] Testing Tier-1 Compact Harness (<=6B, 8+3 Tool Diet, Dynamic Patterns, find_tools & Adaptive Context) ===")
    from backend.core.adaptive_tier import get_model_parameter_profile
    from backend.core.agent_engine import run_agentic_react_loop
    from backend.core.compact_harness import (
        COMPACT_CORE_HOT_TOOLS,
        _resolve_compact_context,
        _select_compact_examples,
    )

    # 14a. Cutoffs & dynamic context floor/upscaling
    for m_name in ("qwen2.5:1.5b", "llama3.2:3b", "qwen3:4b", "qwen2.5:6b"):
        assert get_model_parameter_profile(m_name)["param_tier"] == "compact", m_name

    with mock.patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", side_effect=lambda m, requested_ctx=4096: {"allocated_ctx": requested_ctx}):
        # Unknown/small trained_max_ctx -> stays at safe 4K floor
        ctx_floor = _resolve_compact_context("llama3.2:3b", 8192, {"param_profile": {"trained_max_ctx": None}})
        assert ctx_floor == 4096, ctx_floor
        # Large trained_max_ctx (e.g. 32K) -> scales up to 8K when GPU headroom allows
        ctx_scaled = _resolve_compact_context("llama3.2:3b", 8192, {"param_profile": {"trained_max_ctx": 32768}})
        assert ctx_scaled == 8192, ctx_scaled

    # Low VRAM clamp overrides even large trained_max_ctx back to 4K floor
    with mock.patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}):
        ctx_clamped = _resolve_compact_context("llama3.2:3b", 8192, {"param_profile": {"trained_max_ctx": 32768}})
        assert ctx_clamped == 4096, ctx_clamped

    # Dynamic 3rd pattern switches between OS/App and Edit examples
    assert "launch_application" in _select_compact_examples("open notepad and check my email")
    assert "edit_file" in _select_compact_examples("fix the bug in app.py")

    # 14b. End-to-End Tier-1 Compact Harness (llama3.2:3b):
    # - Starts lean (<=11 tools: 8 pinned + <=3 ToolRAG)
    # - Uses `find_tools` to unlock specialized tools mid-task
    # - Caps oversized observation at 2K floor
    # - Repairs broken ReAct formatting
    # - Blocks premature unverified Final Answer via Verification Gate
    # - Stays 100% offline/standalone (zero native tools, zero Cloud calls)
    with tempfile.TemporaryDirectory() as td:
        target_f = Path(td) / "worker.py"
        target_f.write_text("# header\n" + ("# filler line\n" * 400) + "def ping():\n    return 'down'\n", encoding="utf-8")

        seen_calls = []
        seq = {"i": 0}
        def fake_3b_chat(model, messages, **kwargs):
            seen_calls.append({"sys": messages[0]["content"], "tools": kwargs.get("tools"), "last_user": messages[-1]["content"], "ctx": kwargs.get("context_window")})
            i = seq["i"]
            seq["i"] += 1
            if i == 0:
                return {"content": 'Thought: Unlock clipboard or email tools if needed.\nAction: find_tools({"query": "clipboard memory"})', "eval_count": 12, "duration_sec": 0.03}
            if i == 1:
                return {"content": 'Thought: Read worker.py first.\nAction: read_file({"file_path": "worker.py", "start_line": 1, "end_line": 500})', "eval_count": 14, "duration_sec": 0.03}
            if i == 2:
                return {"content": 'Thought: Edit worker.\n{"file_path": "worker.py", broken', "eval_count": 10, "duration_sec": 0.02}
            if i == 3:
                return {"content": 'Thought: Fix ping.\nAction: edit_file({"file_path": "worker.py", "target": "return \'down\'", "replacement": "return \'up\'"})', "eval_count": 16, "duration_sec": 0.03}
            if i == 4:
                return {"content": "Final Answer: Fixed ping().", "eval_count": 10, "duration_sec": 0.02}
            if i == 5:
                return {"content": 'Thought: Verify ping.\nAction: run_command({"command": "python -c \\"import worker; assert worker.ping()==\'up\'\\""})', "eval_count": 15, "duration_sec": 0.03}
            return {"content": "Final Answer: Updated `worker.ping()` to return `'up'` and verified cleanly.", "eval_count": 14, "duration_sec": 0.02}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_3b_chat), \
             mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}), \
             mock.patch("backend.core.memory_pilot.get_injected_context", return_value="<unleash_memory>NOISE</unleash_memory>") as m_mem, \
             mock.patch("backend.core.agent_engine.execute_cloud_targeted_repair", side_effect=AssertionError("Tier 1 must NOT call Cloud!")):
            res_3b = run_agentic_react_loop(
                model="llama3.2:3b",
                user_prompt=f"Fix worker.py in {td}",
                project_name="compact_3b_ws",
            )
            assert res_3b["status"] == "completed", res_3b
            assert res_3b.get("harness_tier") == "compact"
            assert res_3b["obs_char_cap"] == 2000
            # 9 COMPACT_CORE_HOT_TOOLS (incl. generate_image) + <=3 ToolRAG + <=3 unlocked
            assert len(COMPACT_CORE_HOT_TOOLS) == 9
            assert res_3b["active_tool_count"] <= 15  # started <=12, unlocked up to 3
            assert len(res_3b["mid_task_unlocked_tools"]) >= 1
            assert m_mem.call_count == 0
            assert "[ENV:" in seen_calls[0]["sys"] and "=== PATTERNS ===" in seen_calls[0]["sys"]
            assert seen_calls[0]["tools"] is None
            assert "unlocked_tools" in seen_calls[1]["last_user"]
            assert "OBSERVATION TRUNCATED" in seen_calls[2]["last_user"]
            assert len(seen_calls[2]["last_user"]) < 2600
            assert "FORMAT REPAIR" in seen_calls[3]["last_user"]
            assert any("Verification gate" in str(s.get("observation", "")) for s in res_3b["steps"])
            assert "return 'up'" in target_f.read_text(encoding="utf-8")

    print("-> PASS: Tier-1 Compact Harness (<=6B, 8+3 diet, find_tools, dynamic patterns, 2K floor/8K scale, format repair & offline guard) verified.")


def main():
    test_1_parallel_batch_reads_and_safety()
    test_2_progress_extender_and_deadlock_stop()
    test_3_post_edit_verification_gate()
    test_4_async_wait_resume_and_orphan_cleanup()
    test_5_hardware_aware_subagent_fanout()
    test_6_api_and_ui_token_saver_wiring()
    test_7_telemetry_qlora_bake_ux_and_watermark()
    test_8_cloud_frontier_screen_scroll_and_paste_code()
    test_9_plan_completion_gate_and_screen_vision_tier()
    test_10_tier_adaptive_routing_lazy_ctx_and_clipboard_read()
    test_11_frontier_harness_industry_standard()
    test_12_gemini_direct_worktree_subagents_and_sse_stream()
    test_13_balanced_harness_7b_to_29b_and_toolrag_diet()
    test_14_compact_harness_tier1_and_dynamic_expansion()
    print("\n=== ALL 14 FRONTIER HARNESS V2 STRESS TESTS PASSED PERFECTLY! ===")


if __name__ == "__main__":
    main()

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
import sys
import tempfile
import threading
import time
from pathlib import Path
import unittest.mock as mock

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
            assert res["status"] == "completed"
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
    from backend.core import jarvis_executive as je_mod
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

            # 7c. Package initial persona for qwen25-15b-jarvis based on qwen2.5:1.5b -> persists full persona_config.json & marks watermark
            pkg_res = client.post("/api/llm/persona/package_cloud_training", json={
                "agent_name": "qwen25-15b-jarvis",
                "role_mandate": "Jarvis Coding Pilot",
                "user_addressing": "Commander",
                "sarcasm_level": 65,
                "specialist_domains": ["Python", "FastAPI"],
                "base_model": "qwen2.5:1.5b",
                "bake_harness_rules": True,
                "target_samples": 12,
            })
            assert pkg_res.status_code == 200, pkg_res.text
            assert pkg_res.json()["status"] == "packaged"

            cfg_res = client.get("/api/llm/persona/config/qwen25-15b-jarvis:latest")
            assert cfg_res.status_code == 200
            cfg_data = cfg_res.json()
            assert cfg_data["found"] is True
            assert cfg_data["persona_config"]["base_model"] == "qwen2.5:1.5b"
            assert cfg_data["persona_config"]["user_addressing"] == "Commander"
            assert cfg_data["persona_config"]["sarcasm_level"] == 65

            # Base model watermark cleared too (no double bake nagging on qwen2.5:1.5b!)
            st_after_init = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen2.5:1.5b", "threshold": 50}).json()
            assert st_after_init["new_rescued_count"] == 0 and st_after_init["ready_to_bake"] is False, st_after_init

            # 7d. Simulate 50 NEW rescued mistakes accrued specifically while running qwen25-15b-jarvis:latest
            later_ts = base_ts + 500.0
            with open(telemetry_file, "a", encoding="utf-8") as tf:
                for i in range(50):
                    tf.write(json.dumps({
                        "ts": later_ts + i,
                        "model": "qwen25-15b-jarvis:latest",
                        "action": "recall_memory",
                        "fallback_used": "heuristic_override",
                        "status": "success",
                        "prompt": f"Persona mistake {i}",
                        "parsed_args": {"query": f"topic {i}"},
                    }) + "\n")

            st_persona_ready = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen25-15b-jarvis:latest", "threshold": 50}).json()
            assert st_persona_ready["ready_to_bake"] is True and st_persona_ready["has_persona_config"] is True
            assert st_persona_ready["new_rescued_count"] == 50

            # 7e. 1-click upgrade rebases from original qwen2.5:1.5b and advances watermark -> re-check drops to 0!
            up_res = client.post("/api/llm/persona/upgrade_from_telemetry", json={
                "model_name": "qwen25-15b-jarvis:latest",
                "mode": "bundle",
            })
            assert up_res.status_code == 200, up_res.text
            up_json = up_res.json()
            assert up_json["status"] == "packaged"
            assert up_json["rebased_from_base_model"] == "qwen2.5:1.5b"
            assert up_json["fresh_telemetry_count"] == 50

            st_cleared = client.get("/api/voice/telemetry/bake-status", params={"model": "qwen25-15b-jarvis:latest", "threshold": 50}).json()
            assert st_cleared["new_rescued_count"] == 0 and st_cleared["ready_to_bake"] is False, st_cleared

            # 7f. Only brand-new post-upgrade mistakes count going forward
            with open(telemetry_file, "a", encoding="utf-8") as tf:
                tf.write(json.dumps({
                    "ts": later_ts + 999.0,
                    "model": "qwen25-15b-jarvis:latest",
                    "action": "web_lookup",
                    "fallback_used": "heuristic_override",
                    "status": "success",
                    "prompt": "Brand new mistake after upgrade",
                    "parsed_args": {"query": "brand new"},
                }) + "\n")
            st_post = je_mod.get_model_telemetry_bake_status("qwen25-15b-jarvis:latest", threshold=50)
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
            assert set_res.get("success") is True, set_res
            got_clip = gp.get_desktop_clipboard()
            assert got_clip is not None and "def solve(nums):" in got_clip, repr(got_clip)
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

    # 9c. is_jarvis_action screen-inspection path in agent_mode='auto' must complete cleanly without UnboundLocalError on verify_milestones
    jarvis_turns = [
        'Thought: Inspect screen.\nAction: analyze_screen_vision({"prompt": "Summarize active windows"})',
        'Thought: Done inspecting.\nFinal Answer: Active screen inspected cleanly (no missing apps).',
    ]
    j_idx = {"i": 0}
    def fake_jarvis_chat(model, messages, **kwargs):
        out = jarvis_turns[min(j_idx["i"], len(jarvis_turns) - 1)]
        j_idx["i"] += 1
        return {"content": out, "eval_count": 20, "duration_sec": 0.02}

    with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_jarvis_chat), \
         mock.patch.object(vp, "analyze_screen_vision", return_value={"success": True, "analysis": "Brave Browser open", "model_used": "desktop_perception_fallback"}):
        j_res = run_agentic_react_loop(
            model="dolphin3:latest",
            user_prompt="Jarvis, inspect my active screen windows right now.",
            project_name="jarvis_screen_ws",
            agent_mode="executive",
            token_saver=False,
        )
        assert j_res["status"] == "completed" and "Active screen inspected" in j_res["reply"], j_res

    print("-> PASS: Plan-Completion Gate blocked 0/2 exit, Jarvis action completed cleanly, and screen vision fallback grounded cleanly.")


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
    print("\n=== ALL 9 FRONTIER HARNESS V2 STRESS TESTS PASSED PERFECTLY! ===")


if __name__ == "__main__":
    main()

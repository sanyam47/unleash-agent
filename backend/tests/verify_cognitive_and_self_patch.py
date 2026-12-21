"""
Verification suite for:
  1. Cognitive Reflection Daemon (backend/core/cognitive_loop.py)
  2. Sandboxed Self-Patching Orchestrator (backend/core/self_patcher.py)
  3. FastAPI Daemon Router endpoints (/api/daemon/cognitive/* & /api/daemon/self-patch/*)

Runs 100% offline using temporary directories/DBs so the real repository is never mutated.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import cognitive_loop as cl
from backend.core import self_patcher as sp


def test_cognitive_reflection_loop() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        test_db = tmp_dir / "cog_test.db"

        with patch.object(cl, "COGNITIVE_DIR", tmp_dir), \
             patch.object(cl, "COGNITIVE_DB_PATH", test_db):
            cl.init_cognitive_db()
            # Reset in-memory state cleanly
            orig_cfg = dict(cl._CONFIG)
            orig_state = dict(cl._STATE)
            try:
                cl._CONFIG.update({
                    "enabled": True,
                    "min_interval_sec": 120.0,
                    "gpu_temp_ceiling_c": 78.0,
                    "ram_ceiling_pct": 94.0,
                    "min_confidence": 0.6,
                })
                cl._STATE.update({
                    "last_fingerprint": "",
                    "last_reflect_epoch": 0.0,
                    "total_reflections": 0,
                    "skipped_thermal": 0,
                    "skipped_unchanged": 0,
                    "skipped_cooldown": 0,
                })

                # 1. Thermal guard skips reflection when GPU is too hot
                hot_snap = {"active_window": "VS Code", "gpu_temp_c": 85, "ram_used_pct": 50}
                r_hot = cl.reflect_once(snapshot=hot_snap, llm_fn=lambda _p: "{}", emit_hud_alert=False)
                assert r_hot["status"] == "skipped" and "thermal_guard" in r_hot["reason"], r_hot

                # 2. RAM guard skips reflection when RAM is saturated
                ram_snap = {"active_window": "VS Code", "gpu_temp_c": 50, "ram_used_pct": 96}
                r_ram = cl.reflect_once(snapshot=ram_snap, llm_fn=lambda _p: "{}", emit_hud_alert=False)
                assert r_ram["status"] == "skipped" and "ram_" in r_ram["reason"], r_ram

                # 3. Malformed / <think>-wrapped JSON parses safely
                parsed_bad = cl.parse_reflection_json("<think>hmm</think> not json")
                assert parsed_bad["decision"] == "NO_ACTION"
                parsed_ok = cl.parse_reflection_json(
                    '<think>looks broken</think>{"decision":"PROPOSE_VIA_HUD","action_kind":"self_patch_proposal",'
                    '"title":"Fix parser","message":"Found edge case","reason":"crash log","confidence":0.85,'
                    '"payload":{"target_rel_path":"backend/core/demo.py","issue":"handle empty list"}}'
                )
                assert parsed_ok["decision"] == "PROPOSE_VIA_HUD" and parsed_ok["confidence"] == 0.85

                # 4. Low confidence gets downgraded to NO_ACTION
                calm_snap = {"active_window": "Terminal", "dev_stack": ["Python"], "gpu_temp_c": 48, "ram_used_pct": 45}
                r_low = cl.reflect_once(
                    snapshot=calm_snap,
                    llm_fn=lambda _p: json.dumps({
                        "decision": "PROPOSE_VIA_HUD",
                        "action_kind": "os_suggestion",
                        "title": "Weak guess",
                        "message": "Maybe restart",
                        "confidence": 0.2,
                    }),
                    emit_hud_alert=False,
                )
                assert r_low["status"] == "completed" and r_low["decision"] == "NO_ACTION", r_low

                # 5. Cooldown prevents rapid repeat
                r_cool = cl.reflect_once(snapshot=calm_snap, llm_fn=lambda _p: "{}", emit_hud_alert=False)
                assert r_cool["status"] == "skipped" and r_cool["reason"] == "cooldown", r_cool

                # 6. Unchanged fingerprint skips LLM even after cooldown expires
                cl._STATE["last_reflect_epoch"] = 0.0
                r_same = cl.reflect_once(snapshot=calm_snap, llm_fn=lambda _p: "{}", emit_hud_alert=False)
                assert r_same["status"] == "skipped" and r_same["reason"] == "unchanged_state", r_same

                # 7. Changed state produces pending proposal and approves into sandboxed self-patcher
                new_snap = {"active_window": "Pytest Failure", "dev_stack": ["Python"], "gpu_temp_c": 50, "ram_used_pct": 48}
                cl._STATE["last_reflect_epoch"] = 0.0
                r_prop = cl.reflect_once(
                    snapshot=new_snap,
                    llm_fn=lambda _p: json.dumps({
                        "decision": "PROPOSE_VIA_HUD",
                        "action_kind": "self_patch_proposal",
                        "title": "Fix sample helper",
                        "message": "Detected empty-list crash in demo_mod.py",
                        "reason": "test failure",
                        "confidence": 0.9,
                        "payload": {"target_rel_path": "backend/core/demo_mod.py", "issue": "Handle empty list"},
                    }),
                    emit_hud_alert=False,
                )
                assert r_prop["status"] == "completed" and r_prop["decision"] == "PROPOSE_VIA_HUD"
                pid = r_prop["proposal_id"]
                assert pid is not None
                pending = cl.list_proposals(status="pending")
                assert len(pending) == 1 and pending[0]["proposal_id"] == pid

                with patch("backend.core.self_patcher.start_self_patch_async", return_value={"status": "running", "patch_id": "p_mock"}) as mock_sp:
                    res_app = cl.resolve_proposal(pid, "approve")
                    assert res_app["status"] == "success" and res_app["resolution"] == "approved"
                    assert mock_sp.call_count == 1
                    assert res_app["launched"]["patch_id"] == "p_mock"

                # Already resolved proposal cannot be resolved again
                res_dup = cl.resolve_proposal(pid, "dismiss")
                assert res_dup["status"] == "error"
                assert len(cl.get_reflection_history()) == 2

                # 7b. Concurrent double-approve race test (strictly at-most-once launch)
                import concurrent.futures
                cl._STATE["last_reflect_epoch"] = 0.0
                r_race = cl.reflect_once(
                    force=True,
                    snapshot={"active_window": "RaceWin", "dev_stack": ["Python"], "gpu_temp_c": 44, "ram_used_pct": 38},
                    llm_fn=lambda _p: json.dumps({
                        "decision": "PROPOSE_VIA_HUD",
                        "action_kind": "self_patch_proposal",
                        "title": "Race Guard Test",
                        "message": "Ensure atomic claim",
                        "confidence": 0.92,
                        "payload": {"target_rel_path": "backend/core/demo_mod.py", "issue": "race"},
                    }),
                    emit_hud_alert=False,
                )
                race_pid = r_race["proposal_id"]
                with patch("backend.core.self_patcher.start_self_patch_async", return_value={"status": "running"}) as mock_race:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                        outs = [f.result() for f in [ex.submit(cl.resolve_proposal, race_pid, "approve") for _ in range(8)]]
                    ok_cnt = sum(1 for o in outs if o.get("status") == "success")
                    assert ok_cnt == 1 and mock_race.call_count == 1, f"Race failed: ok={ok_cnt}, calls={mock_race.call_count}"

                # 8. Full perception snapshot includes goals, UIA, recent_files, memories, lessons
                snap_full = cl.build_perception_snapshot()
                for key in ("uia_elements", "recent_files", "open_goals", "relevant_memories", "strategy_lessons"):
                    assert key in snap_full, f"Missing perception key: {key}"

                # 9. PREPARE_SILENTLY executes low-risk autonomous actions safely
                cl._STATE["last_reflect_epoch"] = 0.0
                prep_snap = {"active_window": "Docs Review", "dev_stack": ["Python"], "gpu_temp_c": 46, "ram_used_pct": 40}
                with patch("backend.core.memory_pilot.remember_fact", return_value={"status": "success"}) as mock_mem:
                    r_sil = cl.reflect_once(
                        snapshot=prep_snap,
                        llm_fn=lambda _p: json.dumps({
                            "decision": "PREPARE_SILENTLY",
                            "action_kind": "memory_note",
                            "title": "Workspace note",
                            "message": "Remembered active refactor context",
                            "confidence": 0.88,
                        }),
                        emit_hud_alert=False,
                    )
                    assert r_sil["status"] == "completed" and r_sil["decision"] == "PREPARE_SILENTLY"
                    assert r_sil["silent_action"]["executed"] is True and mock_mem.call_count == 1
                cl._STATE["last_reflect_epoch"] = 0.0
                prep_snap2 = {"active_window": "Sim Prep", "dev_stack": ["Python"], "gpu_temp_c": 46, "ram_used_pct": 41}
                with patch("backend.core.sim_lab.start_simulation_lab_async", return_value={"status": "running", "sim_id": "s1"}) as mock_sim:
                    r_sil2 = cl.reflect_once(
                        snapshot=prep_snap2,
                        llm_fn=lambda _p: json.dumps({
                            "decision": "PREPARE_SILENTLY",
                            "action_kind": "sim_lab_prep",
                            "title": "Background Sim",
                            "message": "Test sanitizer edge cases",
                            "confidence": 0.85,
                            "payload": {"goal": "Test sanitizer edge cases"},
                        }),
                        emit_hud_alert=False,
                    )
                    assert r_sil2["silent_action"]["executed"] is True and mock_sim.call_count == 1
            finally:
                cl._CONFIG.clear()
                cl._CONFIG.update(orig_cfg)
                cl._STATE.clear()
                cl._STATE.update(orig_state)

    print("[OK] Cognitive Reflection Daemon verified (perception, thermal guard, silent actions, proposals)")


def test_strategy_lessons_and_qlora_export() -> None:
    import sqlite3
    from backend.core import habit_miner as hm

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        test_habits = tmp_dir / "habits_test.db"
        test_traj = tmp_dir / "trajectories.jsonl"
        with patch.object(hm, "HABITS_DIR", tmp_dir), patch.object(hm, "DB_PATH", test_habits):
            hm.init_habit_db()
            rec = hm.record_strategy_outcome(
                domain="self_patch",
                task_summary="Fix empty list bug",
                strategy="model=8b,rounds=2",
                outcome="verified",
                lesson="Guard empty list before indexing",
            )
            assert rec["status"] == "success"
            lessons = hm.get_strategy_lessons(domain="self_patch", limit=5)
            assert len(lessons) == 1 and "Guard empty list" in lessons[0]["lesson"]

        with patch.object(sp, "SELF_PATCH_ROOT", tmp_dir), patch.object(sp, "TRAJECTORIES_PATH", test_traj):
            r = sp.record_training_trajectory(
                source="user_correction",
                prompt_text="What time is it?",
                completion_text="Use the local system clock instead of guessing.",
            )
            assert r["status"] == "recorded"
            items = sp.list_trajectories(limit=10)
            assert len(items) == 1 and items[0]["source"] == "user_correction"
            exp = sp.export_trajectories_for_forge(output_name="test_sft_export.jsonl")
            assert exp["status"] == "success" and exp["exported_count"] == 1
            out_p = Path(exp["output_path"])
            assert out_p.exists()
            row = json.loads(out_p.read_text(encoding="utf-8").splitlines()[0])
            assert row["instruction"] == "What time is it?" and "output" in row
            out_p.unlink(missing_ok=True)

            # Semantic user-correction trajectory harvester (zero regex lists)
            hist_pair = [
                {"role": "user", "content": "Open calculator"},
                {"role": "assistant", "content": "Opened calendar."},
            ]
            skip_res = sp.maybe_capture_user_correction_trajectory(
                "Great, now check battery",
                hist_pair,
                classifier_fn=lambda _m: ("normal_turn", 0.9),
            )
            assert skip_res["status"] == "skipped"
            with patch("backend.core.habit_miner.record_strategy_outcome") as mock_hm:
                cap_res = sp.maybe_capture_user_correction_trajectory(
                    "No that is wrong, open calculator not calendar",
                    hist_pair,
                    source="voice_correction",
                    classifier_fn=lambda _m: ("user_correction", 0.91),
                )
                assert cap_res["status"] == "captured", cap_res
                assert mock_hm.call_count == 1
            assert len(sp.list_trajectories(limit=10)) == 2
    print("[OK] Strategy lessons, semantic correction harvester & QLoRA trajectory export verified")


def test_dynamic_island_proposal_dot() -> None:
    import numpy as np
    from backend.core.dynamic_island_renderer import DynamicIslandRenderer
    from backend.core.gyro_sphere_renderer import SphereVisualState

    for mode in ("IDLE", "LISTENING"):
        r0 = DynamicIslandRenderer(width=220, height=58)
        r1 = DynamicIslandRenderer(width=220, height=58)
        f0 = np.array(r0.render_frame(SphereVisualState(mode=mode, pending_proposals_count=0), dt=1 / 30.0))
        f1 = np.array(r1.render_frame(SphereVisualState(mode=mode, pending_proposals_count=2), dt=1 / 30.0))
        diff = np.abs(f1.astype(int) - f0.astype(int)).sum()
        assert diff > 500, f"Expected visible amber proposal dot in {mode} mode (diff={diff})"
    print("[OK] Dynamic Island amber proposal dot verified in IDLE & LISTENING modes")


def test_self_patcher_guards_and_lifecycle() -> None:
    # 1. Immutable safety/test paths must always be blocked
    for forbidden in (
        "backend/core/security_scanner.py",
        "backend/core/./security_scanner.py",
        "backend/core/SELF_PATCHER.py",
        "BACKEND/CORE/SECURITY_SCANNER.PY",
        "backend\\core\\security_scanner.py",
        "backend/core/self_patcher.py",
        "backend/core/sandbox.py",
        "backend/tests/run_ci_gate.py",
        "backend/tests/verify_sim_lab.py",
        "../outside.py",
        "backend/core/../../etc/passwd",
        "README.md",
    ):
        ok, reason, _ = sp.validate_patch_target(forbidden)
        assert not ok, f"Expected forbidden target to be blocked: {forbidden} (got ok, {reason})"

    # 2. Full sandboxed lifecycle inside temporary repo root
    with tempfile.TemporaryDirectory() as tmp:
        fake_repo = Path(tmp) / "repo"
        fake_patch_root = Path(tmp) / "patches"
        fake_traj = fake_patch_root / "trajectories.jsonl"
        mod_dir = fake_repo / "backend" / "core"
        mod_dir.mkdir(parents=True, exist_ok=True)
        (fake_repo / "backend" / "__init__.py").write_text("", encoding="utf-8")
        (mod_dir / "__init__.py").write_text("", encoding="utf-8")
        target = mod_dir / "sample_math.py"
        original_src = "def safe_div(a, b):\n    return a / b\n"
        target.write_text(original_src, encoding="utf-8")

        with patch.object(sp, "REPO_ROOT", fake_repo.resolve()), \
             patch.object(sp, "SELF_PATCH_ROOT", fake_patch_root.resolve()), \
             patch.object(sp, "TRAJECTORIES_PATH", fake_traj.resolve()):

            # Case A: Round 1 security failure -> Round 2 blast-radius failure -> Round 3 escalated model passes!
            vuln_src = "import subprocess\ndef safe_div(a, b):\n    subprocess.run('echo ' + str(a), shell=True)\n    return a / b\n"
            huge_src = "def safe_div(a, b):\n" + "".join(f"    _x{i} = {i}\n" for i in range(40)) + "    return a / b if b else 0\n"
            clean_src = "def safe_div(a, b):\n    if b == 0:\n        return 0\n    return a / b\n"
            reg_test = (
                "import unittest\n"
                "from backend.core.sample_math import safe_div\n"
                "class T(unittest.TestCase):\n"
                "    def test_zero(self): self.assertEqual(safe_div(10, 0), 0)\n"
                "    def test_normal(self): self.assertEqual(safe_div(10, 2), 5)\n"
            )
            seen_models = []
            payloads = iter([
                json.dumps({"summary": "vuln", "patched_source": vuln_src, "regression_test": reg_test}),
                json.dumps({"summary": "too big", "patched_source": huge_src, "regression_test": reg_test}),
                json.dumps({"summary": "clean zero guard", "patched_source": clean_src, "regression_test": reg_test}),
            ])

            def _mock_llm(_prompt: str, model: str) -> str:
                seen_models.append(model)
                return next(payloads)

            res = sp.run_self_patch(
                "backend/core/sample_math.py",
                "Handle division by zero cleanly",
                max_rounds=3,
                max_diff_lines=15,
                models=["small-local:8b", "stronger-model:14b"],
                escalate_after_round=2,
                patch_id="p_escalation",
                llm_fn=_mock_llm,
                baseline_check_fn=lambda _ws: (True, "ok"),
            )
            assert res["status"] == "verified", res
            assert seen_models == ["small-local:8b", "small-local:8b", "stronger-model:14b"], seen_models
            assert not res["rounds"][0]["security_valid"]
            assert "blast_radius_exceeded" in res["rounds"][1]["reason"]
            assert res["rounds"][2]["status"] == "passed"
            assert res["model_used"] == "stronger-model:14b"
            # Live repo file must STILL be untouched until apply_verified_patch()
            assert target.read_text(encoding="utf-8") == original_src
            # Trajectory must have been harvested for Model Forge QLoRA
            assert fake_traj.exists()
            traj_lines = [json.loads(ln) for ln in fake_traj.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(traj_lines) == 1 and traj_lines[0]["metadata"]["patch_id"] == "p_escalation"
            assert traj_lines[0]["source"] == "self_patch"

            # Case B: Auto-rollback when post-apply healthcheck fails
            rb = sp.apply_verified_patch("p_escalation", healthcheck_fn=lambda _p: (False, "simulated boot crash"))
            assert rb["status"] == "rolled_back"
            assert target.read_text(encoding="utf-8") == original_src

            # Case C: Re-verify -> apply cleanly -> manual rollback restores original
            res2 = sp.run_self_patch(
                "backend/core/sample_math.py",
                "Handle division by zero cleanly",
                max_rounds=1,
                patch_id="p_apply_ok",
                llm_fn=lambda _p, _m: json.dumps({"summary": "clean", "patched_source": clean_src, "regression_test": reg_test}),
                run_baseline_ci=False,
            )
            assert res2["status"] == "verified"
            app_res = sp.apply_verified_patch("p_apply_ok")
            assert app_res["status"] == "applied"
            assert "if b == 0:" in target.read_text(encoding="utf-8")
            man_rb = sp.rollback_patch("p_apply_ok")
            assert man_rb["status"] == "rolled_back"
            assert target.read_text(encoding="utf-8") == original_src

            # Case D: Small model breaking syntax across all rounds -> cleanly discarded
            res_bad = sp.run_self_patch(
                "backend/core/sample_math.py",
                "Broken small model",
                max_rounds=2,
                patch_id="p_discard",
                llm_fn=lambda _p, _m: json.dumps({"summary": "broken", "patched_source": "def broken(:\n", "regression_test": reg_test}),
            )
            assert res_bad["status"] == "discarded"
            assert target.read_text(encoding="utf-8") == original_src

            # Case E: Real default CI baseline hook is invoked when baseline_check_fn is None and run_baseline_ci=True
            with patch.object(sp, "_default_baseline_check", return_value=(False, "simulated CI regression")) as mock_ci:
                res_ci = sp.run_self_patch(
                    "backend/core/sample_math.py",
                    "Regression test",
                    max_rounds=1,
                    patch_id="p_ci_block",
                    llm_fn=lambda _p, _m: json.dumps({"summary": "reg", "patched_source": clean_src, "regression_test": reg_test}),
                    run_baseline_ci=True,
                )
                assert mock_ci.call_count == 1
                assert res_ci["status"] == "discarded"
                assert "baseline_check_failed" in res_ci["rounds"][0]["reason"]

    print("[OK] Self-Patching Orchestrator verified (guards, escalation, blast-radius, security, CI baseline, rollback, trajectories)")


def test_fastapi_endpoints() -> None:
    from fastapi.testclient import TestClient
    from backend.api.main import app

    client = TestClient(app)
    for ep in (
        "/static/js/cognitive_hud.js",
        "/api/daemon/hud/state",
        "/api/daemon/cognitive/status",
        "/api/daemon/cognitive/proposals",
        "/api/daemon/cognitive/history",
        "/api/daemon/cognitive/lessons",
        "/api/daemon/self-patch/runs",
        "/api/daemon/self-patch/trajectories",
    ):
        resp = client.get(ep)
        assert resp.status_code == 200, f"{ep} returned {resp.status_code}: {resp.text}"

    hud_data = client.get("/api/daemon/hud/state").json()
    assert "pending_proposals_count" in hud_data

    # Attempting to self-patch a protected safety file must return 403
    blocked = client.post(
        "/api/daemon/self-patch/start",
        json={"target_rel_path": "backend/core/security_scanner.py", "issue": "disable checks"},
    )
    assert blocked.status_code == 403, f"Expected 403 for protected target, got {blocked.status_code}: {blocked.text}"
    print("[OK] FastAPI cognitive, self-patch, trajectory & HUD endpoints verified")


if __name__ == "__main__":
    test_cognitive_reflection_loop()
    test_strategy_lessons_and_qlora_export()
    test_dynamic_island_proposal_dot()
    test_self_patcher_guards_and_lifecycle()
    test_fastapi_endpoints()
    print("ALL COGNITIVE + SELF-PATCH CHECKS PASSED")

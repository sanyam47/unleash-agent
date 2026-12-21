"""
Focused unit tests for Zero-Hardcoding Semantic Intent Routing, Time-Aware Full-Detail Memory,
Model-Weight Dynamic Pull, and Continuous Voice Brainstorming Mode.
Uses an isolated temp SQLite DB and mocked embeddings/LLM responses.
"""

import datetime
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["UNLEASH_DISABLE_ALERT_SIDE_EFFECTS"] = "1"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core import memory_pilot
from backend.core import agent_tools
from backend.core import unleash_executive
from backend.core import wake_word_listener
from backend.core import fast_path_router
from backend.core import tool_rag


class TestBrainstormAndDynamicMemory(unittest.TestCase):
    def setUp(self):
        from backend.core import task_daemon
        self._tmp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._orig_db_path = memory_pilot.DB_PATH
        self._orig_daemon_db_path = task_daemon.DB_PATH
        memory_pilot.DB_PATH = Path(self._tmp_dir.name) / "test_memory.db"
        memory_pilot.init_memory_db()
        task_daemon.DB_PATH = Path(self._tmp_dir.name) / "test_daemon_tasks.db"
        task_daemon.init_daemon_db()

    def tearDown(self):
        import gc
        from backend.core import task_daemon
        memory_pilot.DB_PATH = self._orig_db_path
        task_daemon.DB_PATH = self._orig_daemon_db_path
        gc.collect()
        self._tmp_dir.cleanup()

    def test_01_structural_date_and_full_transcript_recall_2_days_ago(self):
        iso_two_days_ago = (datetime.datetime.now().date() - datetime.timedelta(days=2)).isoformat()
        parsed = memory_pilot.parse_temporal_filter(f"Check logs from {iso_two_days_ago}")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["days_ago"], 2)

        res_today = memory_pilot.store_voice_session_transcript(
            [
                {"role": "user", "content": "Today we talked about UI styling.", "ts": "2026-11-30T10:00:00"},
                {"role": "assistant", "content": "Let's refine the layout.", "ts": "2026-11-30T10:00:05"},
            ],
            summary="Today UI discussion",
        )
        self.assertEqual(res_today["status"], "success")

        res_old = memory_pilot.store_voice_session_transcript(
            [
                {"role": "user", "content": "Fix the auth token race condition in socket handler", "ts": "2026-11-28T15:00:00"},
                {"role": "assistant", "content": "Wrap token refresh in asyncio.Lock and retry 401 once.", "ts": "2026-11-28T15:00:08"},
            ],
            summary="Fixed auth token race condition",
        )
        two_days_ago_utc = (datetime.datetime.utcnow() - datetime.timedelta(days=2)).replace(microsecond=0).isoformat()
        with memory_pilot.get_db_connection() as conn:
            conn.execute("UPDATE episodic_events SET timestamp = ? WHERE id = ?", (two_days_ago_utc, res_old["event_id"]))
            conn.commit()

        # Recall specifically via structural days_ago=2 with full verbatim transcript
        recalled = memory_pilot.recall_memory("auth race", days_ago=2, include_details=True)
        self.assertTrue(len(recalled) >= 1)
        matched_ids = [r.get("event_id") for r in recalled]
        self.assertIn(res_old["event_id"], matched_ids)
        self.assertNotIn(res_today["event_id"], matched_ids)
        combined_text = " ".join(r.get("content", "") for r in recalled)
        self.assertIn("asyncio.Lock", combined_text)

    def test_02_agent_tools_recall_memory_forwards_time_and_empty_flag(self):
        out_empty = agent_tools.dispatch_tool(
            "recall_memory",
            {"query": "nonexistent topic", "days_ago": 5, "include_details": True},
            {"project_name": "test_proj"},
        )
        self.assertEqual(out_empty["status"], "success")
        self.assertTrue(out_empty["empty"])
        self.assertEqual(out_empty["results"], [])

        memory_pilot.store_voice_session_transcript(
            [{"role": "user", "content": "Check Docker sandbox timeout"}, {"role": "assistant", "content": "Clamped at 7.0s."}],
            summary="Docker sandbox timeout check",
        )
        out_found = agent_tools.dispatch_tool(
            "recall_memory",
            {"query": "Docker sandbox", "days_ago": 0, "include_details": True},
            {"project_name": "test_proj"},
        )
        self.assertEqual(out_found["status"], "success")
        self.assertFalse(out_found["empty"])
        self.assertIn("Clamped at 7.0s", " ".join(r.get("content", "") for r in out_found["results"]))

    def test_03_compact_model_vector_backup_pull_and_empty_refusal(self):
        fake_compact_profile = {
            "param_tier": "compact",
            "scaffolding": {
                "include_ambient_narrative": False,
                "inject_dynamic_app_grounding": False,
                "inject_search_url_hint": False,
                "inject_few_shot_examples": False,
                "json_repair_and_retry": False,
                "executive_temperature": 0.1,
                "executive_num_predict": 180,
            },
        }
        wrong_json = json.dumps({
            "action": "conversational",
            "app": None,
            "url": None,
            "query": None,
            "command": None,
            "metric": None,
            "days_ago": None,
            "target_date": None,
            "include_details": None,
            "reply": "Two days ago we refactored the Mars rover telemetry!",
        })

        with (
            patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_compact_profile),
            patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}),
            patch("backend.core.tool_rag.match_semantic_intent", return_value=("recall_memory", 0.84)),
            patch("urllib.request.urlopen") as mock_open,
        ):
            mock_resp = mock_open.return_value.__enter__.return_value
            mock_resp.read.return_value = json.dumps({"message": {"content": wrong_json}}).encode("utf-8")

            res = unleash_executive.dispatch_semantic_executive_action("what did we discuss parso?", model="unleash-qlora:latest")

        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "recall_memory")
        self.assertEqual(res["status"], "empty")
        self.assertEqual(res["fallback_used"], "harness_memory_pull")
        self.assertIn("couldn't find", res["reply"].lower())

    def test_04_balanced_model_pure_pull_and_inspect_screen_hook(self):
        ev = memory_pilot.store_voice_session_transcript(
            [
                {"role": "user", "content": "Why was HUD losing focus?"},
                {"role": "assistant", "content": "Because WS_EX_NOACTIVATE needed to be set on CreateWindowExW."},
            ],
            summary="HUD focus bug fixed with WS_EX_NOACTIVATE",
        )
        yesterday_utc = (datetime.datetime.utcnow() - datetime.timedelta(days=1)).replace(microsecond=0).isoformat()
        with memory_pilot.get_db_connection() as conn:
            conn.execute("UPDATE episodic_events SET timestamp = ? WHERE id = ?", (yesterday_utc, ev["event_id"]))
            conn.commit()

        fake_balanced = {"param_tier": "balanced", "scaffolding": {"executive_temperature": 0.2}}

        # Case A: Balanced 7B+ emits structured RECALL_MEMORY JSON hook
        recall_calls = []

        def _fake_recall_chat(msgs, model, ollama_url, num_ctx=4096, temperature=0.3, num_predict=260):
            recall_calls.append(msgs)
            if len(recall_calls) == 1:
                return 'RECALL_MEMORY: {"query": "HUD focus bug", "days_ago": 1}'
            return "Yesterday we fixed the HUD focus bug using WS_EX_NOACTIVATE on CreateWindowExW."

        with (
            patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_balanced),
            patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 8192}),
            patch("backend.core.unleash_executive._call_executive_chat_text", side_effect=_fake_recall_chat),
        ):
            res = unleash_executive.dispatch_brainstorm_turn(
                "remember what we fixed yesterday?",
                history=[{"role": "user", "content": "let's debug the window layer"}],
                model="qwen2.5-coder:7b",
            )

        self.assertEqual(res["action"], "recall_memory")
        self.assertEqual(res["status"], "success")
        self.assertIn("WS_EX_NOACTIVATE", res["reply"])
        self.assertIn("debug the window layer", recall_calls[1][1]["content"])
        self.assertIn("WS_EX_NOACTIVATE", recall_calls[1][-1]["content"])

        # Case B: Balanced 7B+ decides on its own to call INSPECT_SCREEN:
        scr_calls = []

        def _fake_screen_chat(msgs, model, ollama_url, num_ctx=4096, temperature=0.3, num_predict=260):
            scr_calls.append(msgs)
            if len(scr_calls) == 1:
                return "INSPECT_SCREEN: diagnose the TypeError on screen"
            return "Line 42 passes None into parse_cfg; add a guard before calling .strip()."

        with (
            patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_balanced),
            patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 8192}),
            patch("backend.core.unleash_executive._call_executive_chat_text", side_effect=_fake_screen_chat),
            patch("backend.core.visual_inspector.inspect_screen_on_demand", return_value={"reply": "VS Code showing TypeError on line 42"}),
            patch("backend.core.desktop_perception.get_ambient_desktop_context", return_value={"narrative": "VS Code active"}),
        ):
            res_scr = unleash_executive.dispatch_brainstorm_turn(
                "see this bug, what could be the problem?",
                history=[],
                model="qwen2.5-coder:7b",
            )
        self.assertEqual(res_scr["action"], "inspect_screen")
        self.assertIn("TypeError", scr_calls[1][0]["content"])
        self.assertIn("line 42", res_scr["reply"].lower())

    def test_05_semantic_fast_path_time_and_cpu_without_regexes(self):
        with (
            patch("backend.core.fast_path_router.match_semantic_intent", return_value=("time_check", 0.89)),
            patch("backend.core.fast_path_router.find_best_app_match", return_value=None),
        ):
            t_res = fast_path_router.try_fast_path_os_dispatch("kya time hua hai?")
        self.assertIsNotNone(t_res)
        self.assertEqual(t_res["action"], "time_check")

        with (
            patch("backend.core.fast_path_router.match_semantic_intent", return_value=("hardware_telemetry", 0.87)),
            patch("backend.core.fast_path_router.find_best_app_match", return_value=None),
            patch("backend.core.fast_path_router.get_live_ram_metrics", return_value={"used_percent": 42, "used_gb": 6.7, "total_gb": 16.0}),
            patch("backend.core.fast_path_router.get_live_gpu_metrics", return_value={"temperature_c": 54, "utilization_percent": 12}),
        ):
            c_res = fast_path_router.try_fast_path_os_dispatch("is my cpu running hot right now?")
        self.assertIsNotNone(c_res)
        self.assertEqual(c_res["action"], "hardware_telemetry")
        self.assertIn("54°C", c_res["reply"])

        # Test tool_rag.match_semantic_intent vector scoring directly with fake vectors
        fake_vecs = {
            "time_check": [1.0, 0.0, 0.0],
            "hardware_telemetry": [0.0, 1.0, 0.0],
            "general_other": [0.0, 0.0, 1.0],
        }
        with (
            patch("backend.core.tool_rag.embed_prompt_cached", return_value=[0.05, 0.98, 0.02]),
            patch("backend.core.tool_rag._ensure_intent_vectors", return_value=fake_vecs),
        ):
            best = tool_rag.match_semantic_intent("check processor load", {"time_check": "a", "hardware_telemetry": "b", "general_other": "c"})
        self.assertIsNotNone(best)
        self.assertEqual(best[0], "hardware_telemetry")

    def test_06_semantic_brainstorm_lifecycle_archival_and_hud_state(self):
        import time
        from backend.api import daemon_router

        with patch("backend.core.tool_rag.match_semantic_intent", return_value=("brainstorm_enter", 0.86)):
            self.assertTrue(wake_word_listener._detect_brainstorm_enter("let us pair debug this"))
        with patch("backend.core.tool_rag.match_semantic_intent", return_value=("brainstorm_exit", 0.88)):
            self.assertTrue(wake_word_listener._detect_brainstorm_exit("okay wrap up for now"))

        wake_word_listener.start_brainstorm_session()
        wake_word_listener._append_brainstorm_turn("user", "Why does AEC drop frames?")
        wake_word_listener._append_brainstorm_turn("assistant", "Check the 40ms loopback resample ratio.")

        with (
            patch("backend.api.daemon_router._hud_ipc_send", return_value=None),
            patch("backend.api.daemon_router.list_active_tasks", return_value=[]),
        ):
            hud = daemon_router.get_hud_state_endpoint()
        self.assertTrue(hud["brainstorm_active"])
        self.assertEqual(hud["brainstorm_turns"], 2)

        # Exit via semantic LLM action ('brainstorm_end') without regex
        with (
            patch("backend.core.wake_word_listener.speak_aloud"),
            patch("backend.core.wake_word_listener.is_speaking", return_value=False),
            patch("backend.core.tool_rag.match_semantic_intent", return_value=None),
            patch("backend.core.unleash_executive.dispatch_brainstorm_turn", return_value={"status": "success", "action": "brainstorm_end", "reply": "Saved and wrapping up."}),
        ):
            next_st = wake_word_listener._handle_brainstorm_utterance("all done thanks", ["unleash"])
        self.assertEqual(next_st, "IDLE")
        self.assertFalse(wake_word_listener._BRAINSTORM_ACTIVE)
        self.assertEqual(len(wake_word_listener._BRAINSTORM_HISTORY), 0)

        deadline = time.monotonic() + 3.0
        found = []
        while time.monotonic() < deadline:
            found = memory_pilot.recall_memory("AEC drop frames", include_details=True)
            if found:
                break
            time.sleep(0.05)

        self.assertTrue(len(found) >= 1)
        self.assertIn("40ms loopback resample ratio", " ".join(r.get("content", "") for r in found))

    def test_07_telemetry_qlora_export_and_multi_step_handoff(self):
        import os
        import tempfile
        import time
        from pathlib import Path

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            tel_path = td_path / "router_telemetry.jsonl"
            rows = [
                {"ts": "2026-12-01T10:00:00", "action": "recall_memory", "model": "unleash-qlora:latest", "status": "success", "fallback_used": "harness_memory_pull", "prompt": "what did we fix yesterday"},
                {"ts": "2026-12-01T10:01:00", "action": "web_lookup", "model": "unleash-qlora:latest", "status": "success", "fallback_used": None, "prompt": "what is AWS"},
            ]
            tel_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            with patch("backend.core.synthetic_studio.DATASETS_DIR", td_path):
                res_only = unleash_executive.export_router_telemetry_qlora(
                    output_filename="rescued_only.jsonl",
                    rescued_only=True,
                    telemetry_path=str(tel_path),
                )
                all_res = unleash_executive.export_router_telemetry_qlora(
                    output_filename="all_routes.jsonl",
                    rescued_only=False,
                    telemetry_path=str(tel_path),
                )
            self.assertEqual(res_only["exported_count"], 1)
            self.assertEqual(all_res["exported_count"], 2)
            sample = json.loads(Path(res_only["path"]).read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(sample["input"], "what did we fix yesterday")
            self.assertEqual(json.loads(sample["output"])["action"], "recall_memory")

            captured = {}
            def fake_react(model, user_prompt, max_steps=12, **kwargs):
                captured["model"] = model
                captured["max_steps"] = max_steps
                return {"status": "success", "reply": "Prepared resume email draft."}

            with (
                patch.dict(os.environ, {"UNLEASH_AGENT_MODEL": "unleash-qlora:latest"}),
                patch("backend.core.agent_engine.run_agentic_react_loop", side_effect=fake_react),
                patch("backend.core.wake_word_listener.speak_aloud"),
                patch.object(wake_word_listener, "_BRAINSTORM_ACTIVE", True),
            ):
                wake_word_listener._BRAINSTORM_HISTORY.clear()
                ack = wake_word_listener.dispatch_complex_background_task("find resume and email rahul")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not any("Prepared resume email draft." in h["content"] for h in wake_word_listener._BRAINSTORM_HISTORY):
                    time.sleep(0.05)
            self.assertIn("background", ack.lower())
            self.assertEqual(captured.get("model"), "unleash-qlora:latest")
            self.assertEqual(captured.get("max_steps"), 12)
            self.assertTrue(any("Prepared resume email draft." in h["content"] for h in wake_word_listener._BRAINSTORM_HISTORY))

    def test_08_persistent_llm_reminders_watchdog_and_dismiss(self):
        from backend.core import task_daemon

        past_local = (datetime.datetime.now() - datetime.timedelta(minutes=5)).replace(microsecond=0).isoformat()
        fut_local = (datetime.datetime.now() + datetime.timedelta(hours=8)).replace(microsecond=0).isoformat()
        sched = memory_pilot.schedule_reminder(
            title="AI Hackathon Deadline",
            event_at=fut_local,
            remind_schedule=[
                {"remind_at_local": past_local, "reason": "Early check"},
                {"remind_at_local": fut_local, "reason": "Final deadline alert"},
            ],
            source="email",
            importance=9,
        )
        self.assertEqual(sched["status"], "success")

        with patch("backend.core.task_daemon.send_desktop_notification", create=True), \
             patch("backend.core.voice_pilot.speak_aloud"):
            tick1 = task_daemon.proactive_watchdog_tick()
            tick2 = task_daemon.proactive_watchdog_tick()

        rem1 = [a for a in tick1["triggered_alerts"] if a.get("type") == "scheduled_reminder"]
        rem2 = [a for a in tick2["triggered_alerts"] if a.get("type") == "scheduled_reminder"]
        self.assertEqual(len(rem1), 1)
        self.assertEqual(rem1[0]["title"], "AI Hackathon Deadline")
        self.assertEqual(len(rem2), 0)

        active = memory_pilot.list_active_reminders()
        self.assertIsNotNone(active[0]["last_reminded_at"])

        dis = memory_pilot.dismiss_reminder("don't remind me again about AI Hackathon")
        self.assertEqual(dis["status"], "success")
        self.assertEqual(dis["dismissed_count"], 1)
        self.assertEqual(len(memory_pilot.list_active_reminders()), 0)

    def test_09_self_healing_gui_uia_vision_popup_and_habit(self):
        from backend.core import gui_pilot, agent_tools

        pre_els = [
            {"name": "Cancel", "type": "Button", "automation_id": "btn_cancel", "is_enabled": True, "has_focus": False, "x": 100, "y": 200, "w": 60, "h": 24},
            {"name": "Send", "type": "Button", "automation_id": "btn_send_1", "is_enabled": True, "has_focus": False, "x": 420, "y": 310, "w": 80, "h": 30},
        ]
        # Scenario A: UIA literal match -> state changed -> saves procedural habit
        snaps_a = [
            {"window_title": "MailApp", "process": "mail.exe", "focused": {"name": "Editor"}, "dialogs": [], "elements": pre_els, "ui_signature": "sig1"},
            {"window_title": "MailApp", "process": "mail.exe", "focused": {"name": "Sent"}, "dialogs": [], "elements": pre_els, "ui_signature": "sig2"},
        ]
        with (
            patch("backend.core.gui_pilot.get_ui_state_snapshot", side_effect=snaps_a),
            patch("backend.core.gui_pilot.desktop_click", return_value={"success": True, "x": 420, "y": 310}) as clk,
        ):
            r_a = agent_tools.dispatch_tool("gui_computer_use", {"action": "click_target", "target": "Send"}, {"project_name": "t_gui"})
        self.assertEqual(r_a["status"], "success")
        self.assertEqual((r_a["x"], r_a["y"]), (420, 310))
        self.assertTrue(r_a["state_changed"])
        clk.assert_called_once()

        # Scenario B: Window moved -> btn_send_1 now at (880, 620) -> resolved via procedural_habit_uia
        moved_els = [
            {"name": "Cancel", "type": "Button", "automation_id": "btn_cancel", "is_enabled": True, "has_focus": False, "x": 500, "y": 500, "w": 60, "h": 24},
            {"name": "Send", "type": "Button", "automation_id": "btn_send_1", "is_enabled": True, "has_focus": False, "x": 880, "y": 620, "w": 80, "h": 30},
        ]
        snaps_b = [
            {"window_title": "MailApp", "process": "mail.exe", "focused": {"name": "Editor"}, "dialogs": [], "elements": moved_els, "ui_signature": "sig1b"},
            {"window_title": "MailApp", "process": "mail.exe", "focused": {"name": "Sent"}, "dialogs": [], "elements": moved_els, "ui_signature": "sig2b"},
        ]
        with (
            patch("backend.core.gui_pilot.get_ui_state_snapshot", side_effect=snaps_b),
            patch("backend.core.gui_pilot.desktop_click", return_value={"success": True, "x": 880, "y": 620}),
        ):
            r_b = gui_pilot.execute_self_healing_gui_action("click_target", target="Send")
        self.assertEqual(r_b["strategy"], "procedural_habit_uia")
        self.assertEqual((r_b["x"], r_b["y"]), (880, 620))

        # Scenario C: Vision fallback when UIA has no matching control
        snaps_c = [
            {"window_title": "PlayerApp", "process": "player.exe", "focused": None, "dialogs": [], "elements": pre_els, "ui_signature": "p1"},
            {"window_title": "PlayerApp", "process": "player.exe", "focused": None, "dialogs": [], "elements": pre_els, "ui_signature": "p2"},
        ]
        with (
            patch("backend.core.gui_pilot.get_ui_state_snapshot", side_effect=snaps_c),
            patch("backend.core.visual_inspector.locate_ui_target", return_value={"status": "success", "x": 512, "y": 384, "engine": "moondream"}),
            patch("backend.core.gui_pilot.desktop_click", return_value={"success": True, "x": 512, "y": 384}),
        ):
            r_c = gui_pilot.execute_self_healing_gui_action("click_target", target="canvas play triangle icon")
        self.assertEqual(r_c["status"], "success")
        self.assertTrue(r_c["strategy"].startswith("vision_fallback"))
        self.assertEqual((r_c["x"], r_c["y"]), (512, 384))

        # Scenario D: Unexpected modal blocker detected post-click
        snaps_d = [
            {"window_title": "Editor", "process": "ed.exe", "focused": {"name": "Text"}, "dialogs": [], "elements": pre_els, "ui_signature": "d1"},
            {"window_title": "Editor", "process": "ed.exe", "focused": {"name": "OK"}, "dialogs": ["Confirm Save Dialog"], "elements": pre_els, "ui_signature": "d2"},
        ]
        with (
            patch("backend.core.gui_pilot.get_ui_state_snapshot", side_effect=snaps_d),
            patch("backend.core.gui_pilot.desktop_click", return_value={"success": True, "x": 420, "y": 310}),
        ):
            r_d = gui_pilot.execute_self_healing_gui_action("click_target", target="Send")
        self.assertEqual(r_d["status"], "blocked")
        self.assertTrue(r_d["blocker_detected"])
        self.assertIn("Confirm Save Dialog", r_d["new_dialogs"])

        # Scenario E: Stalled click -> 1 bounded self-heal retry via vision recovers
        same_snap = {"window_title": "App", "process": "app.exe", "focused": None, "dialogs": [], "elements": pre_els, "ui_signature": "s1"}
        changed_snap = {"window_title": "App", "process": "app.exe", "focused": {"name": "Done"}, "dialogs": [], "elements": pre_els, "ui_signature": "s2"}
        with (
            patch("backend.core.gui_pilot.get_ui_state_snapshot", side_effect=[same_snap, same_snap, changed_snap]),
            patch("backend.core.visual_inspector.locate_ui_target", return_value={"status": "success", "x": 777, "y": 222, "engine": "moondream"}),
            patch("backend.core.gui_pilot.desktop_click", return_value={"success": True, "x": 420, "y": 310}),
        ):
            r_e = gui_pilot.execute_self_healing_gui_action("click_target", target="Send")
        self.assertTrue(r_e["self_heal_attempted"])
        self.assertTrue(r_e["self_heal_recovered"])
        self.assertTrue(r_e["state_changed"])
        self.assertEqual((r_e["x"], r_e["y"]), (777, 222))

    def test_10_adaptive_behavior_decay_feedback_focus_and_goals(self):
        import tempfile
        from pathlib import Path
        from backend.core import habit_miner, task_daemon

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            habit_db = Path(td) / "test_habits.db"
            with patch.object(habit_miner, "DB_PATH", habit_db):
                habit_miner.init_habit_db()

                # 1. Exponential recency decay: 20 stale night rows (40d ago) vs 5 fresh 10AM rows
                old_ts = (datetime.datetime.now() - datetime.timedelta(days=40)).replace(hour=2).isoformat()
                fresh_ts = datetime.datetime.now().replace(hour=10).isoformat()
                with habit_miner.get_db() as hconn:
                    for _ in range(20):
                        hconn.execute(
                            "INSERT INTO activity_log (timestamp, hour_of_day, active_apps, dev_stack) VALUES (?, 2, 'OldApp.exe', 'Legacy')",
                            (old_ts,),
                        )
                    for _ in range(5):
                        hconn.execute(
                            "INSERT INTO activity_log (timestamp, hour_of_day, active_apps, dev_stack) VALUES (?, 10, 'Antigravity.exe', 'Python')",
                            (fresh_ts,),
                        )
                    hconn.commit()

                synth = habit_miner.synthesize_user_habits(half_life_days=7.0)
                self.assertEqual(synth["peak_hours"][0], 10)
                self.assertIn("Daytime developer", synth["summary"])
                self.assertEqual(synth["top_apps"][0], "Antigravity.exe")

                # 2. Habit decay & pruning in sleep-cycle consolidation (90d stale pruned, baseline kept)
                stale_90d = (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(days=90)).isoformat()
                with memory_pilot.get_db_connection() as mconn:
                    mconn.execute(
                        "INSERT INTO procedural_habits (category, habit_key, rule_text, strength, updated_at) VALUES ('temp', 'old_90d_rule', 'Use old tool', 0.8, ?)",
                        (stale_90d,),
                    )
                    mconn.commit()
                cons = memory_pilot.run_sleep_cycle_consolidation()
                self.assertEqual(cons["status"], "success")
                with memory_pilot.get_db_connection() as mconn:
                    stale_row = mconn.execute("SELECT id FROM procedural_habits WHERE habit_key = 'old_90d_rule'").fetchone()
                    base_row = mconn.execute("SELECT id FROM procedural_habits WHERE habit_key = 'primary_browser'").fetchone()
                self.assertIsNone(stale_row)
                self.assertIsNotNone(base_row)

                # 3. Cross-domain goal stitching + reinforcement dismiss + deep-focus alert suppression
                fut_dl = (datetime.datetime.now() + datetime.timedelta(days=2)).replace(microsecond=0).isoformat()
                rem_res = memory_pilot.schedule_reminder(
                    title="Devfolio Hackathon Submission",
                    event_at=fut_dl,
                    remind_schedule=[{"remind_at_local": fut_dl, "reason": "Deadline warning"}],
                    source="email",
                    context_summary="Devfolio repo build test failing before deadline",
                    importance=9,
                )
                self.assertEqual(rem_res["status"], "success")
                goals = memory_pilot.list_long_horizon_goals()
                self.assertTrue(any("Devfolio Hackathon Submission" in g["title"] for g in goals))

                memory_pilot.store_episodic_event(
                    "Devfolio test failure",
                    "Devfolio backend unit tests crashing with timeout error",
                    salience=8,
                    tags="devfolio,error",
                )

                # While deep focus is active, normal goal advisory holds speech (silent HUD), critical still speaks
                with (
                    patch("backend.core.habit_miner.is_user_in_deep_focus", return_value={"in_deep_focus": True, "reasons": ["ide_plus_active_compute"]}),
                    patch("backend.core.task_daemon.send_desktop_notification", create=True),
                    patch("backend.core.voice_pilot.speak_aloud") as spk,
                    patch("backend.core.habit_miner.record_habit_observation"),
                ):
                    tk1 = task_daemon.proactive_watchdog_tick()
                    tk2 = task_daemon.proactive_watchdog_tick()
                goal_advs_1 = [a for a in tk1["triggered_alerts"] if a.get("type") == "goal_advisory"]
                goal_advs_2 = [a for a in tk2["triggered_alerts"] if a.get("type") == "goal_advisory"]
                self.assertEqual(len(goal_advs_1), 1)
                self.assertEqual(len(goal_advs_2), 0)
                self.assertFalse(spk.called)
                latest_alert = task_daemon.get_latest_proactive_alert(max_age_sec=30.0)
                self.assertTrue(latest_alert.get("held_during_focus"))

                # Dismissing twice lowers reinforcement affinity < 0.45 and marks goal dismissed
                memory_pilot.dismiss_reminder("Devfolio Hackathon Submission")
                habit_miner.record_behavior_feedback("Devfolio Hackathon Submission", delta=-0.35, source="manual_mute")
                self.assertLess(habit_miner.get_topic_affinity("Devfolio Hackathon Submission"), 0.45)
                self.assertEqual(len(memory_pilot.list_long_horizon_goals()), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

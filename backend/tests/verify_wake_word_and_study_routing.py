"""Verification tests for strict wake-word gating and study dashboard intent routing."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import backend.core.unleash_executive as je
import backend.core.wake_word_listener as wl


class _FakeOllamaResp:
    def __init__(self, action: str):
        payload = {
            "message": {
                "content": json.dumps({
                    "action": action,
                    "app": None,
                    "url": None,
                    "query": "transformers",
                    "command": None,
                    "metric": None,
                    "days_ago": None,
                    "target_date": None,
                    "include_details": False,
                    "reply": "Checking now.",
                })
            }
        }
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestWakeWordAndStudyRouting(unittest.TestCase):
    @unittest.skipUnless(
        __import__("importlib.util").util.find_spec("sentence_transformers") is not None,
        "Requires optional sentence-transformers embedding model (skipped in minimal CI)",
    )
    def test_compact_backup_intent_prefers_create_dashboard_for_study_dashboards(self):
        self.assertEqual(
            je._resolve_compact_backup_intent("help me study transformer self attention with a dashboard"),
            "create_dashboard",
        )
        self.assertEqual(
            je._resolve_compact_backup_intent("help me study transformer self attention with a"),
            "create_dashboard",
        )
        self.assertEqual(
            je._resolve_compact_backup_intent("what is AWS"),
            "web_lookup",
        )

    def test_semantic_dispatcher_rescues_study_dashboard_from_misrouted_actions(self):
        je._FAST_COMMAND_CACHE.clear()
        fake_dash_res = {
            "status": "success",
            "action": "create_dashboard",
            "reply": "I opened your interactive study dashboard for Transformer Self-Attention in your browser.",
            "dashboard": {"id": "dash_test", "title": "Transformer Self-Attention"},
        }
        fake_profile = {
            "param_tier": "compact",
            "param_b": 3.0,
            "scaffolding": {
                "executive_temperature": 0.1,
                "executive_num_predict": 220,
                "json_repair_and_retry": True,
                "include_ambient_narrative": False,
                "inject_dynamic_app_grounding": False,
                "inject_search_url_hint": True,
                "inject_few_shot_examples": False,
            },
        }
        for wrong_action in ("web_lookup", "brainstorm_start", "conversational", "auxiliary_task"):
            with patch("urllib.request.urlopen", return_value=_FakeOllamaResp(wrong_action)), \
                 patch.object(je, "_execute_parsed_executive_action", return_value=fake_dash_res) as mock_exec, \
                 patch.object(je, "_resolve_compact_backup_intent", return_value="create_dashboard"), \
                 patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_profile), \
                 patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}):
                res = je.dispatch_semantic_executive_action(
                    "help me study transformer self attention with a dashboard",
                    model="unleash-qlora:latest",
                )
                self.assertIsNotNone(res)
                self.assertEqual(mock_exec.call_args[0][0]["action"], "create_dashboard")
                self.assertEqual(res["action"], "create_dashboard")

    def test_wake_word_gating_rejects_non_wake_phrases_and_false_brainstorm(self):
        test_words = ["hey unleash"]
        self.assertEqual(wl.match_wake_word("hello there", wake_words=test_words), (None, ""))
        self.assertEqual(wl.match_wake_word("what is the weather today", wake_words=test_words), (None, ""))
        self.assertEqual(wl.match_wake_word("power battery memory time", wake_words=test_words), (None, ""))
        matched, trailing = wl.match_wake_word("hey unleash help me study transformer self attention with a dashboard", wake_words=test_words)
        self.assertEqual(matched, "hey unleash")
        self.assertIn("transformer self attention with a dashboard", trailing)
        self.assertFalse(wl._detect_brainstorm_enter("help me study transformers self attention with the help of a dash"))

    def test_frontend_standby_and_concurrent_require_wake_word(self):
        html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        voice_js_path = REPO_ROOT / "frontend" / "js" / "voice_hud.js"
        if voice_js_path.exists():
            html += "\n" + voice_js_path.read_text(encoding="utf-8")
        self.assertNotIn("if (isUnleashExecutiveQuery(cleanSpeech)", html)
        self.assertNotIn("if (isExec || (hasWake && cmdAfterWake.length > 2))", html)
        self.assertIn("Strictly ignore ambient speech when in Standby without an explicit wake word!", html)

    def test_dashboard_keeps_active_model_without_swapping(self):
        from backend.core.dashboard_engine import _resolve_dashboard_model
        self.assertEqual(
            _resolve_dashboard_model("http://127.0.0.1:11434", requested_model="unleash-qlora:latest"),
            "unleash-qlora:latest",
        )


if __name__ == "__main__":
    unittest.main()

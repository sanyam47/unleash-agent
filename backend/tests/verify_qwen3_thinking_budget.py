"""Verification tests for Qwen3/thinking-model num_predict budget and non-empty fallback."""

import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.agent_engine import read_ollama_stream_ndjson
from backend.api.main import app


class _DummyHTTPResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestQwen3ThinkingBudget(unittest.TestCase):
    def test_streaming_ndjson_captures_thinking_fallback(self):
        lines = [
            json.dumps({"message": {"role": "assistant", "content": "", "thinking": "Step 1 analyze. "}}).encode() + b"\n",
            json.dumps({"message": {"role": "assistant", "content": "", "thinking": "Step 2 conclude."}, "done": True, "eval_count": 42, "eval_duration": 10_000_000_000}).encode() + b"\n",
        ]
        stream = io.BytesIO(b"".join(lines))
        usage = {}
        seen = []
        content, ev_cnt, _ = read_ollama_stream_ndjson(stream, lambda t: seen.append(t), usage_out=usage)
        self.assertEqual(content, "")
        self.assertEqual(ev_cnt, 42)
        self.assertEqual(usage.get("thinking_text"), "Step 1 analyze. Step 2 conclude.")

    def test_qwen3_lite_edge_gets_full_token_budget_and_fallback_reply(self):
        captured = {}

        def _fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _DummyHTTPResp({
                "message": {
                    "role": "assistant",
                    "content": "",
                    "thinking": "Reasoning trace completed cleanly.",
                },
                "eval_count": 512,
                "eval_duration": 100_000_000_000,
            })

        client = TestClient(app)
        lite_tier = {
            "tier": "lite_edge",
            "chat_profile": {"context_window": 6144, "num_predict_chat": 512, "num_predict_action": 2048},
        }
        with patch("backend.api.chat_router.check_ollama_alive", return_value=True), \
             patch("backend.core.intent_gate.classify_user_action_intent_adaptive", return_value=(False, "chat")), \
             patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value=lite_tier), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = client.post(
                "/api/chat/send",
                json={
                    "model": "huihui_ai/qwen3-abliterated:14b",
                    "messages": [{"role": "user", "content": "Explain binary search vs interpolation search."}],
                    "use_rag": False,
                    "use_vector_kv": False,
                    "agentic": False,
                },
            )
        self.assertEqual(res.status_code, 200)
        self.assertGreaterEqual(captured["payload"]["options"]["num_predict"], 3072)
        self.assertGreaterEqual(captured["timeout"], 360)
        reply = res.json()["reply"]
        self.assertIn("Reasoning trace completed cleanly.", reply)

    def test_standard_model_keeps_fast_512_lite_edge_budget(self):
        captured = {}

        def _fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _DummyHTTPResp({
                "message": {"role": "assistant", "content": "Binary search runs in O(log n)."},
                "eval_count": 10,
                "eval_duration": 1_000_000_000,
            })

        client = TestClient(app)
        lite_tier = {
            "tier": "lite_edge",
            "chat_profile": {"context_window": 6144, "num_predict_chat": 512, "num_predict_action": 2048},
        }
        with patch("backend.api.chat_router.check_ollama_alive", return_value=True), \
             patch("backend.core.intent_gate.classify_user_action_intent_adaptive", return_value=(False, "chat")), \
             patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value=lite_tier), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = client.post(
                "/api/chat/send",
                json={
                    "model": "llama3:8b",
                    "messages": [{"role": "user", "content": "Explain binary search briefly."}],
                    "use_rag": False,
                    "use_vector_kv": False,
                    "agentic": False,
                },
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(captured["payload"]["options"]["num_predict"], 512)
        self.assertEqual(captured["timeout"], 120)
        self.assertEqual(res.json()["reply"], "Binary search runs in O(log n).")

    def test_unknown_custom_model_auto_detects_thinking_and_retries(self):
        calls = []

        def _fake_urlopen(req, timeout=None):
            pl = json.loads(req.data.decode("utf-8"))
            calls.append((pl["options"]["num_predict"], timeout))
            if len(calls) == 1:
                return _DummyHTTPResp({
                    "message": {"role": "assistant", "content": "", "thinking": "Thinking started..."},
                    "eval_count": 512,
                    "eval_duration": 5_000_000_000,
                })
            return _DummyHTTPResp({
                "message": {"role": "assistant", "content": "Final full quality answer.", "thinking": "Done."},
                "eval_count": 900,
                "eval_duration": 9_000_000_000,
            })

        client = TestClient(app)
        lite_tier = {
            "tier": "lite_edge",
            "chat_profile": {"context_window": 6144, "num_predict_chat": 512, "num_predict_action": 2048},
        }
        import backend.api.chat_router as cr
        cr._MODEL_THINKING_CACHE.pop("my-custom-alias:latest", None)
        with patch("backend.api.chat_router.check_ollama_alive", return_value=True), \
             patch("backend.core.intent_gate.classify_user_action_intent_adaptive", return_value=(False, "chat")), \
             patch("backend.core.adaptive_tier.probe_active_compute_tier", return_value=lite_tier), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = client.post(
                "/api/chat/send",
                json={
                    "model": "my-custom-alias:latest",
                    "messages": [{"role": "user", "content": "Solve this puzzle carefully."}],
                    "use_rag": False,
                    "use_vector_kv": False,
                    "agentic": False,
                },
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 512)
        self.assertGreaterEqual(calls[1][0], 3072)
        self.assertGreaterEqual(calls[1][1], 360)
        self.assertEqual(res.json()["reply"], "Final full quality answer.")
        self.assertTrue(cr._MODEL_THINKING_CACHE.get("my-custom-alias:latest"))


if __name__ == "__main__":
    unittest.main()

"""
Regression tests for OS Pilot production hardening:
  1. Dotted acronym & emoji UIA matching (`T.A.V Family 💕` <-> `tav family`).
  2. `_compact_os_loop_snapshot()` prioritizes interactive content roles over titlebar chrome.
  3. Verify-before-speaking gate blocks fake `conversational` action claims and retries with a real tool.
  4. `run_multistep_os_loop()` sends `think: False` and `keep_alive: "10m"` with negative-constraint guidance.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import gui_pilot as gp
from backend.core import unleash_executive as je


def test_dotted_acronym_and_emoji_uia_matching() -> None:
    elements = [
        {"type": "Button", "name": "Minimize", "automation_id": "", "x": 10, "y": 10, "is_enabled": True},
        {"type": "ListItem", "name": "T.A.V Family 💕", "automation_id": "", "x": 120, "y": 240, "is_enabled": True},
        {"type": "ListItem", "name": "A.I. Research Lab", "automation_id": "", "x": 120, "y": 320, "is_enabled": True},
    ]
    for query, expected_name in (
        ("tav family", "T.A.V Family 💕"),
        ("TAV family chat", "T.A.V Family 💕"),
        ("ai research", "A.I. Research Lab"),
    ):
        el, score, strategy = gp._match_uia_element_semantic(query, elements)
        assert el is not None and el["name"] == expected_name, f"{query!r} -> {el} ({score}, {strategy})"
        assert score >= 0.72, f"Expected literal/acronym score >= 0.72 for {query!r}, got {score}"
    print("[OK] Dotted acronym & emoji UIA matching verified")


def test_compact_snapshot_prioritizes_content_over_chrome() -> None:
    chrome = [{"type": "Pane", "name": f"ChromePane{i}"} for i in range(25)]
    contacts = [
        {"type": "ListItem", "name": "T.A.V Family 💕"},
        {"type": "ListItem", "name": "Sanmeet"},
        {"type": "Edit", "name": "Search or start a new chat"},
    ]
    snap = {"window_title": "WhatsApp", "process": "WhatsApp.exe", "elements": chrome + contacts}
    compact = je._compact_os_loop_snapshot(snap, max_elements=45)
    joined = " | ".join(compact["elements"])
    assert "ListItem:T.A.V Family 💕" in joined, joined
    assert "ListItem:Sanmeet" in joined, joined
    assert "Edit:Search or start a new chat" in joined, joined
    # Interactive roles must appear BEFORE raw Pane chrome
    assert compact["elements"][0].startswith("ListItem:")
    print("[OK] OS loop snapshot prioritizes interactive content over titlebar chrome")


def test_verify_before_speaking_gate() -> None:
    class _FakeResp:
        def __init__(self, obj):
            self._raw = json.dumps({"message": {"content": json.dumps(obj)}}).encode("utf-8")
        def read(self):
            return self._raw
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    je._FAST_COMMAND_CACHE.clear()
    fake_profile = {
        "param_tier": "balanced",
        "param_b": 8.0,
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

    # Case 1: Model lies with conversational "Opening YouTube now." -> gate retries -> model emits open_url!
    responses = iter([
        _FakeResp({"action": "conversational", "reply": "Opening YouTube for you now."}),
        _FakeResp({"action": "open_url", "url": "https://www.youtube.com", "reply": "Opening YouTube."}),
    ])
    with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: next(responses)), \
         patch.object(je, "_reply_claims_unexecuted_action", return_value=True), \
         patch.object(je, "_launch_default_os_browser", return_value=True) as mock_br, \
         patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_profile), \
         patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}), \
         patch.object(je, "_resolve_available_executive_model", return_value="mock-model:8b"):
        res = je.dispatch_semantic_executive_action("open youtube", model="mock-model:8b")
        assert res is not None and res["action"] == "open_url", res
        assert res.get("fallback_used") == "verify_gate_retry", res
        assert mock_br.call_count == 1

    # Case 2: Model lies twice -> gate refuses to speak fake claim and returns honest error
    responses_bad = iter([
        _FakeResp({"action": "conversational", "reply": "Opening the chat now."}),
        _FakeResp({"action": "conversational", "reply": "Opening the chat right now."}),
    ])
    with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: next(responses_bad)), \
         patch.object(je, "_reply_claims_unexecuted_action", return_value=True), \
         patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_profile), \
         patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}), \
         patch.object(je, "_resolve_available_executive_model", return_value="mock-model:8b"):
        res_err = je.dispatch_semantic_executive_action("open chat", model="mock-model:8b")
        assert res_err is not None and res_err["status"] == "error" and res_err["action"] == "verify_gate_blocked", res_err

    # Case 3: Premature 1-step `launch_app` on a multi-step goal promotes to `os_loop`
    responses_ms = iter([
        _FakeResp({"action": "launch_app", "app": "WhatsApp", "reply": "Opening WhatsApp."}),
    ])
    with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: next(responses_ms)), \
         patch.object(je, "_is_multistep_os_goal", return_value=True), \
         patch.object(je, "run_multistep_os_loop", return_value={"status": "success", "action": "os_loop", "reply": "Done.", "steps": []}) as mock_loop, \
         patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value=fake_profile), \
         patch("backend.core.adaptive_tier.resolve_ollama_num_ctx", return_value={"allocated_ctx": 4096}), \
         patch.object(je, "_resolve_available_executive_model", return_value="mock-model:8b"):
        res_ms = je.dispatch_semantic_executive_action("open whatsapp, open tav family chat, do not type", model="mock-model:8b")
        assert res_ms is not None and res_ms["action"] == "os_loop", res_ms
        assert res_ms.get("fallback_used") == "multistep_promote_os_loop", res_ms
        assert mock_loop.call_count == 1
    print("[OK] Verify-before-speaking gate & multi-step launch_app->os_loop promotion verified")


def test_os_loop_ollama_payload_flags() -> None:
    captured = {}

    class _FakeResp:
        def read(self):
            return json.dumps({"message": {"content": '{"action":"done","reply":"Done."}'}}).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=25.0):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen), \
         patch.object(je, "_resolve_available_executive_model", return_value="mock-model:8b"):
        res = je.run_multistep_os_loop(
            "open whatsapp, open T.A.V family chat, do not type",
            max_steps=2,
            snapshot_fn=lambda: {"window_title": "WhatsApp", "process": "WhatsApp.exe", "elements": []},
            action_fn=lambda _s: {"status": "success"},
        )
    assert res["status"] == "success"
    assert captured["body"].get("think") is False, captured["body"]
    assert captured["body"].get("keep_alive") == "10m", captured["body"]
    sys_msg = captured["body"]["messages"][0]["content"]
    assert "negative constraints" in sys_msg.lower(), sys_msg
    print("[OK] OS loop sends think:False, keep_alive:10m, and negative-constraint prompt")


if __name__ == "__main__":
    test_dotted_acronym_and_emoji_uia_matching()
    test_compact_snapshot_prioritizes_content_over_chrome()
    test_verify_before_speaking_gate()
    test_os_loop_ollama_payload_flags()
    print("ALL OS PILOT HARDENING CHECKS PASSED")

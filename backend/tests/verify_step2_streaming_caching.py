"""
Automated Verification for Step 2:
1. OpenAI SSE streaming WITH `tools` enabled (chunked text + split tool_calls JSON + cached_tokens + stream_options fallback)
2. Anthropic SSE streaming WITH `tools` enabled (`cache_control` breakpoints, `content_block_start`/`input_json_delta`, cache_read metrics)
3. Google Gemini `streamGenerateContent?alt=sse` WITH `tools` enabled (`text` + `functionCall` + `cachedContentTokenCount`)
4. Local Ollama `/api/chat` NDJSON streaming WITH `tools` enabled (`message.content` + `message.tool_calls` + `prompt_tokens`)
5. End-to-End `/api/chat/send/stream` multi-turn agentic Frontier loop streaming live `event: token` + `\n\n` step separator + RunTracer `cache_hit_rate`
"""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _FakeSSEStream:
    def __init__(self, lines, status_code=200, error_json=None):
        self._lines = lines
        self.status_code = status_code
        self._error_json = error_json or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._error_json).encode("utf-8")

    @property
    def text(self):
        return json.dumps(self._error_json)

    def json(self):
        return self._error_json

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            req = httpx.Request("POST", "https://api.example.com/v1/chat")
            resp = httpx.Response(self.status_code, request=req, json=self._error_json)
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=resp)

    def iter_lines(self):
        for ln in self._lines:
            yield ln


def test_1_openai_streaming_tool_calls_and_usage_fallback():
    print("\n=== [1] Testing OpenAI Streaming With Native `tools` & `stream_options` Fallback ===")
    from backend.core import cloud_llm_client as clc
    from backend.core.agent_tools import get_openai_tool_definitions

    oa_tools = get_openai_tool_definitions(mode="frontier_pro")[:3]
    seen_payloads = []
    call_idx = {"i": 0}

    def fake_stream(self_client, method, url, json=None, headers=None):
        seen_payloads.append(dict(json or {}))
        idx = call_idx["i"]
        call_idx["i"] += 1
        if idx == 0:
            # First call simulates endpoint rejecting stream_options -> auto-retry cleanly without it
            return _FakeSSEStream([], status_code=400, error_json={"error": {"message": "Unknown field stream_options"}})
        return _FakeSSEStream([
            'data: {"choices": [{"delta": {"content": "Checking "}}]}',
            'data: {"choices": [{"delta": {"content": "file.", "tool_calls": [{"index": 0, "id": "tc_1", "function": {"name": "read_file", "arguments": "{\\"file_"}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "path\\": \\"app.py\\"}"}}]}}]}',
            'data: {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 18, "prompt_tokens_details": {"cached_tokens": 800}}}',
            'data: [DONE]',
        ])

    tokens = []
    with mock.patch.object(clc, "get_secret", return_value="sk-oa"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.stream", fake_stream):
        res = clc.call_cloud_llm_chat(
            "cloud:openai:gpt-4o",
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "read app.py"}],
            tools=oa_tools,
            on_token=tokens.append,
        )
    assert "stream_options" in seen_payloads[0]
    assert "stream_options" not in seen_payloads[1]
    assert "".join(tokens) == "Checking file."
    assert res["content"] == "Checking file."
    assert res["tool_calls"] == [{"id": "tc_1", "name": "read_file", "arguments": {"file_path": "app.py"}}]
    assert res["prompt_tokens"] == 1000 and res["cached_tokens"] == 800 and res["eval_count"] == 18

    print("-> PASS: OpenAI SSE streamed text + split tool_calls JSON + cache metrics + stream_options retry verified.")


def test_2_anthropic_streaming_tools_and_prompt_caching():
    print("\n=== [2] Testing Anthropic Streaming With Native `tools` & `cache_control` Breakpoints ===")
    from backend.core import cloud_llm_client as clc
    from backend.core.agent_tools import get_openai_tool_definitions

    oa_tools = get_openai_tool_definitions(mode="frontier_pro")[:3]
    captured = {}

    def fake_stream(self_client, method, url, json=None, headers=None):
        captured["payload"] = json
        return _FakeSSEStream([
            'data: {"type": "message_start", "message": {"usage": {"input_tokens": 1500, "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 300}}}',
            'data: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Inspecting "}}',
            'data: {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "list_dir", "input": {}}}',
            'data: {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\\"dir_"}}',
            'data: {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "path\\": \\".\\"}"}}',
            'data: {"type": "message_delta", "usage": {"output_tokens": 22}}',
        ])

    msgs = [
        {"role": "system", "content": "S" * 1200},
        {"role": "user", "content": "check repo"},
        {"role": "assistant", "content": "ok " + ("x" * 300)},
        {"role": "user", "content": "next step"},
        {"role": "assistant", "content": "checking"},
        {"role": "user", "content": "list root"},
    ]
    tokens = []
    with mock.patch.object(clc, "get_secret", return_value="sk-ant-test"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.stream", fake_stream):
        res = clc.call_cloud_llm_chat(
            "cloud:anthropic:claude-3-5-sonnet-latest",
            msgs,
            tools=oa_tools,
            on_token=tokens.append,
        )

    pl = captured["payload"]
    assert pl["stream"] is True
    assert isinstance(pl["system"], list) and pl["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert pl["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    # History breakpoint at [-3] should carry ephemeral cache_control
    bp = pl["messages"][-3]["content"]
    assert isinstance(bp, list) and bp[-1]["cache_control"] == {"type": "ephemeral"}
    assert "".join(tokens) == "Inspecting "
    assert res["tool_calls"] == [{"id": "tu_1", "name": "list_dir", "arguments": {"dir_path": "."}}]
    assert res["cached_tokens"] == 1200 and res["cache_creation_tokens"] == 300 and res["eval_count"] == 22

    print("-> PASS: Anthropic SSE tool_use streaming + cache_control breakpoints verified.")


def test_3_gemini_and_ollama_streaming_with_tools():
    print("\n=== [3] Testing Gemini & Local Ollama Streaming With Native `tools` Active ===")
    from backend.core import cloud_llm_client as clc
    from backend.core.agent_engine import call_ollama_chat
    from backend.core.agent_tools import get_openai_tool_definitions

    oa_tools = get_openai_tool_definitions(mode="frontier_pro")[:2]
    gem_url = {}

    def fake_gem_stream(self_client, method, url, json=None, headers=None):
        gem_url["url"] = url
        return _FakeSSEStream([
            'data: {"candidates": [{"content": {"parts": [{"text": "Reading "}]}}]}',
            'data: {"candidates": [{"content": {"parts": [{"text": "now."}, {"functionCall": {"name": "read_file", "args": {"file_path": "main.py"}}}]}}], "usageMetadata": {"promptTokenCount": 600, "cachedContentTokenCount": 450, "candidatesTokenCount": 14}}',
        ])

    gem_toks = []
    with mock.patch.object(clc, "get_secret", return_value="AIza-gem"), \
         mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
         mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
         mock.patch("httpx.Client.stream", fake_gem_stream):
        r_gem = clc.call_cloud_llm_chat(
            "cloud:gemini:gemini-2.5-pro",
            [{"role": "user", "content": "read main.py"}],
            tools=oa_tools,
            on_token=gem_toks.append,
        )
    assert ":streamGenerateContent?alt=sse" in gem_url["url"]
    assert "".join(gem_toks) == "Reading now."
    assert r_gem["tool_calls"][0]["name"] == "read_file" and r_gem["cached_tokens"] == 450

    # Local Ollama NDJSON streaming WITH native `tools` active
    class FakeOllamaToolStream:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def __iter__(self):
            yield b'{"message": {"content": "Running tool "}, "done": false}\n'
            yield b'{"message": {"content": "now.", "tool_calls": [{"id": "ol_1", "function": {"name": "list_dir", "arguments": {"dir_path": "."}}}]}, "done": false}\n'
            yield b'{"message": {"content": ""}, "done": true, "prompt_eval_count": 320, "eval_count": 12, "eval_duration": 10000000}\n'

    ol_toks = []
    ol_payloads = []
    def fake_urlopen(req, timeout=None):
        if "/api/chat" in getattr(req, "full_url", ""):
            ol_payloads.append(json.loads(req.data.decode("utf-8")))
            return FakeOllamaToolStream()
        class _EmptyShow:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"
        return _EmptyShow()

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        r_ol = call_ollama_chat(
            "qwen2.5:14b",
            [{"role": "user", "content": "list files"}],
            tools=oa_tools,
            on_token=ol_toks.append,
        )
    assert ol_payloads[0]["stream"] is True and "tools" in ol_payloads[0]
    assert "".join(ol_toks) == "Running tool now."
    assert r_ol["tool_calls"] == [{"id": "ol_1", "name": "list_dir", "arguments": {"dir_path": "."}}]
    assert r_ol["prompt_tokens"] == 320 and r_ol["eval_count"] == 12

    print("-> PASS: Gemini & Ollama streaming with native `tools` verified.")


def test_4_e2e_agentic_stream_step_boundary_and_cache_trace():
    print("\n=== [4] Testing End-to-End Agentic /api/chat/send/stream Live Tokens, Step Separator & Cache Trace ===")
    from fastapi.testclient import TestClient
    from backend.api.main import app
    from backend.core import cloud_llm_client as clc
    from backend.core.run_tracer import get_run_trace

    client = TestClient(app)
    with tempfile.TemporaryDirectory() as td_trace, tempfile.TemporaryDirectory() as td_ws:
        os.environ["UNLEASH_TRACE_DIR"] = td_trace
        try:
            (Path(td_ws) / "info.txt").write_text("hello world\n", encoding="utf-8")
            step_idx = {"i": 0}

            def fake_agentic_stream(self_client, method, url, json=None, headers=None):
                i = step_idx["i"]
                step_idx["i"] += 1
                if i == 0:
                    return _FakeSSEStream([
                        'data: {"choices": [{"delta": {"content": "Step1 thinking.", "tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{\\"file_path\\": \\"info.txt\\"}"}}]}}]}',
                        'data: {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 12, "prompt_tokens_details": {"cached_tokens": 0}}}',
                        'data: [DONE]',
                    ])
                return _FakeSSEStream([
                    'data: {"choices": [{"delta": {"content": "Step2 answer: hello world."}}]}',
                    'data: {"choices": [], "usage": {"prompt_tokens": 1100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 900}}}',
                    'data: [DONE]',
                ])

            with mock.patch.object(clc, "get_secret", return_value="sk-stream-agent"), \
                 mock.patch.object(clc, "fast_preflight_auth_check", return_value=(True, "ok")), \
                 mock.patch.object(clc, "is_air_gapped", return_value=False, create=True), \
                 mock.patch("httpx.Client.stream", fake_agentic_stream):
                sse_res = client.post("/api/chat/send/stream", json={
                    "model": "cloud:openai:gpt-4o",
                    "project_name": "step2_stream_ws",
                    "messages": [{"role": "user", "content": f"In workspace {td_ws}, read info.txt and report its text"}],
                    "agentic": True,
                })
            assert sse_res.status_code == 200, sse_res.text
            body = sse_res.text
            assert "event: token" in body
            assert "Step1 thinking." in body and "Step2 answer: hello world." in body
            assert "\\n\\n" in body  # Clean turn boundary separator emitted between step 1 & step 2

            # Parse final `event: result` payload and inspect RunTracer telemetry
            result_line = [ln for ln in body.splitlines() if ln.startswith("data:") and '"harness_tier"' in ln][-1]
            res_obj = json.loads(result_line[5:].strip())
            assert res_obj["status"] == "completed" and res_obj["harness_tier"] == "frontier"
            tr = get_run_trace(res_obj["run_id"], trace_dir=Path(td_trace))
            end_evt = [e for e in tr["events"] if e["event"] == "run_end"][0]
            assert end_evt["prompt_tokens"] == 2100 and end_evt["cached_tokens"] == 900
            assert end_evt["cache_hit_rate"] > 0.4
        finally:
            os.environ.pop("UNLEASH_TRACE_DIR", None)

    print("-> PASS: End-to-end agentic SSE streaming with tools, step boundary & RunTracer cache hit telemetry verified.")


def main():
    test_1_openai_streaming_tool_calls_and_usage_fallback()
    test_2_anthropic_streaming_tools_and_prompt_caching()
    test_3_gemini_and_ollama_streaming_with_tools()
    test_4_e2e_agentic_stream_step_boundary_and_cache_trace()
    print("\n=== ALL STEP 2 STREAMING & PROMPT CACHING VERIFICATION TESTS PASSED! ===")


if __name__ == "__main__":
    main()

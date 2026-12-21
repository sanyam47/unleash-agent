"""Verification suite for Live Webcam Vision Q&A and LLM-Decided Study & Research Dashboards."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.agent_tools import dispatch_tool, get_tool_schemas
from backend.core.dashboard_engine import (
    extract_dashboard_from_text,
    get_dashboard_spec,
    render_dashboard_html,
    save_dashboard_spec,
)
from backend.core.fast_path_router import try_fast_path_os_dispatch
from backend.core.visual_inspector import inspect_webcam_on_demand


def test_agent_tools_expose_webcam_and_dashboard():
    pro_names = {t["name"] for t in get_tool_schemas(mode="frontier_pro")}
    full_names = {t["name"] for t in get_tool_schemas(mode="full")}
    for req in ("inspect_webcam", "render_dashboard"):
        assert req in pro_names, f"Missing {req} in frontier_pro schemas"
        assert req in full_names, f"Missing {req} in full schemas"


def test_webcam_vision_qa_and_semantic_route():
    with tempfile.TemporaryDirectory() as td:
        cam_img = Path(td) / "_webcam_probe.jpg"
        im = Image.new("RGB", (160, 120), (40, 35, 30))
        ImageDraw.Draw(im).ellipse([50, 30, 110, 90], fill=(160, 110, 65))
        im.save(cam_img)

        with patch(
            "backend.core.vision_pilot.capture_camera_photo",
            return_value={"success": True, "path": str(cam_img), "width": 160, "height": 120},
        ), patch(
            "backend.core.visual_inspector.analyze_image_with_vision",
            return_value={"status": "success", "engine": "moondream:latest", "analysis": "You are holding a walnut.", "image_path": str(cam_img)},
        ):
            res = inspect_webcam_on_demand("What is this in my hand?")
            assert res["status"] == "success"
            assert "walnut" in res["reply"].lower()
            assert res["image_path"] == str(cam_img)

            # Test via agent tool dispatcher
            t_res = dispatch_tool("inspect_webcam", {"prompt": "Identify this item"}, context={})
            assert t_res["status"] == "success" and "walnut" in t_res["reply"].lower()

        # Verify clean error when camera is unavailable (must not return fake desktop perception)
        with patch("backend.core.vision_pilot.capture_camera_photo", return_value={"success": False, "error": "No camera"}):
            err_res = inspect_webcam_on_demand("What is this?")
            assert err_res["status"] == "error" and "No camera" in err_res["reply"]

    # Verify semantic router selects inspect_webcam when embeddings are online
    with patch(
        "backend.core.visual_inspector.inspect_webcam_on_demand",
        return_value={"status": "success", "reply": "Looks like a walnut."},
    ):
        routed = try_fast_path_os_dispatch("look at this object in my hand through the webcam and tell me what it is")
        if routed is not None:
            assert routed["action"] == "inspect_webcam", f"Expected inspect_webcam, got {routed}"


def test_dashboard_extraction_api_and_tool_dispatch():
    plain_reply, none_dash = extract_dashboard_from_text("Just a normal concise text reply with no dashboard.")
    assert none_dash is None and "concise text reply" in plain_reply

    llm_out = (
        "Here is an overview of Self-Attention in Transformers.\n\n"
        "```dashboard\n"
        '{"title":"Transformer Attention Study Canvas","subtitle":"Scaled Dot-Product Mechanics",'
        '"category":"study",'
        '"metrics":[{"label":"Complexity","value":"O(n^2)","note":"Sequence length"}],'
        '"charts":[{"title":"Cost vs Length","type":"bar","labels":["128","512","2048"],"values":[16,256,4096],"unit":"k"}],'
        '"steps":[{"step":"Q, K, V Projections","detail":"Linear transforms of token embeddings"}],'
        '"cards":[{"title":"Key Formula","badge":"Core","body":"softmax(QK^T / sqrt(d_k))V","bullets":["Multi-head splits subspaces"]}]}\n'
        "```"
    )
    cleaned, parsed = extract_dashboard_from_text(llm_out)
    assert "```dashboard" not in cleaned and "Self-Attention" in cleaned
    assert parsed and parsed["title"] == "Transformer Attention Study Canvas"

    saved = save_dashboard_spec(parsed)
    loaded = get_dashboard_spec(saved["id"])
    assert loaded and loaded["title"] == saved["title"]

    html_doc = render_dashboard_html(saved)
    assert "Transformer Attention Study Canvas" in html_doc and "O(n^2)" in html_doc and "Q, K, V Projections" in html_doc

    tool_res = dispatch_tool("render_dashboard", {"title": "OS Deadlocks Study", "cards": [{"title": "Coffman Conditions", "bullets": ["Mutual Exclusion"]}]}, context={})
    assert tool_res["status"] == "success" and tool_res["dashboard"]["id"].startswith("dash_")

    # FastAPI endpoints verification
    from fastapi.testclient import TestClient
    from backend.api.main import app

    client = TestClient(app)
    r_json = client.get(f"/api/dashboard/{saved['id']}")
    assert r_json.status_code == 200 and r_json.json()["dashboard"]["title"] == saved["title"]

    r_html = client.get(f"/api/dashboard/view/{saved['id']}")
    assert r_html.status_code == 200 and "Transformer Attention Study Canvas" in r_html.text


def test_capability_harness_freeform_vs_structured():
    from backend.core.adaptive_tier import resolve_dashboard_generation_mode
    from backend.core.dashboard_engine import _sanitize_freeform_html, generate_dashboard_for_topic

    with patch("backend.core.privacy_mode.get_privacy_mode", return_value="hybrid"):
        assert resolve_dashboard_generation_mode("gemini-2.5-flash")["mode"] == "freeform_html"
        assert resolve_dashboard_generation_mode("cloud:groq:llama-3.3-70b-versatile")["mode"] == "structured"
        assert resolve_dashboard_generation_mode("qwen2.5:14b")["mode"] == "freeform_html"
        assert resolve_dashboard_generation_mode("unleash-qlora:latest")["mode"] == "structured"
        assert resolve_dashboard_generation_mode("mistral:7b")["mode"] == "structured"

    with patch("backend.core.privacy_mode.get_privacy_mode", return_value="air_gapped"):
        assert resolve_dashboard_generation_mode("gemini-2.5-flash")["mode"] == "structured"
        assert resolve_dashboard_generation_mode("qwen2.5:32b")["mode"] == "freeform_html"

    # External CDN script must be stripped while valid inline script stays
    dirty_html = (
        '<!doctype html><html><head><title>Algo Lab</title>'
        '<script src="https://cdn.example.com/chart.js"></script>'
        '<style>body{background:#090a0d;color:#fff;}</style></head>'
        '<body><div id="app">Interactive Graph</div><script>window._ok=1;</script></body></html>'
    )
    sanitized = _sanitize_freeform_html(dirty_html)
    assert sanitized and "cdn.example.com" not in sanitized and "window._ok=1" in sanitized

    # Truncated <script> must be rejected
    assert _sanitize_freeform_html("<html><body><script>const x = 1;") is None

    # Capable model produces freeform HTML dashboard; broken HTML falls back cleanly to structured JSON
    with patch("backend.core.privacy_mode.is_frontier_allowed", return_value=True), \
         patch("backend.core.privacy_mode.get_privacy_mode", return_value="hybrid"), \
         patch("backend.core.gemini_client.gemini_available", return_value=True), \
         patch("backend.core.gemini_client._call_gemini", return_value='{"title":"Attention SVG Simulator","subtitle":"Freeform Interactive UI","category":"study","html":' + __import__("json").dumps(dirty_html) + '}'):
        ff_dash = generate_dashboard_for_topic("interactive attention visualizer")
        assert ff_dash["mode"] == "freeform_html"
        assert "Interactive Graph" in render_dashboard_html(ff_dash)

    with patch("backend.core.privacy_mode.is_frontier_allowed", return_value=True), \
         patch("backend.core.privacy_mode.get_privacy_mode", return_value="hybrid"), \
         patch("backend.core.gemini_client.gemini_available", return_value=True), \
         patch("backend.core.gemini_client._call_gemini", side_effect=[
             "<html><body><script>broken truncated",
             '{"title":"Fallback Study Canvas","subtitle":"Structured","category":"study","cards":[{"title":"Core Idea","badge":"Fallback","body":"Recovered cleanly","bullets":["Step 1"]}]}',
         ]):
        fb_dash = generate_dashboard_for_topic("test fallback on broken freeform")
        assert fb_dash["mode"] == "structured" and fb_dash["title"] == "Fallback Study Canvas"


def main():
    test_agent_tools_expose_webcam_and_dashboard()
    test_webcam_vision_qa_and_semantic_route()
    test_dashboard_extraction_api_and_tool_dispatch()
    test_capability_harness_freeform_vs_structured()
    print("WEBCAM VISION & DASHBOARD CANVAS VERIFICATION PASSED")


if __name__ == "__main__":
    main()

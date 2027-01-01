"""
Unit & Integration Tests for Unleash-Agent Image Generation Subsystem.

Covers:
1. Config persistence, validation, and explicit user provider override (never overridden).
2. 2-Axis Policy resolution:
   - Axis 1: compact model tier -> 2-field schema (no reference_images); balanced/frontier -> full schema.
   - Axis 2: auto priority (comfyui -> a1111 -> active cloud model key -> fallback cloud key -> honest not_configured).
3. Mocked end-to-end provider paths (gemini, openai generate + edit, a1111, comfyui).
4. Asset storage + sidecar metadata JSON + parent_id linking for edits.
5. Security: path traversal rejection (../, absolute paths, non-png), auth enforcement, zero key leakage.
6. Honest errors: empty prompt, HTTP 429 / connection failure, missing provider.
7. Tool dispatcher (`dispatch_tool("generate_image", ...)`) and harness wiring checks.
8. FastAPI `/api/images/*` endpoints via TestClient.
"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core import image_gen  # noqa: E402
from backend.core.agent_tools import dispatch_tool, get_tool_schemas  # noqa: E402

# Minimal valid 1x1 PNG bytes
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


class _FakeResp:
    def __init__(self, payload, status: int = 200):
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestImageGenSubsystem(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.orig_images_dir = image_gen.IMAGES_DIR
        self.orig_cfg_file = image_gen.CONFIG_FILE
        image_gen.IMAGES_DIR = self.tmp_path / "generated_images"
        image_gen.IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        image_gen.CONFIG_FILE = self.tmp_path / "image_gen_config.json"

    def tearDown(self) -> None:
        image_gen.IMAGES_DIR = self.orig_images_dir
        image_gen.CONFIG_FILE = self.orig_cfg_file
        self._tmp.cleanup()

    def test_config_validation_and_persistence(self) -> None:
        cfg = image_gen.save_image_gen_config({"provider": "gemini", "comfyui_url": "http://127.0.0.1:8188/"})
        self.assertEqual(cfg["provider"], "gemini")
        self.assertEqual(cfg["comfyui_url"], "http://127.0.0.1:8188")
        self.assertEqual(image_gen.load_image_gen_config()["provider"], "gemini")

        with self.assertRaises(ValueError):
            image_gen.save_image_gen_config({"provider": "nonexistent"})
        with self.assertRaises(ValueError):
            image_gen.save_image_gen_config({"comfyui_url": "ftp://bad-scheme"})

    def test_axis1_schema_adaptation(self) -> None:
        with mock.patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value={"param_tier": "compact"}):
            sch_c = image_gen.get_generate_image_schema("small:1.5b")
        self.assertEqual(set(sch_c["parameters"].keys()), {"prompt", "aspect_ratio"})

        with mock.patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value={"param_tier": "balanced"}):
            sch_b = image_gen.get_generate_image_schema("qwen3:14b")
        self.assertIn("reference_images", sch_b["parameters"])

        with mock.patch("backend.core.adaptive_tier.get_model_parameter_profile", return_value={"param_tier": "frontier"}):
            sch_f = image_gen.get_generate_image_schema("cloud:gemini:gemini-3.5-flash")
        self.assertIn("reference_images", sch_f["parameters"])

    def test_axis2_provider_priority_and_override(self) -> None:
        # Explicit user config ALWAYS wins even when other providers are available
        cfg = {**image_gen.DEFAULT_CONFIG, "provider": "openai"}
        avail = {
            "comfyui": {"available": True},
            "a1111": {"available": True},
            "gemini": {"available": True},
            "openai": {"available": True},
        }
        pol = image_gen.resolve_image_gen_policy("cloud:gemini:test", cfg=cfg, availability=avail)
        self.assertEqual(pol["provider"], "openai")
        self.assertTrue(pol["explicit"])

        # Auto: prefers local ComfyUI first
        cfg_auto = {**image_gen.DEFAULT_CONFIG, "provider": "auto"}
        pol_local = image_gen.resolve_image_gen_policy("cloud:openai:gpt-4o", cfg=cfg_auto, availability=avail)
        self.assertEqual(pol_local["provider"], "comfyui")
        self.assertTrue(pol_local["is_local"])

        # Auto with no local: matches active cloud LLM provider (OpenAI chat -> OpenAI image key)
        no_local = {
            "comfyui": {"available": False},
            "a1111": {"available": False},
            "gemini": {"available": True},
            "openai": {"available": True},
        }
        pol_oai = image_gen.resolve_image_gen_policy("cloud:openai:gpt-5", cfg=cfg_auto, availability=no_local)
        self.assertEqual(pol_oai["provider"], "openai")
        self.assertFalse(pol_oai["is_local"])

        # Auto with nothing configured -> honest None
        none_avail = {k: {"available": False} for k in ("comfyui", "a1111", "gemini", "openai")}
        pol_none = image_gen.resolve_image_gen_policy("local:1.5b", cfg=cfg_auto, availability=none_avail)
        self.assertIsNone(pol_none["provider"])

    def test_path_traversal_protection(self) -> None:
        self.assertIsNone(image_gen.resolve_safe_image_path("../secret.png"))
        self.assertIsNone(image_gen.resolve_safe_image_path("..\\secret.png"))
        self.assertIsNone(image_gen.resolve_safe_image_path("sub/img.png"))
        self.assertIsNone(image_gen.resolve_safe_image_path("img.txt"))
        self.assertIsNone(image_gen.resolve_safe_image_path(""))
        ok_path = image_gen.resolve_safe_image_path("img_12345_abcd1234.png")
        self.assertIsNotNone(ok_path)
        self.assertEqual(ok_path.parent.resolve(), image_gen.IMAGES_DIR.resolve())

    def test_gemini_generation_and_metadata(self) -> None:
        image_gen.save_image_gen_config({"provider": "gemini"})
        b64 = base64.b64encode(_TINY_PNG).decode("ascii")
        with mock.patch.object(image_gen, "_get_cloud_api_key", return_value="fake-gemini-key"), \
             mock.patch("urllib.request.urlopen", return_value=_FakeResp({"predictions": [{"bytesBase64Encoded": b64}]})):
            res = image_gen.generate_image("A neon cyber desk", aspect_ratio="16:9")

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["provider"], "gemini")
        self.assertEqual(res["aspect_ratio"], "16:9")
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(Path(res["path"]).read_bytes(), _TINY_PNG)
        listed = image_gen.list_generated_images()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["prompt"], "A neon cyber desk")

    def test_openai_edit_links_parent_id(self) -> None:
        # Seed a parent image first
        parent = image_gen._save_asset(_TINY_PNG, prompt="orig", aspect_ratio="1:1", provider="openai", model="gpt-image-1")
        image_gen.save_image_gen_config({"provider": "openai"})
        b64 = base64.b64encode(_TINY_PNG).decode("ascii")
        with mock.patch.object(image_gen, "_get_cloud_api_key", return_value="fake-oai-key"), \
             mock.patch("urllib.request.urlopen", return_value=_FakeResp({"data": [{"b64_json": b64}]})) as m_open:
            res = image_gen.generate_image("Make it brighter", reference_images=[parent["filename"]])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["parent_id"], parent["image_id"])
        # Verify edits endpoint was called (not generations)
        req_obj = m_open.call_args[0][0]
        self.assertIn("/images/edits", req_obj.full_url)

    def test_async_local_a1111_job(self) -> None:
        image_gen.save_image_gen_config({"provider": "a1111", "async_local": True})
        b64 = base64.b64encode(_TINY_PNG).decode("ascii")
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp({"images": [b64]})), \
             mock.patch.object(image_gen, "_notify_hud_sse") as m_sse:
            queued = image_gen.generate_image("A quiet cabin")
            self.assertEqual(queued["status"], "queued")
            job_id = queued["job_id"]
            # Wait briefly for daemon worker thread
            for _ in range(40):
                st = image_gen.get_image_job_status(job_id)
                if st["status"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(st["status"], "completed")
        self.assertTrue(Path(st["path"]).is_file())
        self.assertTrue(m_sse.called)

    def test_comfyui_sync_path(self) -> None:
        image_gen.save_image_gen_config({"provider": "comfyui"})

        def _fake_urlopen(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/object_info/" in url:
                return _FakeResp({"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["sdxl_turbo.safetensors"]]}}}})
            if url.endswith("/prompt"):
                return _FakeResp({"prompt_id": "pid-123"})
            if "/history/" in url:
                return _FakeResp({"pid-123": {"outputs": {"9": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}})
            if "/view?" in url:
                return _FakeResp(_TINY_PNG)
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = image_gen.generate_image("A blue robot", force_sync=True)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["model"], "comfyui:sdxl_turbo.safetensors")

    def test_comfyui_native_resolution_sd15_vs_sdxl(self) -> None:
        self.assertEqual(image_gen._resolve_comfy_size("DreamShaper_8_pruned.safetensors", "1:1"), (512, 512))
        self.assertEqual(image_gen._resolve_comfy_size("DreamShaper_8_pruned.safetensors", "16:9"), (768, 432))
        self.assertEqual(image_gen._resolve_comfy_size("v1-5-pruned-emaonly.safetensors", "9:16"), (432, 768))
        self.assertEqual(image_gen._resolve_comfy_size("sd_xl_turbo_1.0_fp16.safetensors", "1:1"), (1024, 1024))
        self.assertEqual(image_gen._resolve_comfy_size("flux1-dev.safetensors", "16:9"), (1344, 768))

    def test_honest_errors(self) -> None:
        # Empty prompt
        res_empty = image_gen.generate_image("   ")
        self.assertEqual(res_empty["status"], "error")

        # Not configured
        with mock.patch.object(image_gen, "get_provider_availability", return_value={
            k: {"available": False} for k in ("comfyui", "a1111", "gemini", "openai")
        }):
            res_nc = image_gen.generate_image("A cat")
        self.assertEqual(res_nc["status"], "not_configured")

        # Provider error
        image_gen.save_image_gen_config({"provider": "gemini"})
        with mock.patch.object(image_gen, "_get_cloud_api_key", return_value="k"), \
             mock.patch("urllib.request.urlopen", side_effect=RuntimeError("HTTP 429 quota exceeded")):
            res_err = image_gen.generate_image("A dog")
        self.assertEqual(res_err["status"], "error")
        self.assertIn("429", res_err["error"])

    def test_dispatch_tool_and_harness_schemas(self) -> None:
        # Present in frontier and frontier_pro schemas
        f_names = {t["name"] for t in get_tool_schemas("frontier")}
        fp_names = {t["name"] for t in get_tool_schemas("frontier_pro")}
        self.assertIn("generate_image", f_names)
        self.assertIn("generate_image", fp_names)

        # Present in balanced and compact hot tool sets
        from backend.core.balanced_harness import BALANCED_CORE_HOT_TOOLS
        from backend.core.compact_harness import COMPACT_CORE_HOT_TOOLS
        self.assertIn("generate_image", BALANCED_CORE_HOT_TOOLS)
        self.assertIn("generate_image", COMPACT_CORE_HOT_TOOLS)

        # Dispatch wiring works
        image_gen.save_image_gen_config({"provider": "gemini"})
        b64 = base64.b64encode(_TINY_PNG).decode("ascii")
        with mock.patch.object(image_gen, "_get_cloud_api_key", return_value="fake"), \
             mock.patch("urllib.request.urlopen", return_value=_FakeResp({"predictions": [{"bytesBase64Encoded": b64}]})):
            out = dispatch_tool("generate_image", {"prompt": "Minimalist icon", "aspect_ratio": "1:1"}, {"project_name": "p", "model": "cloud:gemini:test"})
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["url"].startswith("/api/images/"))

    def test_fastapi_router_security_and_serving(self) -> None:
        from fastapi.testclient import TestClient
        from backend.api.main import app

        client = TestClient(app)

        # Config never leaks API keys
        with mock.patch.object(image_gen, "_get_cloud_api_key", return_value="super-secret-key-xyz"), \
             mock.patch.object(image_gen, "_probe_http_ok", return_value=False):
            r = client.get("/api/images/config")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("super-secret-key-xyz", r.text)

        # Proxied (non-localhost) POST /config is blocked
        r_proxy = client.post("/api/images/config", json={"provider": "openai"}, headers={"X-Forwarded-For": "100.1.2.3"})
        self.assertEqual(r_proxy.status_code, 403)

        # Path traversal blocked
        r_trav = client.get("/api/images/..%2Fsecret.png")
        self.assertIn(r_trav.status_code, (400, 404))

        # Serve + delete valid image
        saved = image_gen._save_asset(_TINY_PNG, prompt="t", aspect_ratio="1:1", provider="gemini", model="m")
        r_get = client.get(f"/api/images/{saved['filename']}")
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.headers["content-type"], "image/png")
        self.assertEqual(r_get.content, _TINY_PNG)

        r_list = client.get("/api/images/")
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.json()["images"]), 1)

        r_del = client.delete(f"/api/images/{saved['filename']}")
        self.assertEqual(r_del.status_code, 200)
        self.assertFalse(Path(saved["path"]).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

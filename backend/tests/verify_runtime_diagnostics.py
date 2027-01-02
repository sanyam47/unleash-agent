import builtins
import concurrent.futures
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.core import account_hub, browser_gate, credential_vault, os_notification_listener, runtime_diagnostics, tool_rag, vision_pilot


class TestRuntimeDiagnostics(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._patches = [
            patch.object(runtime_diagnostics, "DATA_DIR", tmp),
            patch.object(runtime_diagnostics, "DIAGNOSTICS_FILE", tmp / "runtime_diagnostics.json"),
            patch.object(account_hub, "DATA_DIR", tmp),
            patch.object(account_hub, "STATE_FILE", tmp / "connected_accounts.json"),
            patch.object(os_notification_listener, "OS_NOTIF_CONFIG_FILE", tmp / "os_notif.json"),
            patch.object(credential_vault, "DATA_DIR", tmp),
            patch.object(credential_vault, "MASTER_KEY_FILE", tmp / ".vault_master.key"),
            patch.object(credential_vault, "VAULT_ENC_FILE", tmp / "vault.enc"),
        ]
        for p in self._patches:
            p.start()
        os_notification_listener._STOP_EVENT.clear()

    def tearDown(self) -> None:
        os_notification_listener._STOP_EVENT.set()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_dedupe_ring_cap_and_clear(self) -> None:
        e1 = runtime_diagnostics.record_diagnostic(
            "Tool RAG", "fallback", "Ollama down", fallback="MiniLM", fix_hint="ollama serve"
        )
        e2 = runtime_diagnostics.record_diagnostic(
            "Tool RAG", "fallback", "Ollama down", fallback="MiniLM", fix_hint="ollama serve"
        )
        self.assertIsNotNone(e1)
        self.assertIsNotNone(e2)
        self.assertEqual(e1["id"], e2["id"])
        self.assertEqual(e2["count"], 2)

        # Ring cap at _MAX_ENTRIES (200)
        for i in range(runtime_diagnostics._MAX_ENTRIES + 15):
            runtime_diagnostics.record_diagnostic(f"Feat-{i}", "warning_bad", f"Reason {i}")
        items = runtime_diagnostics.list_diagnostics(limit=200)
        self.assertEqual(len(items), runtime_diagnostics._MAX_ENTRIES)
        # Invalid status normalized to 'error'
        self.assertEqual(items[0]["status"], "error")

        removed = runtime_diagnostics.clear_diagnostics()
        self.assertEqual(removed, runtime_diagnostics._MAX_ENTRIES)
        self.assertEqual(runtime_diagnostics.list_diagnostics(), [])

    def test_thread_safe_recording(self) -> None:
        def _write(i: int) -> None:
            runtime_diagnostics.record_diagnostic("Concurrent", "fallback", f"Worker {i % 3}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(_write, range(24)))
        items = runtime_diagnostics.list_diagnostics()
        self.assertEqual(len(items), 3)
        self.assertEqual(sum(x["count"] for x in items), 24)

    def test_cross_platform_readiness_probe(self) -> None:
        with (
            patch.object(runtime_diagnostics, "_probe_ollama", return_value=(True, "llava:latest")),
            patch.object(runtime_diagnostics, "_has_module", side_effect=lambda m: m == "playwright"),
            patch.object(runtime_diagnostics, "_playwright_chromium_installed", return_value=False),
            patch.object(runtime_diagnostics, "_docker_present", return_value=False),
            patch.object(runtime_diagnostics, "_tailscale_present", return_value=False),
            patch("backend.core.runtime_diagnostics.shutil.which", return_value=None),
        ):
            mac_items = {r["id"]: r for r in runtime_diagnostics.probe_system_readiness("darwin")}

        self.assertEqual(mac_items["ollama"]["status"], "ready")
        self.assertEqual(mac_items["local_vlm"]["status"], "ready")
        self.assertEqual(mac_items["playwright"]["status"], "missing_dep")
        self.assertEqual(mac_items["playwright"]["fix_hint"], "playwright install chromium")
        self.assertEqual(mac_items["docker"]["fix_hint"], "brew install --cask docker")
        self.assertEqual(mac_items["os_notifications"]["status"], "unsupported")
        self.assertEqual(mac_items["tailscale"]["severity"], "info")

    def test_real_fallback_hooks_emit_entries(self) -> None:
        # 1. account_hub.open_browser_login_window (Playwright missing)
        br_acct = account_hub.upsert_account({
            "label": "Web Site",
            "connector_type": "browser_session",
            "login_url": "https://example.com/login",
        })
        with patch("importlib.util.find_spec", return_value=None):
            res = account_hub.open_browser_login_window(br_acct["id"])
        self.assertEqual(res["status"], "error")

        # 2. vision_pilot.capture_camera_photo (cv2 missing)
        real_import = builtins.__import__

        def _block_deps(name, *args, **kwargs):
            if name in ("cv2", "playwright", "playwright.sync_api"):
                raise ImportError(f"blocked {name}")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=_block_deps):
            cam = vision_pilot.capture_camera_photo()
            self.assertFalse(cam["success"])
            proj_dir = Path(self._tmp.name) / "proj"
            proj_dir.mkdir(parents=True, exist_ok=True)
            (proj_dir / "index.html").write_text("<html><body>hi</body></html>", encoding="utf-8")
            gate = browser_gate.audit_workspace_runtime(proj_dir)
            self.assertTrue(gate["valid"])

        # 3. tool_rag._embed_batch_resilient (Ollama offline -> MiniLM)
        with (
            patch.object(tool_rag, "_ollama_embed_batch", return_value=None),
            patch.object(tool_rag, "_local_worker_embed_batch", return_value=[[0.1, 0.2]]),
        ):
            vecs, eng = tool_rag._embed_batch_resilient(["hello"])
        self.assertEqual(eng, "minilm")
        self.assertEqual(vecs, [[0.1, 0.2]])

        # 4. os_notification_listener enabled on macOS -> unsupported recorded
        with patch.object(os_notification_listener, "probe_os_notification_backend", return_value={
            "platform": "macos",
            "supported": False,
            "available": False,
            "backend": "unsupported_macos_sandbox",
            "reason": "macOS blocks third-party Notification Center access.",
        }):
            os_notification_listener.configure_os_notifications({"enabled": True})

        events = runtime_diagnostics.list_diagnostics()
        features = {(e["feature"], e["status"]) for e in events}
        self.assertIn(("Playwright Browser Engine", "blocked"), features)
        self.assertIn(("Playwright Browser Engine", "fallback"), features)
        self.assertIn(("OpenCV Webcam Capture", "blocked"), features)
        self.assertIn(("Tool RAG Embeddings", "fallback"), features)
        self.assertIn(("OS Notification Listener", "unsupported"), features)

    def test_diagnostics_fastapi_router_and_security(self) -> None:
        from backend.api.main import app
        client = TestClient(app)

        # Remote / proxied callers blocked
        self.assertEqual(
            client.get("/api/system/diagnostics", headers={"X-Forwarded-For": "8.8.8.8"}).status_code,
            403,
        )
        self.assertEqual(
            client.delete("/api/system/diagnostics", headers={"Tailscale-User-Login": "x@y"}).status_code,
            403,
        )

        runtime_diagnostics.record_diagnostic(
            "Node.js JS Validator", "fallback", "node missing", fallback="regex", fix_hint="winget install OpenJS.NodeJS.LTS"
        )
        resp = client.get("/api/system/diagnostics?probe=false")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["readiness"], [])
        self.assertEqual(body["summary"]["event_count"], 1)
        self.assertEqual(body["events"][0]["feature"], "Node.js JS Validator")

        cleared = client.delete("/api/system/diagnostics")
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["removed"], 1)

        with patch.object(runtime_diagnostics, "probe_system_readiness", return_value=[
            {"id": "ollama", "feature": "Ollama Local LLM", "status": "ready", "severity": "info", "reason": "ok", "fix_hint": ""}
        ]):
            probed = client.get("/api/system/diagnostics?probe=true")
        self.assertEqual(probed.status_code, 200)
        self.assertEqual(probed.json()["summary"]["ready_count"], 1)


if __name__ == "__main__":
    unittest.main()

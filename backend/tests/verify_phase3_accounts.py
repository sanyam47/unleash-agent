import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.core import account_hub, credential_vault, event_collector, os_notification_listener, runtime_diagnostics


class TestPhase3Accounts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._patches = [
            patch.object(account_hub, "DATA_DIR", tmp),
            patch.object(account_hub, "STATE_FILE", tmp / "connected_accounts.json"),
            patch.object(event_collector, "EVENTS_LOG_FILE", tmp / "triaged_events.json"),
            patch.object(os_notification_listener, "OS_NOTIF_CONFIG_FILE", tmp / "os_notif.json"),
            patch.object(runtime_diagnostics, "DATA_DIR", tmp),
            patch.object(runtime_diagnostics, "DIAGNOSTICS_FILE", tmp / "runtime_diagnostics.json"),
            patch.object(credential_vault, "DATA_DIR", tmp),
            patch.object(credential_vault, "MASTER_KEY_FILE", tmp / ".vault_master.key"),
            patch.object(credential_vault, "VAULT_ENC_FILE", tmp / "vault.enc"),
        ]
        for p in self._patches:
            p.start()
        event_collector._STOP_EVENT.clear()
        os_notification_listener._STOP_EVENT.clear()
        event_collector.set_llm_triage_hook(None)
        account_hub.set_notification_hook(None)

    def tearDown(self) -> None:
        os_notification_listener._STOP_EVENT.set()
        event_collector._STOP_EVENT.set()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_cross_platform_probe(self) -> None:
        mac = os_notification_listener.probe_os_notification_backend("darwin")
        self.assertEqual(mac["platform"], "macos")
        self.assertFalse(mac["supported"])
        self.assertIn("macOS blocks", mac["reason"])

        with patch("backend.core.os_notification_listener.shutil.which", return_value="/usr/bin/dbus-monitor"):
            lin = os_notification_listener.probe_os_notification_backend("linux")
        self.assertTrue(lin["supported"])
        self.assertTrue(lin["available"])

        with patch("backend.core.os_notification_listener.importlib.util.find_spec", return_value=None):
            win = os_notification_listener.probe_os_notification_backend("win32")
        self.assertTrue(win["supported"])
        self.assertFalse(win["available"])
        self.assertIn("winsdk", win["reason"])

    def test_dbus_notify_parser_and_ingestion_with_ignored_apps(self) -> None:
        sample = """method call time=123 sender=:1.42 -> destination=org.freedesktop.Notifications serial=9 interface=org.freedesktop.Notifications; member=Notify
   string "WhatsApp"
   uint32 0
   string "whatsapp-icon"
   string "Family Group"
   string "Dinner at 8pm"
"""
        parsed = os_notification_listener.parse_dbus_notify_block(sample)
        self.assertEqual(parsed, ("WhatsApp", "Family Group", "Dinner at 8pm"))

        alerts = []
        account_hub.set_notification_hook(alerts.append)
        event_collector.set_llm_triage_hook(
            lambda ev, _p: {"priority": "urgent", "summary": f"{ev['sender']}: {ev['snippet']}", "reason": "human"}
        )

        # Ignored app is skipped silently
        self.assertIsNone(
            os_notification_listener.ingest_os_notification(*parsed, ignored_apps=["whatsapp"])
        )
        self.assertEqual(alerts, [])

        # Non-ignored app flows into event_collector -> urgent alert!
        rec = os_notification_listener.ingest_os_notification(*parsed, ignored_apps=[])
        self.assertIsNotNone(rec)
        self.assertEqual(rec["source"], "OS: WhatsApp")
        self.assertEqual(len(alerts), 1)
        self.assertIn("Dinner at 8pm", alerts[0]["summary"])

    def test_open_browser_login_window_guards(self) -> None:
        api_acct = account_hub.upsert_account({
            "label": "REST App",
            "connector_type": "api_token",
            "base_url": "https://api.example.com",
        })
        self.assertEqual(account_hub.open_browser_login_window(api_acct["id"])["status"], "error")

        br_acct = account_hub.upsert_account({
            "label": "Web Portal",
            "connector_type": "browser_session",
            "login_url": "https://example.com/login",
        })
        with patch("importlib.util.find_spec", return_value=None):
            missing = account_hub.open_browser_login_window(br_acct["id"])
        self.assertEqual(missing["status"], "error")
        self.assertIn("Playwright", missing["error"])

    def test_phase3_fastapi_endpoints_and_security(self) -> None:
        from backend.api.main import app
        client = TestClient(app)

        # Proxied callers strictly rejected
        self.assertEqual(
            client.get("/api/accounts/os-notifications", headers={"X-Forwarded-For": "8.8.8.8"}).status_code,
            403,
        )
        status = client.get("/api/accounts/os-notifications")
        self.assertEqual(status.status_code, 200)
        self.assertIn("platform", status.json())

        upd = client.post("/api/accounts/os-notifications", json={"enabled": False, "ignored_apps": ["Spotify"]})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["ignored_apps"], ["spotify"])

        # Non-existent account login returns 400
        self.assertEqual(client.post("/api/accounts/missing/open-login").status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)

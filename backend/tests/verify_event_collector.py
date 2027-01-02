import hashlib
import hmac
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from backend.core import account_hub, credential_vault, event_collector


class _EtagApiServer:
    def __init__(self) -> None:
        self.etag = '"v1"'
        self.payload = {"data": {"alerts": [{"id": "a1", "author": {"login": "alice"}, "title": "PR review requested", "reason": "review_requested"}]}}
        self.seen_inm = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                inm = self.headers.get("If-None-Match")
                parent.seen_inm.append(inm)
                if inm and inm == parent.etag:
                    self.send_response(304)
                    self.send_header("ETag", parent.etag)
                    self.end_headers()
                    return
                body = json.dumps(parent.payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("ETag", parent.etag)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestEventCollector(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._patches = [
            patch.object(account_hub, "STATE_FILE", tmp / "connected_accounts.json"),
            patch.object(event_collector, "EVENTS_LOG_FILE", tmp / "triaged_events.json"),
            patch.object(credential_vault, "DATA_DIR", tmp),
            patch.object(credential_vault, "MASTER_KEY_FILE", tmp / ".vault_master.key"),
            patch.object(credential_vault, "VAULT_ENC_FILE", tmp / "vault.enc"),
        ]
        for p in self._patches:
            p.start()
        self.api = _EtagApiServer()
        event_collector._STOP_EVENT.clear()
        event_collector._WAKE_EVENT.clear()
        event_collector.set_llm_triage_hook(None)
        account_hub.set_notification_hook(None)

    def tearDown(self) -> None:
        event_collector.set_llm_triage_hook(None)
        account_hub.set_notification_hook(None)
        event_collector._STOP_EVENT.set()
        event_collector._WAKE_EVENT.set()
        self.api.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_etag_304_nested_items_path_and_dedupe(self) -> None:
        acct = account_hub.upsert_account({
            "label": "Nested API",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
            "default_poll_path": "/events",
            "secret": "tok-123",
        })
        event_collector.configure_account_triage(acct["id"], {
            "enabled": False,
            "items_path": "data.alerts",
        })
        triage_calls = []
        event_collector.set_llm_triage_hook(lambda ev, _prio: (triage_calls.append(ev), {"priority": "urgent", "summary": ev["title"], "reason": "direct review"})[1])
        alerts = []
        account_hub.set_notification_hook(alerts.append)

        # First poll: 200 -> 1 nested alert triaged + notified
        r1 = event_collector.poll_api_account_once(acct["id"])
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["ingested_count"], 1)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(triage_calls[0]["sender"], "alice")
        self.assertTrue(triage_calls[0]["user_participated"])

        # Second poll: sends If-None-Match -> 304 Not Modified -> 0 AI calls!
        r2 = event_collector.poll_api_account_once(acct["id"])
        self.assertEqual(r2["status"], "not_modified")
        self.assertEqual(r2["http_status"], 304)
        self.assertEqual(len(triage_calls), 1)

        # New ETag containing same event ID -> deduplicated cleanly (0 extra AI calls!)
        self.api.etag = '"v2"'
        r3 = event_collector.poll_api_account_once(acct["id"])
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(r3["ingested_count"], 0)
        self.assertEqual(len(triage_calls), 1)

    def test_signed_webhook_hmac_verification(self) -> None:
        from backend.api.main import app
        client = TestClient(app)

        acct = account_hub.upsert_account({
            "label": "Any Webhook App",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
        })
        raw = json.dumps({"id": "wh-1", "sender": "maintainer", "title": "Assigned to you"}).encode("utf-8")

        # No webhook secret -> 403
        self.assertEqual(client.post(f"/api/accounts/webhook/{acct['id']}", content=raw).status_code, 403)

        # Configure webhook secret
        event_collector.configure_account_triage(acct["id"], {"webhook_secret": "whsec_test_99"})
        event_collector.set_llm_triage_hook(lambda ev, _p: {"priority": "urgent", "summary": ev["title"], "reason": "assigned"})

        # Bad signature -> 401
        bad = client.post(
            f"/api/accounts/webhook/{acct['id']}",
            content=raw,
            headers={"X-Hub-Signature-256": "sha256=deadbeef"},
        )
        self.assertEqual(bad.status_code, 401)

        # Valid HMAC-SHA256 signature -> 200
        sig = "sha256=" + hmac.new(b"whsec_test_99", raw, hashlib.sha256).hexdigest()
        good = client.post(
            f"/api/accounts/webhook/{acct['id']}",
            content=raw,
            headers={"X-Hub-Signature-256": sig},
        )
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.json()["ingested_count"], 1)

        # Events log readable on localhost
        evs = client.get("/api/accounts/events").json()["events"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["triage"]["priority"], "urgent")

    def test_mute_list_bulk_headers_and_fail_open_triage(self) -> None:
        ev = event_collector.normalize_json_event("a1", "Mail", {"sender": "noisy@promo.test", "title": "50% off"})
        self.assertEqual(
            event_collector.triage_event(ev, triage_cfg={"muted_senders": ["noisy@promo.test"]})["priority"],
            "ignore",
        )
        self.assertEqual(
            event_collector.triage_event(ev, triage_cfg={"skip_bulk_headers": True}, is_bulk=True)["priority"],
            "ignore",
        )

        # LLM exception -> fail-open to "quiet" (never dropped!)
        def broken(_ev, _prio):
            raise RuntimeError("model offline")

        event_collector.set_llm_triage_hook(broken)
        res = event_collector.triage_event(ev)
        self.assertEqual(res["priority"], "quiet")

        # Invalid JSON from small local model -> fail-open to "quiet"
        self.assertIsNone(event_collector._parse_triage_json("not json at all"))
        self.assertEqual(
            event_collector._parse_triage_json('{"priority":"urgent","summary":"Reply needed","reason":"human"}')["priority"],
            "urgent",
        )

    def test_zero_threads_when_smart_triage_disabled(self) -> None:
        status = event_collector.sync_collector_threads()
        self.assertEqual(status["api_poll_accounts"], 0)
        self.assertEqual(status["imap_idle_accounts"], 0)

    def test_imap_idle_protocol_push_and_done(self) -> None:
        fake_conn = MagicMock()
        fake_conn._new_tag.return_value = b"A001"
        fake_conn.sock = object()
        fake_conn.readline.side_effect = [b"+ idling\r\n", b"* 1 EXISTS\r\n", b"A001 OK IDLE terminated\r\n"]
        with patch("backend.core.event_collector.select.select", return_value=([fake_conn.sock], [], [])):
            pushed = event_collector.run_imap_idle_once(fake_conn, wait_timeout_sec=5.0)
        self.assertTrue(pushed)
        sent = [c[0][0] for c in fake_conn.send.call_args_list]
        self.assertIn(b"A001 IDLE\r\n", sent)
        self.assertIn(b"DONE\r\n", sent)


if __name__ == "__main__":
    unittest.main(verbosity=2)

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from backend.core import account_hub
from backend.core import credential_vault
from backend.core.agent_tools import dispatch_tool


class _MockApiServer:
    def __init__(self) -> None:
        self.requests = []
        self.notifications = []
        self.last_token = None
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _auth_ok(self) -> bool:
                parent.last_token = self.headers.get("Authorization")
                return parent.last_token == "Bearer super-secret-tok"

            def do_GET(self):
                parent.requests.append(("GET", self.path))
                if not self._auth_ok():
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/user":
                    body = json.dumps({"login": "sanyam-test"}).encode("utf-8")
                elif self.path == "/notifications":
                    body = json.dumps(parent.notifications).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                parent.requests.append(("POST", self.path, json.loads(raw)))
                if not self._auth_ok():
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"ok": True, "id": 42}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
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


class TestAccountHub(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._patches = [
            patch.object(account_hub, "STATE_FILE", tmp_path / "connected_accounts.json"),
            patch.object(credential_vault, "DATA_DIR", tmp_path),
            patch.object(credential_vault, "MASTER_KEY_FILE", tmp_path / ".vault_master.key"),
            patch.object(credential_vault, "VAULT_ENC_FILE", tmp_path / "vault.enc"),
        ]
        for p in self._patches:
            p.start()
        self.api = _MockApiServer()
        account_hub.set_notification_hook(None)

    def tearDown(self) -> None:
        account_hub.set_notification_hook(None)
        account_hub._WATCH_STOP_EVENT.set()
        account_hub._WATCH_WAKE_EVENT.set()
        self.api.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_presets_loaded_without_vendor_hardcoding(self) -> None:
        presets = account_hub.load_presets()
        ids = {p["id"] for p in presets}
        self.assertIn("custom_rest", ids)
        self.assertIn("generic_imap", ids)
        self.assertIn("mcp_server", ids)
        self.assertIn("browser_session", {p["connector_type"] for p in presets})

    def test_api_token_vault_encryption_verify_and_redaction(self) -> None:
        acct = account_hub.upsert_account({
            "label": "My Generic API",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
            "verify_path": "/user",
            "default_poll_path": "/notifications",
            "secret": "super-secret-tok",
        })
        self.assertTrue(acct["secret_configured"])
        self.assertNotIn("super-secret-tok", json.dumps(acct))
        self.assertNotIn("super-secret-tok", json.dumps(account_hub.list_accounts()))

        res = account_hub.test_account_connection(acct["id"])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["identity"], "sanyam-test")

        # Deleting removes vault secret too
        self.assertTrue(account_hub.delete_account(acct["id"]))
        self.assertEqual(account_hub.list_accounts(), [])

    def test_on_demand_one_shot_watcher_and_notification(self) -> None:
        acct = account_hub.upsert_account({
            "label": "Test REST",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
            "default_poll_path": "/notifications",
            "secret": "super-secret-tok",
        })
        events = []
        account_hub.set_notification_hook(events.append)

        w = account_hub.upsert_watcher({
            "account_id": acct["id"],
            "label": "Watch assignment",
            "contains": "#21110",
            "interval_sec": 300,
            "one_shot": True,
            "enabled": True,
        })
        # Check before match
        r1 = account_hub.run_watcher_check(w["id"])
        self.assertFalse(r1["matched"])
        self.assertEqual(events, [])

        # Inject matching event -> fires hook AND auto-pauses one_shot rule
        self.api.notifications.append({"id": "n1", "subject": {"title": "Assigned issue #21110"}})
        r2 = account_hub.run_watcher_check(w["id"])
        self.assertTrue(r2["matched"])
        self.assertEqual(len(events), 1)
        self.assertIn("#21110", events[0]["summary"])
        state = account_hub.list_watchers()
        self.assertEqual(state["active_count"], 0)

    def test_approval_gated_write_actions(self) -> None:
        acct = account_hub.upsert_account({
            "label": "Write API",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
            "secret": "super-secret-tok",
        })
        queued = account_hub.queue_write_action(
            account_id=acct["id"],
            summary="Post comment on issue #21110",
            method="POST",
            path="/repos/test/comments",
            payload={"body": "hello"},
        )
        self.assertEqual(queued["status"], "pending_approval")
        # Nothing sent before explicit approval!
        self.assertEqual([r for r in self.api.requests if r[0] == "POST"], [])

        # Approve -> executes once with payload
        res = account_hub.approve_action(queued["id"])
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["action"]["status"], "executed")
        posts = [r for r in self.api.requests if r[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "/repos/test/comments")
        self.assertEqual(posts[0][2], {"body": "hello"})

        # Reject path never hits server
        q2 = account_hub.queue_write_action(
            account_id=acct["id"],
            summary="Should not send",
            method="POST",
            path="/never",
            payload={"x": 1},
        )
        rej = account_hub.reject_action(q2["id"])
        self.assertEqual(rej["action"]["status"], "rejected")
        self.assertEqual(len([r for r in self.api.requests if r[0] == "POST"]), 1)

    def test_generic_imap_watcher_and_domain_inference(self) -> None:
        acct = account_hub.upsert_account({
            "label": "My Mail",
            "connector_type": "imap_smtp",
            "email_address": "user@outlook.com",
            "secret": "app-pass-xyz",
        })
        self.assertEqual(acct["imap_host"], "outlook.office365.com")
        self.assertNotIn("app-pass-xyz", json.dumps(acct))

        w = account_hub.upsert_watcher({
            "account_id": acct["id"],
            "label": "Watch PyPI",
            "contains": "pypi",
            "sender_filter": "noreply@pypi.org",
            "one_shot": True,
            "enabled": False,
        })
        fake_imap = MagicMock()
        fake_imap.search.return_value = ("OK", [b"101"])
        fake_imap.fetch.return_value = (
            "OK",
            [(b"101 (BODY)", b"From: noreply@pypi.org\r\nSubject: Unrecognized login to your PyPI account\r\n")],
        )
        with patch("backend.core.account_hub.imaplib.IMAP4_SSL", return_value=fake_imap):
            res = account_hub.run_watcher_check(w["id"])
        self.assertTrue(res["matched"])
        self.assertIn("PyPI", res["matches"][0]["summary"])

    def test_mcp_browser_connectors_and_url_guard(self) -> None:
        mcp = account_hub.upsert_account({
            "label": "Local MCP",
            "connector_type": "mcp",
            "command": "npx",
            "args": ["-y", "example-mcp"],
        })
        self.assertEqual(mcp["connector_type"], "mcp")

        br = account_hub.upsert_account({
            "label": "Portal Session",
            "connector_type": "browser_session",
            "login_url": "https://example.com/login",
            "secret": "should-be-ignored",
        })
        self.assertEqual(br["origin"], "https://example.com")
        self.assertFalse(br["secret_configured"])

        for bad_url in ("file:///etc/passwd", "ftp://example.com", "http://169.254.169.254/latest"):
            with self.assertRaises(ValueError):
                account_hub.upsert_account({
                    "label": "Bad",
                    "connector_type": "api_token",
                    "base_url": bad_url,
                })

    def test_fastapi_router_security_and_tool_dispatch(self) -> None:
        from backend.api.main import app
        client = TestClient(app)

        # Proxied callers are strictly rejected
        self.assertEqual(client.get("/api/accounts/", headers={"X-Forwarded-For": "8.8.8.8"}).status_code, 403)
        self.assertEqual(client.get("/api/accounts/", headers={"Tailscale-User-Login": "remote@ts"}).status_code, 403)

        # Localhost works & never exposes raw token
        r_save = client.post("/api/accounts/", json={
            "label": "Router Test",
            "connector_type": "api_token",
            "base_url": self.api.base_url,
            "verify_path": "/user",
            "secret": "super-secret-tok",
        })
        self.assertEqual(r_save.status_code, 200)
        self.assertNotIn("super-secret-tok", r_save.text)
        aid = r_save.json()["account"]["id"]

        # Tool dispatch: list, watch, queue (never executes without approve!)
        t_list = dispatch_tool("list_connected_accounts", {}, {})
        self.assertEqual(len(t_list["accounts"]), 1)
        self.assertNotIn("super-secret-tok", json.dumps(t_list))

        t_q = dispatch_tool("queue_account_action", {
            "account_id": aid,
            "summary": "Draft PR comment",
            "method": "POST",
            "path": "/draft",
            "payload": {"body": "hi"},
        }, {})
        self.assertEqual(t_q["status"], "pending_approval")
        self.assertEqual([r for r in self.api.requests if r[0] == "POST"], [])

        t_w = dispatch_tool("watch_account", {
            "action": "add",
            "account_id": aid,
            "label": "Watch tool",
            "endpoint_or_folder": "/notifications",
            "contains": "assigned",
        }, {})
        self.assertEqual(t_w["status"], "ok")
        self.assertEqual(dispatch_tool("watch_account", {"action": "delete", "watch_id": t_w["watcher"]["id"]}, {})["status"], "ok")

    def test_default_notification_hook_fanout(self) -> None:
        with (
            patch("backend.core.background_jobs._publish_job_event") as mock_sse,
            patch("backend.api.mobile_router.enqueue_mobile_event") as mock_mob,
        ):
            account_hub.emit_default_watcher_notification({
                "rule_id": "watch-1",
                "account_id": "my-api",
                "label": "Issue assignment",
                "summary": "Assigned #21110",
                "auto_stopped": True,
            })
        mock_sse.assert_called_once()
        self.assertEqual(mock_sse.call_args[0][0]["type"], "account_watcher_match")
        mock_mob.assert_called_once()
        self.assertEqual(mock_mob.call_args.kwargs["alert_key"], "watch:watch-1")
        self.assertEqual(mock_mob.call_args.kwargs["body"], "Assigned #21110")


if __name__ == "__main__":
    unittest.main(verbosity=2)

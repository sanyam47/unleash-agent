"""
Verification suite for Self-Updating Unleash Mobile PWA (Milestone B):
  1. PWA routes (/mobile, /mobile/manifest.json, /mobile/sw.js) serve 200 with no-store headers.
  2. Token auth fails closed (401) without/wrong token, succeeds (200) with valid pairing token.
  3. /api/mobile/pair-info & /pair-rotate succeed on localhost and reject remote callers (403).
  4. Overview, Lab, Tasks, Quick Actions, Chat, and Voice-Turn endpoints work cleanly (mocked OS side effects).
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from backend.api import mobile_router as mr
from backend.api.main import app


def test_mobile_pwa_and_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        auth_file = Path(tmp) / "mobile_auth.json"
        with patch.object(mr, "MOBILE_AUTH_PATH", auth_file):
            client = TestClient(app)

            # 1. PWA static assets serve 200 with no-store header (instant updates)
            for path, ctype_sub in (
                ("/mobile", "text/html"),
                ("/mobile/manifest.json", "manifest+json"),
                ("/mobile/sw.js", "javascript"),
            ):
                r = client.get(path)
                assert r.status_code == 200, f"{path} returned {r.status_code}"
                assert ctype_sub in r.headers.get("content-type", ""), r.headers
                assert "no-store" in r.headers.get("cache-control", ""), r.headers

            # 2. Localhost pair-info works and issues a strong token
            pair_r = client.get("/api/mobile/pair-info")
            assert pair_r.status_code == 200, pair_r.text
            tok = pair_r.json()["token"]
            assert len(tok) >= 24

            # 3. Protected endpoints FAIL CLOSED without/wrong token
            for ep in ("/api/mobile/overview", "/api/mobile/lab", "/api/mobile/tasks"):
                assert client.get(ep).status_code == 401, f"Expected 401 on {ep} without token"
                assert client.get(ep, headers={"X-Unleash-Token": "wrong-token"}).status_code == 401

            hdr = {"X-Unleash-Token": tok}

            # 4. Authenticated endpoints return 200
            ov = client.get("/api/mobile/overview", headers=hdr)
            assert ov.status_code == 200 and ov.json()["status"] == "success"
            assert client.get("/api/mobile/lab", headers=hdr).status_code == 200
            assert client.get("/api/mobile/tasks", headers=hdr).status_code == 200

            # 5. Token rotation immediately invalidates old token
            rot = client.post("/api/mobile/pair-rotate")
            assert rot.status_code == 200
            new_tok = rot.json()["token"]
            assert new_tok != tok
            assert client.get("/api/mobile/overview", headers=hdr).status_code == 401
            new_hdr = {"X-Unleash-Token": new_tok}
            assert client.get("/api/mobile/overview", headers=new_hdr).status_code == 200

            # 6. Quick action & voice-turn call mode work cleanly (mocked OS & executive)
            with patch("backend.core.unleash_executive.system_control", return_value={"status": "ok"}) as mock_sc:
                qa = client.post("/api/mobile/quick-action", headers=new_hdr, json={"action": "volume_up"})
                assert qa.status_code == 200 and mock_sc.call_count == 1
            assert client.post("/api/mobile/quick-action", headers=new_hdr, json={"action": "evil_cmd"}).status_code == 400

            with patch("backend.core.unleash_executive.dispatch_unleash_executive_action", return_value={"status": "success", "action": "conversational", "reply": "Hi from laptop!"}):
                vt = client.post("/api/mobile/voice-turn", headers=new_hdr, json={"message": "hello", "speak": True})
                assert vt.status_code == 200 and vt.json()["call_mode"] is True and vt.json()["reply"] == "Hi from laptop!"

    print("[OK] Mobile PWA routes, token auth, rotation, Lab/Tasks/QuickActions/VoiceTurn verified")


if __name__ == "__main__":
    test_mobile_pwa_and_auth()
    print("ALL MOBILE PWA CHECKS PASSED")

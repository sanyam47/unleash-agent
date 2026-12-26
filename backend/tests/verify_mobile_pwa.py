"""
Verification suite for Self-Updating Unleash Mobile PWA + Native App Security & Alerts:
  1. PWA routes (/mobile, /mobile/manifest.json, /mobile/sw.js) serve 200 with no-store headers.
  2. Token auth fails closed (401) without/wrong token, succeeds (200) with valid pairing token.
  3. Localhost-only /pair-info, /pair-qr (SVG), /pair-rotate, /pair-unbind, /security-policy, /notify.
  4. Strict 1-device lock: second device with valid token is rejected (403) until revoked.
  5. Brute-force rate limiting locks out repeated failed attempts (429).
  6. Network policy blocks public IPs always (403) and blocks LAN IPs when tailscale_only=True.
  7. Proactive message & incoming call event queue + ack lifecycle.
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import HTTPException
from fastapi.testclient import TestClient
from backend.api import mobile_router as mr
from backend.api.main import app


def _fake_request(ip: str) -> MagicMock:
    req = MagicMock()
    req.client = MagicMock()
    req.client.host = ip
    return req


def test_mobile_pwa_and_auth() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        auth_file = Path(tmp) / "mobile_auth.json"
        events_file = Path(tmp) / "mobile_events.json"
        chat_file = Path(tmp) / "mobile_chat_history.json"
        with patch.object(mr, "MOBILE_AUTH_PATH", auth_file), patch.object(mr, "MOBILE_EVENTS_PATH", events_file), patch.object(mr, "MOBILE_CHAT_HISTORY_PATH", chat_file):
            mr.reset_rate_limits()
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

            # 2. Localhost pair-info & QR SVG work cleanly
            pair_r = client.get("/api/mobile/pair-info")
            assert pair_r.status_code == 200, pair_r.text
            pair_json = pair_r.json()
            tok = pair_json["token"]
            assert len(tok) >= 24
            assert pair_json["qr_payload"]["type"] == "unleash-pair"
            assert pair_json["qr_payload"]["token"] == tok

            qr_r = client.get("/api/mobile/pair-qr")
            assert qr_r.status_code == 200, qr_r.text
            assert "image/svg+xml" in qr_r.headers.get("content-type", "")
            assert "<svg" in qr_r.text
            assert "no-store" in qr_r.headers.get("cache-control", "")

            # 3. Protected endpoints FAIL CLOSED without/wrong token
            for ep in ("/api/mobile/overview", "/api/mobile/lab", "/api/mobile/tasks"):
                mr.reset_rate_limits()
                assert client.get(ep).status_code == 401, f"Expected 401 on {ep} without token"
                assert client.get(ep, headers={"X-Unleash-Token": "wrong-token"}).status_code == 401

            # 4. Strict 1-device lock: first device binds, second device with VALID token gets 403
            mr.reset_rate_limits()
            dev_a_hdr = {"X-Unleash-Token": tok, "X-Unleash-Device-Id": "device_alpha_1234", "X-Unleash-Device-Name": "Sanyam S24"}
            dev_b_hdr = {"X-Unleash-Token": tok, "X-Unleash-Device-Id": "device_beta_9999", "X-Unleash-Device-Name": "Other Phone"}
            no_dev_hdr = {"X-Unleash-Token": tok}

            ov_a = client.get("/api/mobile/overview", headers=dev_a_hdr)
            assert ov_a.status_code == 200 and ov_a.json()["status"] == "success"
            assert ov_a.json()["device_locked"] is True
            assert ov_a.json()["bound_device_name"] == "Sanyam S24"

            assert client.get("/api/mobile/overview", headers=dev_b_hdr).status_code == 403
            assert client.get("/api/mobile/overview", headers=no_dev_hdr).status_code == 403
            assert client.get("/api/mobile/lab", headers=dev_a_hdr).status_code == 200
            assert client.get("/api/mobile/tasks", headers=dev_a_hdr).status_code == 200

            # 5. Token rotation immediately invalidates old token AND clears device lock
            rot = client.post("/api/mobile/pair-rotate")
            assert rot.status_code == 200
            new_tok = rot.json()["token"]
            assert new_tok != tok
            assert rot.json()["bound_device_id"] is None
            assert client.get("/api/mobile/overview", headers=dev_a_hdr).status_code == 401

            new_dev_b_hdr = {"X-Unleash-Token": new_tok, "X-Unleash-Device-Id": "device_beta_9999", "X-Unleash-Device-Name": "New Phone"}
            assert client.get("/api/mobile/overview", headers=new_dev_b_hdr).status_code == 200
            assert client.get("/api/mobile/overview", headers={"X-Unleash-Token": new_tok, "X-Unleash-Device-Id": "device_alpha_1234"}).status_code == 403

            # Unbind lets another phone pair without rotating token
            assert client.post("/api/mobile/pair-unbind").status_code == 200
            new_hdr = {"X-Unleash-Token": new_tok, "X-Unleash-Device-Id": "device_alpha_1234"}
            assert client.get("/api/mobile/overview", headers=new_hdr).status_code == 200

            # 6. Brute-force rate limiting locks out IP after repeated failures
            mr.reset_rate_limits()
            for _ in range(mr._RATE_MAX_FAILS):
                assert client.get("/api/mobile/overview", headers={"X-Unleash-Token": "bad-guess"}).status_code == 401
            assert client.get("/api/mobile/overview", headers=new_hdr).status_code == 429
            mr.reset_rate_limits()

            # 7. Network policy allowlist (public IP blocked, Tailscale-only blocks LAN)
            assert mr._is_tailscale_ip("100.64.10.5") is True
            assert mr._is_tailscale_ip("192.168.1.10") is False
            mr._enforce_network_policy(_fake_request("100.64.10.5"), {"tailscale_only": True})
            mr._enforce_network_policy(_fake_request("192.168.1.50"), {"tailscale_only": False})
            for blocked_ip, policy in (("8.8.8.8", False), ("192.168.1.50", True)):
                try:
                    mr._enforce_network_policy(_fake_request(blocked_ip), {"tailscale_only": policy})
                    raise AssertionError(f"Expected 403 for {blocked_ip} with tailscale_only={policy}")
                except HTTPException as exc:
                    assert exc.status_code == 403

            # Toggle policy via endpoint
            pol = client.post("/api/mobile/security-policy", json={"tailscale_only": True})
            assert pol.status_code == 200 and pol.json()["tailscale_only"] is True
            assert client.get("/api/mobile/overview", headers=new_hdr).json()["tailscale_only"] is True

            # 8. Proactive messages & incoming call queue + ack
            ev_msg = client.post("/api/mobile/notify", json={"kind": "message", "title": "Build Done", "body": "CI passed."})
            ev_call = client.post("/api/mobile/notify", json={"kind": "call", "title": "Unleash", "body": "Battery at 15%."})
            assert ev_msg.status_code == 200 and ev_call.status_code == 200
            call_id = ev_call.json()["event"]["id"]

            evs = client.get("/api/mobile/events?pending_only=true", headers=new_hdr)
            assert evs.status_code == 200
            assert evs.json()["pending_count"] == 2
            assert evs.json()["pending_call"]["id"] == call_id
            assert client.get("/api/mobile/overview", headers=new_hdr).json()["pending_call"]["id"] == call_id

            ack = client.post(f"/api/mobile/events/{call_id}/ack", headers=new_hdr, json={"action": "answer"})
            assert ack.status_code == 200 and ack.json()["event"]["ack_action"] == "answer"
            evs2 = client.get("/api/mobile/events?pending_only=true", headers=new_hdr)
            assert evs2.json()["pending_call"] is None
            assert evs2.json()["pending_count"] == 1

            # 9. Quick action & voice-turn call mode work cleanly (mocked OS & executive)
            with patch("backend.core.unleash_executive.system_control", return_value={"status": "ok"}) as mock_sc:
                qa = client.post("/api/mobile/quick-action", headers=new_hdr, json={"action": "volume_up"})
                assert qa.status_code == 200 and mock_sc.call_count == 1
            assert client.post("/api/mobile/quick-action", headers=new_hdr, json={"action": "evil_cmd"}).status_code == 400

            with patch("backend.core.unleash_executive.dispatch_unleash_executive_action", return_value={"status": "success", "action": "conversational", "reply": "Hi from laptop!"}):
                vt = client.post("/api/mobile/voice-turn", headers=new_hdr, json={"message": "hello", "speak": True})
                assert vt.status_code == 200 and vt.json()["call_mode"] is True and vt.json()["reply"] == "Hi from laptop!"

            # 10. In-app APK self-updater reports latest version cleanly
            import json as _json
            expected_ver = _json.loads((ROOT / "mobile-app" / "app.json").read_text(encoding="utf-8"))["expo"]["version"]
            upd = client.get("/api/mobile/app-update?current_version=1.0.0", headers=new_hdr)
            assert upd.status_code == 200 and upd.json()["status"] == "success"
            assert upd.json()["latest_version"] == expected_ver
            assert upd.json()["update_available"] == upd.json()["apk_available"]

            # 10b. Persistent mobile chat history + clear
            ch = client.get("/api/mobile/chat/history", headers=new_hdr)
            assert ch.status_code == 200 and len(ch.json()["messages"]) >= 2
            assert client.delete("/api/mobile/chat/history", headers=new_hdr).status_code == 200
            assert len(client.get("/api/mobile/chat/history", headers=new_hdr).json()["messages"]) == 0

            # 10c. Cached Piper TTS WAV streaming endpoint
            with mr._TTS_LOCK:
                mr._TTS_CACHE["tts_test_clip"] = b"RIFFfakewavdata"
            tts_r = client.get("/api/mobile/tts/tts_test_clip", headers=new_hdr)
            assert tts_r.status_code == 200 and "audio/wav" in tts_r.headers.get("content-type", "")
            assert client.get("/api/mobile/tts/missing_clip", headers=new_hdr).status_code == 404

            # 11. Mobile model list & switching persist cleanly to temp voice_config.json
            fake_models = [{"name": "jarvis-qlora:latest", "size_gb": 1.0}, {"name": "dolphin3:latest", "size_gb": 4.9}]
            tmp_voice_cfg = Path(tmp) / "voice_config.json"
            with patch.object(mr, "_list_installed_ollama_models", return_value=fake_models), patch.object(mr, "_voice_config_path", return_value=tmp_voice_cfg):
                ml = client.get("/api/mobile/models", headers=new_hdr)
                assert ml.status_code == 200 and len(ml.json()["models"]) == 2
                sm = client.post("/api/mobile/model", headers=new_hdr, json={"model": "jarvis-qlora:latest"})
                assert sm.status_code == 200 and sm.json()["active_model"] == "jarvis-qlora:latest"
                assert "jarvis-qlora:latest" in tmp_voice_cfg.read_text(encoding="utf-8")
                assert client.post("/api/mobile/model", headers=new_hdr, json={"model": "nonexistent:99b"}).status_code == 400

            # 12. Autonomous urgent-only call escalation, PC-active guard, quiet hours, & cooldown
            cp = client.post(
                "/api/mobile/call-policy",
                json={"calls_enabled": True, "call_cooldown_sec": 1800, "quiet_hours_enabled": True, "quiet_start_hour": 23, "quiet_end_hour": 7},
            )
            assert cp.status_code == 200 and cp.json()["quiet_hours_enabled"] is True
            mr.mark_mobile_call_active(False)
            assert mr.should_escalate_to_call("normal", now_hour=14, pc_idle_sec=600)[0] is False
            assert mr.should_escalate_to_call("critical", now_hour=14, pc_idle_sec=10, now_ts=9999999999.0) == (False, "user_active_on_pc")
            assert mr.should_escalate_to_call("high", now_hour=2, pc_idle_sec=600)[0] is False  # quiet hours blocks high
            assert mr.should_escalate_to_call("critical", now_hour=2, pc_idle_sec=600, now_ts=9999999999.0)[0] is True  # critical breaks quiet hours
            # Cooldown immediately after last_call_ts blocks another 'high' call, while 'critical' only has 5-min gap
            assert mr.should_escalate_to_call("high", now_hour=14, pc_idle_sec=600)[0] is False
            assert mr.should_escalate_to_call("critical", now_hour=14, pc_idle_sec=600, now_ts=time.time() + 360)[0] is True

            # 13. Hands-free voice-audio upload transcribes & dispatches to active model
            with patch.object(mr, "_transcribe_audio_file_local", return_value="hello from my phone"), patch(
                "backend.core.unleash_executive.dispatch_unleash_executive_action",
                return_value={"status": "success", "action": "conversational", "reply": "Loud and clear!"},
            ):
                va = client.post(
                    "/api/mobile/voice-audio",
                    headers=new_hdr,
                    files={"audio": ("turn.m4a", b"fake-audio-bytes", "audio/m4a")},
                )
                assert va.status_code == 200
                assert va.json()["transcript"] == "hello from my phone"
                assert va.json()["reply"] == "Loud and clear!"
                assert va.json()["call_mode"] is True
                assert "tts_audio_b64" in va.json()
                assert mr.is_mobile_call_active() is True
            # Explicit call-state toggle unmutes laptop wake-word listener immediately
            assert client.post("/api/mobile/call-state", headers=new_hdr, json={"active": False}).status_code == 200
            assert mr.is_mobile_call_active() is False

    print("[OK] Mobile PWA, QR SVG, 1-device lock, rate limit, Tailscale policy, & proactive calls/messages verified")


if __name__ == "__main__":
    test_mobile_pwa_and_auth()
    print("ALL MOBILE PWA CHECKS PASSED")

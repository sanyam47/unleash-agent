# Unleash Runbook & S24 Soak Test Checklist

Quick troubleshooting guide for common real-world issues.

## S24 Real-Device Soak Test Checklist (`v2.6.0`)
- [ ] **First install after switching to real keystore:** Uninstall the old debug-signed APK once, then install `Unleash.apk v2.6.0` (all future updates upgrade in place forever).
- [ ] **Battery exemption:** Accept the **"Keep Calls Alive in Background"** prompt (or manually set **App Info → Battery → Unrestricted** on Samsung OneUI).
- [ ] **Killed-app FCM ring:** Open the app once (registers FCM token), swipe it away, lock phone, click **Ring Phone** on laptop → phone wakes and shows Answer/Decline CallStyle notification.
- [ ] **Network handoff:** Start a call on Wi-Fi, turn Wi-Fi off onto 5G → verify WebSocket reconnects or falls back cleanly to HTTP streaming.
- [ ] **Barge-in & echo:** Test interrupting mid-sentence on earbuds **and** on speakerphone → confirm Unleash stops speaking promptly without interrupting itself.
- [ ] **Check real timings:** On laptop, inspect `GET http://127.0.0.1:8001/api/mobile/metrics` for real `stt_ms`, `llm_ms`, `tts_ms`, `ttfa_ms`, and `total_ms` averages.

---

## Troubleshooting

### Phone says "Could not reach your laptop"
1. Verify Tailscale is running and signed in on **both** laptop and phone.
2. Verify `tailscale serve status` shows your tailnet HTTPS endpoint forwarding to `http://127.0.0.1:8001`.
3. Verify Unleash backend is running (launch via the **Unleash Agent** Desktop shortcut so desktop screen capture works in your active Windows session).
4. Re-check QR pairing if you rotated tokens (`POST /api/mobile/pair-rotate`).

### Killed-app "Ring Phone" does not wake the phone
1. Confirm `backend/data/firebase_service_account.json` exists and `GET /api/mobile/status` shows `"fcm_configured": true` and `"fcm_push_registered": true`.
2. Open the app once after installing so it registers its FCM token.
3. On Samsung OneUI, verify **Battery → Unrestricted** and **Notifications → Allowed** for Unleash.

### Call replies feel slow
1. Check `GET http://127.0.0.1:8001/api/mobile/metrics` to see which stage is slow:
   - High `stt_ms` → confirm Whisper is on CUDA GPU, not CPU.
   - High `llm_ms` → run `ollama ps`; models larger than your GPU VRAM spill onto CPU RAM (Unleash never overrides your selected model — pick a smaller model in-app if you want faster turns).
   - High `tts_ms` → confirm `unleash-medium.onnx` exists under `backend/data/voices/`.

### Security audit & crash reports (localhost-only)
- **Audit log & Android crashes:** `GET http://127.0.0.1:8001/api/mobile/audit-log`
- **Local files:** `backend/data/call_metrics.jsonl`, `backend/data/security_audit.jsonl`, `backend/data/mobile_crash_reports.jsonl` (all strictly `.gitignore`d, zero third-party telemetry).

### Keystore backup reminder
Back up `mobile-app/android/app/unleash-release.keystore` and `mobile-app/android/keystore.properties` somewhere private outside this repo. Both are strictly `.gitignore`d and required to ship seamless in-place updates for future APK builds.

# Changelog

All notable changes to Unleash Mobile & Agent Backend.

## v2.6.0 — 2026-12-26 (Production Readiness)
- **Release Signing & Versioning:** Added optional `keystore.properties` release signing in Gradle + automatic `versionCode`/`versionName` computation from `app.json` (`2.6.0` → `20600`).
- **Expo Config Plugin:** Added `mobile-app/plugins/withUnleashNative.js` backed by `mobile-app/native-android/` so `npx expo prebuild` reproducibly restores all custom Kotlin services, manifest entries, and conditional Firebase config.
- **Local-First Telemetry & Crash Logging:** Added rotating `call_metrics.jsonl` (`GET /api/mobile/metrics`), `security_audit.jsonl` (`GET /api/mobile/audit-log`), and Android uncaught crash uploader (`POST /api/mobile/crash-report`) — zero third-party cloud.
- **Security Hardening:** Switched native Android WebSocket (`/ws/call`) and TTS downloads (`/tts/{clip_id}`) to header-only auth (`X-Unleash-Token`), keeping pairing tokens out of URLs and proxy logs.
- **Battery Resilience:** Added 1-tap Android battery optimization exemption check/prompt (`REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`) for Samsung OneUI background call stability.
- **Living Docs:** Added `docs/ENGINEERING_LOG.md`, `docs/RUNBOOK.md`, `docs/adr/001-native-windows-and-dynamic-harness.md`, and `CHANGELOG.md`.

## v2.5.0 — 2026-12-26 (Full-Duplex WebSocket + AEC Barge-In)
- Added `WS /api/mobile/ws/call` raw 16 kHz mono PCM16 streaming directly into RAM → `faster-whisper` (zero temp disk file, zero `.m4a` decode).
- Added OkHttp3 WebSocket call loop with hardware `AcousticEchoCanceler`, `NoiseSuppressor`, 300ms pre-roll buffer, and speakerphone-safe barge-in (`200ms` confirm window).
- Automatic fallback to HTTP NDJSON `/api/mobile/voice-audio-stream`; removed `playerThread?.join` Kotlin warning (0 warnings).
- Backed up pure-code Kotlin sources to `mobile-app/native-android/`.

## v2.4.0 — 2026-12-26 (Dynamic Streaming TTS & Adaptive VAD)
- Added `_IncrementalReplyStreamer` + `POST /api/mobile/voice-audio-stream` (NDJSON) so sentence 1 plays in RAM while Ollama generates sentence 2 (100% user-controlled model selection, `keep_alive: "30m"`).
- Pre-warmed Piper ONNX on FastAPI startup + in-memory WAV synthesis (`67–123ms` warm, moving `5.9s` cold load off turn 1).
- Optimized Whisper STT (`beam_size=1`, `best_of=1`, `vad_filter=False`).
- Fixed `_reply_claims_unexecuted_action` false positive on conversational readiness phrases (`min_score=0.66, min_margin=0.08`).
- Added adaptive noise-floor VAD and parallel WAV playback queue on Android.

## v2.3.0 — 2026-12-25 (Optional FCM Killed-App Push)
- Added `UnleashMessagingService.kt`, conditional Google Services Gradle plugin, and backend FCM HTTP v1 sender using `google.auth` for killed-app `CallStyle` wake-up ringing.

## v2.2.0 — 2026-12-25 (Native Background Call Loop & Smart Live Screen View)
- Moved the full call loop (mic, VAD, network, Piper playback, speaker/earpiece routing) into native Kotlin `UnleashCallService.kt`.
- Added inline base64 Piper TTS + Smart `Live` Screen View (`skip_unchanged=true` / `204 No Content`).

## v2.0.1 — 2026-12-25 (Android 14 Foreground Service Fix)
- Verified runtime `RECORD_AUDIO` permission before `startForeground(..., MICROPHONE)` + wrapped startup safely.

## v2.0.0 — 2026-12-25 (Tailscale HTTPS, 4-Layer Security & Fast OS Layer)
- Tailscale Serve private HTTPS, 1-device hardware lock, 5-strike rate limiter, QR pairing, in-app APK updater, CoreAudio `pycaw` volume, CDP pilot, UIA hot cache, Win32 C++ helper, and shared-memory screen capture.

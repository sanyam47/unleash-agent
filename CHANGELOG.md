# Changelog

All notable changes to Unleash Mobile & Agent Backend.

## v3.1.0 — 2026-12-26 (Laptop Voice Sync + Custom Phone `.onnx` Voice Upload)
- **Follow laptop voice by default:** `_synthesize_tts_clip_and_b64` now reads `voice_config.json` (Edge-TTS or local Piper `.onnx`) with automatic offline Piper fallback if internet is unavailable.
- **Custom voice upload from phone:** Added `GET /api/mobile/voices`, `POST /api/mobile/voices/upload`, `POST /api/mobile/voices/select`, and `DELETE /api/mobile/voices/{voice_id}` — upload a Piper `.onnx` + `.onnx.json` pair straight from Android (`UnleashCallModule.pickDocumentFile` / `uploadVoicePair`, zero new npm deps, streaming OkHttp3 multipart upload), name it, save it to `backend/data/voices/`, and toggle anytime between **Laptop Voice** and **Custom Voice**.
- **3-tier dynamic tool harness (`adaptive_tier.py` + `unleash_executive.py`):** Tiered validation self-retries (`compact=0`, `balanced=1`, `frontier=2`), tightened `hardware_telemetry` / `desktop_perception` / `os_loop` schema (`first_step`), and LLM-narrated honest `os_loop` outcomes (zero fake `"Goal completed."`).

## v3.0.3 — 2026-12-26 (Auto-Rotate Support & Zero-Flicker Live Cam)
- Unlocked Android orientation (`orientation: "default"` in `app.json`, `android:screenOrientation="unspecified"` in `AndroidManifest.xml`, and `supportedOrientations` on expanded modal) so fullscreen **Laptop Screen** and **Laptop Camera** rotate smoothly with your phone's Auto-Rotate setting.
- Added `fadeDuration={0}` to all Screen and Camera `<Image>` previews to eliminate the distracting `300 ms` Android fade/flash between Live Cam frames.

## v3.0.2 — 2026-12-26 (Fast Webcam Open, Smooth Live Cam & Expandable Views)
- Switched Windows webcam capture order to **`CAP_DSHOW` first** (with `CAP_MSMF` fallback) for faster **Snap** and **Live Cam** startup.
- Upgraded **Live Cam** from fixed `800 ms` polling (~1.25 fps) to a non-overlapping loop targeting **~8–10 fps** without piling up requests on slow Tailscale relays.
- Made both **Laptop Screen** and **Laptop Camera** previews **tap-to-expand fullscreen** with live frame updates.

## v3.0.1 — 2026-12-26 (Laptop Mic Speaker / Earpiece Toggle)
- Added a live **Speaker / Earpiece** toggle next to **Listen Mic** inside the **Remote Camera & Mic** card (`App.tsx`, `nativeCall.ts`, `UnleashCallModule.kt`).
- Switched laptop-mic `AudioTrack` to `USAGE_VOICE_COMMUNICATION` so loudspeaker ↔ earpiece switches reliably on Android 12+/S24, and resets `AudioManager.mode` back to `MODE_NORMAL` on stop when no call is active.

## v3.0.0 — 2026-12-26 (Remote Laptop Webcam & Live Mic Listen)
- **Remote Laptop Webcam:** Added on-demand `GET /api/mobile/webcam` (JPEG snapshot / ~1.25 fps **Live Cam**) and `POST /api/mobile/webcam/stop` with automatic 10s idle release so the webcam LED goes dark right away.
- **Live Laptop Mic Listen:** Added `WS /api/mobile/ws/laptop-mic` (`pyaudio` input) + native Kotlin `AudioTrack` (`startListenLaptopMic` / `stopListenLaptopMic`) — header-only auth, releases mic immediately on stop/disconnect.

## v2.9.0 — 2026-12-26 (Real-Time Live Intercom)
- Added **`WS /api/mobile/ws/intercom`** + native Kotlin `UnleashCallModule.startLiveIntercom` / `stopLiveIntercom`: streams your **exact real voice** (`16 kHz` mono PCM16 over WebSocket, ~100ms chunks, `NoiseSuppressor`, header-only auth) directly out of your laptop speakers via `pyaudio` — zero Whisper, zero Piper delay.

## v2.8.3 — 2026-12-26 (Native Kotlin Intercom Mic Fix)
- Moved **Intercom Mic** recording and multipart upload to native Kotlin (`UnleashCallModule.startIntercomRecord` / `stopAndSendIntercom`, header-only auth), eliminating the `expo-av` conflict where voice clips never reached the laptop.

## v2.8.2 — 2026-12-26 (Clean 2-Tab UI, `awaitReply` Guard & Per-Key Cooldown)
- **Clean 2-tab mobile layout:** Removed the bottom **Lab** tab (kept Sim Lab intact in ready state on laptop) → crisp **`Chat` · `Laptop`** navigation; moved **Unpair** into **`Laptop`** with confirmation; removed duplicate model pill on Call screen.
- **Fixed `14b` call turn canceling on room noise:** Added `awaitReply.get()` to `inEchoGuard` in `UnleashCallService.kt` so slow models finish replying instead of getting canceled by quiet background noise.
- **Per-warning call cooldown & in-call guard:** Different warnings now call immediately (`last_call_ts_by_key`), and Unleash never rings your phone while you're already live on a call (`already_in_call`).
- **Fixed empty-state mirrored text (`v2.8.1`)** and surfaced exact Intercom errors in toast notifications.

## v2.8.0 — 2026-12-26 (Live Desktop Perception, Intercom, Timestamps & Header Fix)
- **Fixed `desktop_perception` harness bug:** Now passes real `GetLastInputInfo` idle seconds + active window + running stack straight to your selected LLM to answer questions like *"Is someone using my laptop?"* (zero hardcoded template).
- **Laptop Speaker (Intercom):** Added `POST /api/mobile/intercom` & `/intercom-audio` + card in `Laptop` tab — speak or type on your phone and play it straight out of your laptop speakers via in-RAM Piper.
- **Chat UX:** Added timestamps + long-press Copy (`UnleashCallModule.copyToClipboard`) on Chat & Call Transcript bubbles, floating **`↓ Latest`** pill when scrolled up, in-app **mini live-call bar** when browsing other tabs, and fixed header clipping for long model names.

## v2.7.0 — 2026-12-26 (WhatsApp-Style Call Header, Inverted Chat & Call Logs)
- **Chat-only Call button:** Moved **Call** into the top header of the **Chat** tab only (clean 3-tab bottom bar: `Chat` · `Lab` · `Laptop`) with a **`← Chat`** button inside the call screen.
- **Instant bottom-anchored Chat:** Switched Chat `FlatList` to `inverted` (WhatsApp/Instagram pattern) so the app opens straight on the newest message with zero scroll flash.
- **Call Logs in Laptop/Settings:** Added grouped call session recording (`backend/data/mobile_call_logs.json`), `GET/DELETE /api/mobile/call-logs`, transcript viewer modal, and single/bulk delete.
- **Dynamic `close_app` tool fix:** Added missing `"close_app"` to `_EXECUTIVE_RESPONSE_JSON_SCHEMA` enum and `_CACHEABLE_FAST_ACTIONS`.

## v2.6.2 — 2026-12-26 (Stable Hardware Device Lock & S0 Sleep Fix)
- **Stable `ANDROID_ID` device lock:** Uses `Settings.Secure.ANDROID_ID` (unique per phone + signing key) instead of a random `SecureStore` string, so reinstalling or clearing app data no longer locks out the same phone (while still blocking every other phone).
- **Clearer device-lock message:** Points users directly to laptop Settings → **Revoke & Rotate** if they switch phones.
- **Modern Standby (S0) sleep fix:** `sleep_workstation` dynamically inspects `powercfg /a`; on S0-only laptops without S3 firmware support, locks and turns off the display cleanly instead of triggering `SetSuspendState` black-screen hangs.

## v2.6.1 — 2026-12-26 (S24 Real-Device Voice Cutoff & Focus Fix)
- Fixed **"no voice, only text"** race where stale `interruptRequested = true` silently skipped WAV playback on subsequent turns (now cleared on `transcript`/`end_turn`/barge-in and gated strictly by `turn_id`).
- Fixed **speakerphone self-interruption**: switched TTS playback to `USAGE_VOICE_COMMUNICATION` so Android's hardware `AcousticEchoCanceler` cancels Unleash's own output, and raised speakerphone barge-in threshold (`3.0x / 400ms`, earbuds `2.0x / 300ms`).
- Added `AudioFocusRequest` (`AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`) so opening other apps doesn't silence Unleash.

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

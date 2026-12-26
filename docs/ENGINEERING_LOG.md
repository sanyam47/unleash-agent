# Unleash Engineering Log (Postmortems & Decisions)

A living record of real flaws we hit while building Unleash, why they happened, and how we fixed them. Update this file whenever we fix a non-obvious bug or make a notable architectural tradeoff.

## Entry Template
```markdown
### YYYY-MM-DD — Short Title (`version / commit`)
- **Symptom:** What broke or felt slow.
- **Root Cause:** Why it actually happened.
- **Fix & Result:** Exact change + measured outcome.
- **Prevention:** Test, CI gate, or design guard added.
```

---

### 2026-12-26 — Header-Only Auth, Keystore Signing, Local Metrics & Config Plugin (`v2.6.0`)
- **Symptom:** Release APK still used `debug.keystore` with hardcoded `versionCode = 1`; custom Kotlin files lived only in gitignored `android/`; call timing logs disappeared when the terminal closed; pairing tokens were passed in URL query strings on `/tts/{clip_id}` and `/ws/call`.
- **Root Cause:** Fast iteration prioritized getting end-to-end calling and FCM working before production packaging and observability.
- **Fix & Result:** Added conditional `keystore.properties` release signing + auto-computed `versionCode`/`versionName` from `app.json`; created `mobile-app/plugins/withUnleashNative.js` backed by `mobile-app/native-android/`; added rotating local `call_metrics.jsonl`, `security_audit.jsonl`, and `mobile_crash_reports.jsonl` (zero third-party cloud); switched native Android WebSocket + TTS downloads to `X-Unleash-Token` headers only; added 1-tap Android battery optimization exemption prompt.
- **Prevention:** `npx expo prebuild` now reproducibly restores all native code; CI gate covers mobile endpoints and AST security scanning.

### 2026-12-26 — Full-Duplex Raw-PCM WebSocket + Hardware AEC Barge-In (`v2.5.0`)
- **Symptom:** Even with NDJSON sentence streaming, `.m4a` recording/encoding/decoding + end-of-turn HTTP upload added overhead, and users could not interrupt Unleash mid-sentence by speaking.
- **Root Cause:** Half-duplex HTTP turn uploads serialize record → encode → upload → decode → STT.
- **Fix & Result:** Added `WS /api/mobile/ws/call` accepting 16 kHz mono int16 PCM straight into RAM → `faster-whisper` (zero temp disk file, zero ffmpeg decode), plus Android `AudioRecord` (`VOICE_COMMUNICATION`) with hardware `AcousticEchoCanceler` + `NoiseSuppressor`, 300ms pre-roll ring buffer, and speakerphone-safe barge-in (`max(speechThreshold * 1.9, 2200)` sustained 200ms). Keeps automatic fallback to `/api/mobile/voice-audio-stream`. Fixed Kotlin `playerThread?.join` compiler warning (0 warnings).
- **Prevention:** WebSocket auth smoke test verifies bad token rejection (`4401`) and `transcript → chunk → done` streaming flow; full 13-suite CI gate passed (`69.81s`).

### 2026-12-26 — Streaming Sentence-Level TTS + Verify-Gate False Positive (`v2.4.0`)
- **Symptom:** Voice replies waited for 100% of the LLM JSON object + 100% of Piper synthesis before sending byte 1. Additionally, innocent replies like `"Ready when you are."` were silently flagged by `_reply_claims_unexecuted_action`, causing wasted retries.
- **Root Cause:** Executive router called Ollama with `stream: False`; semantic fake-action prototype threshold (`min_score=0.58, min_margin=0.05`) overlapped with conversational readiness phrases.
- **Fix & Result:** Added `_IncrementalReplyStreamer` (emits complete `"reply"` sentences live only when `action == "conversational"` and unexecuted-action check passes) + `POST /api/mobile/voice-audio-stream` (NDJSON) + parallel Android playback queue + adaptive noise-floor VAD. Tightened `_reply_claims_unexecuted_action` to `min_score=0.66, min_margin=0.08` with conversational contrast prototypes. Kept model selection 100% user-controlled (`keep_alive: "30m"`).
- **Prevention:** Edge-case test checks early multi-sentence flush, unicode/escapes, tool call zero-leak, short tail flush, and fake-action blocking.

### 2026-12-25 — Piper `5.9s` Cold Load + Whisper Redundant VAD (`v2.4.0`)
- **Symptom:** First call turn paid ~5.9s in Piper TTS; Whisper STT took 1.3–4.1s.
- **Root Cause:** Piper ONNX model loaded lazily on the first request and wrote temp `.wav` files to disk; Whisper ran `beam_size=2` and a second Silero `vad_filter=True` pass on already-VAD-trimmed clips.
- **Fix & Result:** Added `prewarm_piper_voice()` on background FastAPI startup + `synthesize_piper_wav_bytes()` in RAM (`67–123ms` warm, zero disk I/O). Switched Whisper to `beam_size=1`, `best_of=1`, `vad_filter=False`.

### 2026-12-25 — Killed-App Push Wake-Up via Optional FCM HTTP v1 (`v2.3.0`)
- **Symptom:** Background polling stopped when Android killed the swiped-away app.
- **Root Cause:** Android restricts background HTTP polling from killed processes; waking a killed app requires high-priority push delivery.
- **Fix & Result:** Added `UnleashMessagingService.kt` + conditional Gradle Google Services plugin + backend FCM HTTP v1 sender using `google.auth` (zero new Python deps). High-priority data messages wake `UnleashCallService` with a real `CallStyle` notification. Kept strictly optional so GitHub clones build without Firebase.

### 2026-12-25 — Background Calls Stopped Listening When App Minimized (`v2.2.0`)
- **Symptom:** Ongoing call notification stayed visible when swiped away, but the call stopped listening/speaking.
- **Root Cause:** The call loop lived in JS/React Native, which Android suspends when backgrounded.
- **Fix & Result:** Moved the full call loop (mic, VAD, network, inline Piper WAV playback, speakerphone/earpiece audio routing) into native Kotlin `UnleashCallService.kt`.

### 2026-12-25 — Android 14+ Foreground Service Crash (`v2.0.1`)
- **Symptom:** Tapping Call on Android 14+ crashed immediately.
- **Root Cause:** Calling `startForeground(..., MICROPHONE)` without runtime `RECORD_AUDIO` permission throws `SecurityException` / `MissingForegroundServiceTypeException`.
- **Fix & Result:** Check `RECORD_AUDIO` permission before `startForeground(..., MICROPHONE)`, request mic permission in JS first, and wrap service startup in `try/catch (Throwable)`.

### 2026-12-25 — Release APK Blocked Plain HTTP over Tailscale (`v2.0.0`)
- **Symptom:** Release APK showed "Could not reach your laptop" despite Tailscale being connected.
- **Root Cause:** Android release builds block cleartext `http://` by default.
- **Fix & Result:** Enabled `tailscale serve --bg 8001` for private Let's Encrypt HTTPS (`https://<node>.ts.net`) and blocked proxied headers (`X-Forwarded-For`, `Tailscale-User-Login`) on localhost-only endpoints.

### 2026-12-25 — Background Volume Buttons Ignored & Test Alert Leak
- **Symptom:** Laptop volume actions did nothing in background sessions; `"Race Guard Test"` leaked to the paired phone.
- **Root Cause:** `keybd_event` requires an interactive foreground window; cognitive loop test emitted directly to `mobile_events.json`.
- **Fix & Result:** Replaced `keybd_event` with CoreAudio (`pycaw`) `IAudioEndpointVolume`; gated `enqueue_mobile_event` behind `if emit_hud_alert:` and cleared `mobile_events.json`.

### 2026-12-25 — Parallel Gradle + CI Gate RAM Thrash
- **Symptom:** Running `run_ci_gate.py` concurrently with Gradle `assembleRelease` pushed build time to ~13 minutes.
- **Root Cause:** Heavy JVM memory + PyTorch/Whisper test subprocesses contended for RAM/CPU on a laptop.
- **Fix & Result:** Run Gradle and `run_ci_gate.py` sequentially; Gradle dropped from `12m 39s` to `2m 36s`.

# ADR-001: Native Windows Execution, Private Tailscale HTTPS, and Dynamic Harness

- **Status:** Accepted
- **Date:** 2026-12-26

## Context
Unleash is a local-first desktop + mobile AI agent running on a single developer laptop (consumer 6 GB GPU, Windows) paired with an Android phone over college/home networks. We needed to decide:
1. Whether to run desktop control inside a Linux VM sandbox or natively on Windows.
2. How to connect the Android phone securely from anywhere without opening router ports.
3. Whether to force a single "fast" LLM for voice calls or let the user choose any installed model.

## Decision
1. **Stay native on Windows** using a fast OS layer: direct Chromium CDP (`cursor_moved: False`), self-healing UIA Hot Cache, Win32 C++ helper, persistent COM STA worker, and zero-disk shared-memory screen capture.
2. **Use Tailscale Serve HTTPS** (`https://<node>.ts.net` → `127.0.0.1:8001`) combined with 4-layer auth (network allowlist, rate limit, constant-time token check, strict 1-device lock) and header-only native auth. Optional self-hosted FCM handles killed-app wake-up pushes.
3. **Never override the user's selected model.** Instead, make the harness dynamically adapt: `adaptive_tier` context scaling, `keep_alive: "30m"`, streaming sentence-level TTS (`_IncrementalReplyStreamer`), zero-disk raw-PCM WebSocket STT (`WS /api/mobile/ws/call`), and Tier-0 instant fast paths (clock/date/sleep/live project).

## Alternatives Rejected
- **Ubuntu VM desktop (e.g., NOCA-style):** Eats 3–6 GB RAM on a laptop and disconnects the agent from native Windows apps (Spotify, Office, VS Code, Brave).
- **Public port forwarding / ngrok:** Exposes the workstation API to the public internet or third-party relay inspection.
- **Hardcoded fast voice model:** Violates user control and surprises users who explicitly picked a specific model in the app.

## Tradeoffs
- Each self-hoster sets up Tailscale (and optionally their own free Firebase project) unless a centralized Play Store relay is introduced later.
- Raw PCM over TCP WebSocket uses ~4× more bandwidth than Opus/WebRTC, mitigated by automatic fallback to HTTP NDJSON streaming when WebSocket is unavailable.

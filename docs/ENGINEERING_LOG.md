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

### 2027-01-02 — `open camera` Hijacked into `inspect_webcam` / `gesture_off`
- **Symptom:** Saying `"open camera"` snapped a silent webcam frame and answered `"person not showing anything in front of camera"`, while `"open camera app"` / `"launch camera"` matched `gesture_off` (`0.618` / `0.610`).
- **Root Cause:** In `backend/core/fast_path_router.py`, `_FAST_OS_INTENT_PROTOS["inspect_webcam"]` scored `0.7656` for `"open camera"` (sharing the word `"camera"`), so `is_launch_req` (`sem[0] == "launch_app"`) evaluated `False` and never reached dynamic app discovery — even though `find_best_app_match("camera")` already resolved `Microsoft.WindowsCamera_8wekyb3d8bbwe!App`.
- **Fix:** Check dynamic app discovery FIRST for short single-step `open/launch/start <app>` commands (stripping optional trailing `app`/`application`/`program`, skipping chained `and/then/with/...` prompts), require gesture terminology before dispatching `gesture_off`, and require `confidence >= 0.68` plus non-launch phrasing before dispatching `inspect_webcam`.
- **Verification:** Mocked-launch regression suite + real embedding verification confirming `"open camera"`, `"open camera app"`, and `"launch camera"` resolve to `launch_app` (`Camera`) while `"look through my camera what am i holding"` stays `inspect_webcam` and `"turn off hand gesture mode"` stays `gesture_off`.

### 2027-01-02 — UI Declutter, Tabbed Settings, Light Mode Parity & `/background-jobs/stream` 404 Fix
- **Issues Found (full 12-screen live audit):**
  - Duplicate triggers in Agent Studio chat header (`#computeTierBadgePill` duplicated Settings + `#settingsComputeTierBadge`; `#btnHeaderGyroSphere` duplicated `Voice → Gyro Sphere`; top-right `Export` duplicated Settings `Export Current (.md)`).
  - Settings modal was a `3,151px` vertical scroll wall with an invisible empty `Refresh` button in Autonomous Background Tasks.
  - Default theme auto-selected `light` when OS preferred light, exposing broken half-dark/half-white surfaces & unreadable `Controls` popover.
  - Composer `Controls` overlapped `8.0B / 14.8B • Q4_K_M` specs; `Traces & PTY` filters wrapped vertically; `Voice` popover wrapped `Gyro Sphere` onto 2 centered lines; `formatMarkdown()` left `###` / `---` raw.
  - Permanent `404` on `/api/daemon/background-jobs/stream` because `/background-jobs/{job_id}` shadowed it in `daemon_router.py`.
  - `Escape` did not close `#labDrawerOverlay` or `#composerMorePopover`.
  - Windows `OS Notification Listener` toggle stayed clickable/checked when `winsdk` was missing (`available=false`).
- **Fixes Applied:**
  - `backend/api/daemon_router.py`: moved `/background-jobs/stream` above `/background-jobs/{job_id}`.
  - `frontend/index.html` & `frontend/calm_theme.css`: removed duplicate chat-header controls (leaving clean `Voice ▾` + `Lab`), defaulted first visit to `dark`, turned Settings into 4 tabbed panes (`General & Model` · `Accounts & Health` · `Memory & Graph` · `Runtime & Mobile`, shrinking Accounts to `325px` and Memory to `537px`), fixed `Traces & PTY` single-row filters, fixed composer spacing, fixed empty `Refresh` label, polished `Voice` popover alignment, neutralized `Triage` uppercase, and added cohesive Light Mode parity rules.
  - `frontend/script_v2.js`: added placeholder-safe markdown headings & `<hr>` rendering, `Escape` support for Lab & Controls popover, `switchSettingsTab()`, and centralized `refreshConnectedAccountsUI()` / `loadMobileRemoteSettingsUI()` in `openChatSettingsModal()`.
  - `frontend/js/accounts_panel.js`: disabled `osToggle` cleanly whenever `!supported || !available`.
- **Verification:** `node --check` passed on all 3 JS files; `22/22` backend tests passed; live Playwright audit (`ui_after_capture.py`) reported **`0` page errors, `0` console errors, `0` HTTP 4xx/5xx**, `initial_data_theme="dark"`, `lab_escape_closed=true`, `controls_escape_closed=true`, `traces_filter_row_same_line=true`.

### 2027-01-02 — Phase 4: Runtime Diagnostics, Fallback Log & On-Demand System Readiness
- **Problem:** Missing optional dependencies and fallbacks behaved inconsistently — some showed modals (Docker), some printed only to terminal (`speech_recognition`), and some silently skipped (`browser_gate.py` Playwright, `workspace_validator.py` `node`).
- **Fix & Architecture:**
  - `backend/core/runtime_diagnostics.py`: bounded (`200` entries), deduped (`count` + `last_seen`), thread-safe JSON log (`backend/data/runtime_diagnostics.json`, gitignored) + on-demand `probe_system_readiness()` (Ollama, Local VLM, Playwright + Chromium binary, Docker, OpenCV, Wake Word, Node.js, OS Notification Listener, Tailscale) with zero background polling.
  - Wired real runtime hooks into `browser_gate.py`, `workspace_validator.py`, `wake_word_listener.py`, `vision_pilot.py`, `account_hub.py`, `tool_rag.py`, `chat_router.py`, and `os_notification_listener.py`.
  - `backend/api/diagnostics_router.py` & `backend/api/main.py`: strictly localhost-only `GET /api/system/diagnostics` and `DELETE /api/system/diagnostics`.
  - `frontend/js/diagnostics_panel.js` & `frontend/index.html`: collapsed `<details>` Settings card (`Diagnostics & Fallbacks`) that lazy-loads ONLY on expand/Re-check, with `data-copy` safe 1-click install-command copy buttons.
  - `pyproject.toml`: added `[project.optional-dependencies]` (`browser`, `vision`, `voice`, `os-notifs`, `all`).
- **Verification:** `verify_runtime_diagnostics.py` + Phase 1–3 account suites + `node --check frontend/js/diagnostics_panel.js` + live Playwright screenshot check (verifying zero diagnostics fetch while collapsed and full readiness + log rendering when expanded).

### 2027-01-02 — Phase 3: Cross-Platform OS Notification Listener, Triage Checkbox & Browser Login Window
- **Goal:** Finish the final Phase 3 polish for Connected Accounts cleanly across Windows, Linux, and macOS (without fragile private-DB hacks).
- **Files:**
  - `backend/core/os_notification_listener.py`: Windows native `UserNotificationListener` (via optional `winsdk`/`winrt`), Linux `dbus-monitor` (`org.freedesktop.Notifications.Notify`), and graceful unsupported status on macOS (pointing users to direct IMAP IDLE / REST / webhook / MCP connectors). Default OFF (`0` threads), `ignored_apps` filter, funnels into `event_collector.process_incoming_event()`.
  - `backend/core/account_hub.py`: added `open_browser_login_window(account_id)` launching a visible persistent Playwright Chromium profile inside `backend/data/browser_profiles/` (zero passwords ever stored).
  - `backend/api/accounts_router.py` & `backend/api/main.py`: added localhost-only `GET/POST /api/accounts/os-notifications`, `POST /api/accounts/{id}/open-login`, and startup sync.
  - `frontend/js/accounts_panel.js` & `frontend/index.html`: added 1-line `Triage` checkbox per API/IMAP account row, `Login` button on `browser_session` rows, and compact `OS Notification Listener` toggle/status row.
- **Verification:** `verify_phase3_accounts.py` + `verify_event_collector.py` + `verify_account_hub.py` + `node --check frontend/js/accounts_panel.js`.

### 2027-01-02 — Phase 2: Universal Event Collector & Fail-Open Jarvis Smart Triage (`event_collector.py`)
- **Goal:** Provide real-time/low-overhead notification collection across **any** REST API, email inbox, or webhook source with zero hardcoded apps, zero hardcoded keywords, and fail-open AI triage powered by the user's own `memory_pilot` priorities.
- **Design & Files:**
  - `backend/core/event_collector.py`:
    - Normalizes arbitrary REST/webhook/IMAP payloads into one `UniversalEvent` (`{event_id, account_id, source, sender, title, snippet, user_participated, received_at}`) with configurable dot-notation `items_path`.
    - `ETag` / `If-Modified-Since` conditional polling (`304 Not Modified` costs zero parsing / zero AI calls) with automatic unseen-ID dedupe fallback.
    - Pure-stdlib RFC 2177 `IMAP IDLE` push client (`readonly=True`, clean `DONE` exit, exponential reconnect backoff) for email accounts.
    - Generic constant-time HMAC-SHA256 signed webhook receiver (`POST /api/accounts/webhook/{account_id}`).
    - Zero-hardcoding Stage 1 gate (dedupe + user `muted_senders` + optional RFC `Precedence: bulk` / `Auto-Submitted: auto-generated` check).
    - Fail-open Stage 2 zero-tool AI Triage Judge (`memory_pilot` top-K context + `prompt_injection_guard` sanitization; invalid JSON / offline LLM falls back to `"quiet"`, never silently drops/deletes/marks read).
    - Opt-in only (`smart_triage=False` by default → `0` collector threads, `0%` background waste).
  - `backend/api/accounts_router.py`: added `GET /api/accounts/events`, `POST /api/accounts/{id}/triage`, `POST /api/accounts/{id}/mute`, `POST /api/accounts/{id}/poll-now`, and HMAC-verified `POST /api/accounts/webhook/{id}`.
  - `backend/api/main.py`: calls `event_collector.sync_collector_threads()` on primary startup.
- **Verification:** `backend/tests/verify_event_collector.py` (**`5/5 OK`**: real `http.server` `ETag`/`304`, nested `items_path`, HMAC-SHA256 webhook `403`/`401`/`200`, mute/RFC-bulk/fail-open triage, zero idle threads, `IMAP IDLE` `IDLE`/`EXISTS`/`DONE`) + `backend/tests/verify_account_hub.py` (**`8/8 OK`**).

### 2027-01-02 — Universal Zero-Hardcoding Connected Accounts Hub (`account_hub.py`, `accounts_router.py`, `accounts_panel.js`)
- **Goal:** Let Unleash connect **any** external API, email inbox, MCP server, or website session without hardcoding vendors (`if github:` / `if gmail:`), with zero background battery/RAM polling when idle and strict human approval before mutating actions.
- **Design & Files:**
  - `backend/core/account_presets.json`: Tracked declarative connector templates (plus optional user overrides in `backend/data/account_presets.json`).
  - `backend/core/account_hub.py`: 4 protocol connectors (`api_token`, `imap_smtp`, `mcp`, `browser_session`), AES-256-GCM vault secrets via `credential_vault.py`, zero raw token exposure, SSRF/scheme guard (`http`/`https`, blocks cloud metadata hosts), `prompt_injection_guard` sanitization on matched external payloads, demand-driven one-shot watchers (thread starts only when >= 1 rule is enabled, exits cleanly when 0 active), and `pending_approval` write action queue.
  - `backend/api/accounts_router.py` (mounted in `backend/api/main.py`): strictly localhost-only endpoints (blocks `X-Forwarded-For` / `Tailscale-User-Login`).
  - `backend/core/agent_tools.py`: wired 3 universal tools (`list_connected_accounts`, `watch_account`, `queue_account_action`) without bloating compact/balanced core tool diets.
  - `frontend/js/accounts_panel.js` + `frontend/index.html`: calm monochrome `Connected Accounts & Watchers` card inside Settings modal (Connect / Test / Remove / On-Demand Watchers / 1-click Approve & Reject).
- **Verification:** `backend/tests/verify_account_hub.py` (**`8/8 OK`**, real in-process `http.server`, mocked `imaplib`, isolated temp vault/state, localhost-only FastAPI checks, tool dispatch, notification fan-out to `background_jobs._publish_job_event` & `mobile_router.enqueue_mobile_event`), `node --check frontend/js/accounts_panel.js`, and **live Playwright screenshot check** on `#btnStandardSettings` → `#chatSettingsModal` (all 7 presets loaded, 4 dynamic inputs rendered, `Idle (0% background polling)` badge verified, zero JS page errors). Wired `refreshConnectedAccountsUI()` with an in-flight deduplication guard to prevent duplicate concurrent fetches.

### 2027-01-01 — Fixed Stale `ollama:` Embedding Cache Offline Dead-End (`tool_rag.py`) & Tier Tool Cap Tests
- **Symptom:** `verify_wake_word_and_study_routing.py` failed in `run_ci_gate.py` (`AssertionError: None != 'create_dashboard'`) when Ollama was offline, and `verify_frontier_harness_v2.py` failed `[13]` (`<= 24`) and `[14]` (`== 8`).
- **Root Cause 1 (real production bugs):** `prompt_embeddings_cache.json` held a stale `ollama:help me study transformer self attention with a dashboard` vector from an earlier session. `embed_prompt_with_engine()` returned `(vec, "ollama")`, `_ensure_intent_vectors(..., engine="ollama")` failed because Ollama was offline, and `score_semantic_intents()` returned `[]` without falling back to local `minilm`. After fallback, `all-MiniLM-L6-v2` (384-d) scored `create_dashboard=0.5025` vs `normal_chat=0.2293` (`+0.273` margin), blocked by the `nomic-embed-text`-tuned `0.56` floor.
- **Root Cause 2:** Adding `generate_image` (`4c7ef59`) raised `BALANCED_CORE_HOT_TOOLS` to `22` (`22 + 5 = 27` max) and `COMPACT_CORE_HOT_TOOLS` to `9` (`9 + 3 + 3 = 15` max).
- **Root Cause 3 (edge case):** `_PARAM_RE` (`\d+[bm]`) in both `llm-tier-router` and `adaptive_tier.py` could misparse context-length tags like `my-model-1m`/`2m` as `0.001B`/`0.002B` params.
- **Fix & Result:** Added automatic `ollama` → `minilm` fallback inside `score_semantic_intents()` (`tool_rag.py`), accepted dominant-margin winners (`>= 0.45` with `>= 0.15` margin) in `_resolve_compact_backup_intent()` (`unleash_executive.py`), updated `verify_frontier_harness_v2.py` `[13]` (`<= 27`) and `[14]` (`== 9`, `<= 15`), and required `>= 2` digits for `m` suffixes in both repos (`135m`/`500m` still match, `1m`/`2m` return `None`).

### 2027-01-01 — Production Hardware, Quantization & KV-Cache Routing Upgrades (`adaptive_tier.py` + `llm-tier-router v0.2.0`)
- **Problem:** Both `adaptive_tier.py` and standalone `llm-tier-router v0.1.0` only detected single NVIDIA GPUs (`nvidia-smi` line 0), ignored AMD ROCm and Apple Silicon unified memory, lacked quantization/KV-cache memory fitting, had no TTL cache on hot paths, and used a narrow static cloud hint list.
- **Fix & Result:**
  - Added multi-GPU NVIDIA aggregation (`gpus[]`, `gpu_count`, `gpu_vendor`), AMD ROCm (`rocm-smi --showmeminfo vram --showproductname --json`), and Apple Silicon unified memory (`sysctl hw.memsize`, optional `iogpu.wired_limit_mb`, `vm_stat` available RAM) fallback chain to both `llm-tier-router v0.2.0` and `backend/core/adaptive_tier.py`.
  - Added `infer_quantization()` + GQA-aware `estimate_model_memory_gb()` (`weights_gb + kv_cache_gb + runtime_overhead_gb`), Ollama `details.quantization_level` extraction, `offload_required` / `memory_clamped` diagnostics, and conservative clamping for overflowing `fp16`/`bf16`/`fp32` weights.
  - Added thread-safe TTL caching (default 15s in `llm-tier-router`, opt-in `cache_ttl_s` in `adaptive_tier.py` to keep direct live/test probes uncached; enabled in `get_runtime_capabilities()`).
  - Updated cloud model hints + added extensible `extra_cloud_prefixes`/`extra_cloud_hints` (`llm-tier-router`) and `UNLEASH_EXTRA_CLOUD_HINTS` env var (`adaptive_tier.py`). Caught and removed overly broad `"mistral:"` prefix that would have misclassified local `"mistral:7b"` as cloud.
  - Fixed `llm-tier-router/pyproject.toml` SPDX `license = "MIT"` and bumped version to `0.2.0`.
- **Verification:** `llm-tier-router`: `16/16 OK` + live RTX 3050 6 GB probe. `unleash-agent`: `verify_adaptive_tier_v2.py` + `verify_frontier_harness_v2.py` + `verify_image_gen.py` + `verify_os_pilot_hardening.py` + `verify_wake_word_and_study_routing.py`.

### 2027-01-01 — Guarded Embedding-Only CI Test (`verify_wake_word_and_study_routing.py`)
- **Symptom:** Run `#176` had only **1** failure left (`FAILED (failures=1)`): `test_compact_backup_intent_prefers_create_dashboard_for_study_dashboards` returned `None` in minimal CI without `sentence-transformers`.
- **Fix & Result:** Added `@unittest.skipUnless(find_spec("sentence_transformers") is not None, ...)` so it still runs for real locally and skips cleanly in minimal CI.

### 2027-01-01 — Fixed Last CI Failure (`verify_wake_word_and_study_routing.py` without `sentence-transformers`)
- **Symptom:** After the Python 3.11 fix (`0aa2ac8`), CI jumped from `6/13` to **`12/13`**; only `test_semantic_dispatcher_rescues_study_dashboard_from_misrouted_actions` failed (`'web_lookup' != 'create_dashboard'`) because CI does not install `sentence-transformers`.
- **Fix & Result:** Mocked `je._resolve_compact_backup_intent` to return `"create_dashboard"` inside that unit test so it deterministically tests the dispatcher's rescue logic without requiring local embedding model downloads in CI.

### 2027-01-01 — Fixed GitHub Actions CI Red `X` (Python 3.11 f-string Backslash)
- **Symptom:** GitHub Actions `Unleash CI Gate` (Python `3.11`) failed `7/13` suites with `SyntaxError: f-string expression part cannot include a backslash` at `backend/api/chat_router.py:2807–2808` (passed locally on Python `3.12` because PEP 701 allows backslashes in f-strings).
- **Fix & Result:** Replaced `str(proj_dir).replace('\\', '/')` inside the f-string with `proj_dir.as_posix()`. Scanned `backend/` for any other Python 3.11-incompatible f-string backslashes.

### 2027-01-01 — Native `SD 1.5` Resolution Auto-Selection (`image_gen.py`)
- **Symptom:** ComfyUI renders always used `1024×1024` even for `SD 1.5` checkpoints (`DreamShaper_8_pruned.safetensors`), taking `38.16s` cold on an RTX 3050 6 GB GPU.
- **Fix & Result:** Added `_is_sd15_checkpoint()` + `_resolve_comfy_size()` so `SD 1.5` checkpoints render at native `512×512` / `768×432` / `432×768` (~3–5× faster & cleaner composition) while `SDXL`/`FLUX`/`Turbo` stay at `1024×1024`+.
- **Verification:** Added `test_comfyui_native_resolution_sd15_vs_sdxl` in `backend/tests/verify_image_gen.py`.

### 2026-12-30 — Calm Monochrome UI Redesign (`frontend/calm_theme.css`)
- **Problem:** Compared to modern flagship coding UIs, Unleash Studio suffered from border/pill spam across the top navbar, sidebar rows (nested gold model badges), prose chips, telemetry pills, and a crowded 2-row 10-control composer.
- **Fix & Result:** Added `frontend/calm_theme.css` (borderless obsidian surface hierarchy, 95% monochrome grayscale, single `#3b82f6` primary Send accent, centered prose canvas, quiet inline code & telemetry), replaced gold sidebar badge/telemetry inline styles in `script_v2.js` with clean classes, and tucked the 7 secondary composer controls (`Context`, `Token Saver`, `Memory`, `Mount Repo`, `Permissions`, `Sandbox`, `Compute Tier`) inside a sleek floating `Controls` popover (`#composerMorePopover`) while keeping 100% of DOM IDs, JS hooks, and features intact.
- **Verification:** `node --check` passed on `script_v2.js` & `voice_hud.js`; static audit confirmed zero duplicate IDs and zero missing IDs; Playwright live test confirmed `Controls` popover opens/closes cleanly with all 7 controls visible, zero JS page errors, and crisp visual screenshots.

### 2026-12-30 — Decluttered Settings Modal (`frontend/index.html`)
- **Removed 4 noisy/dead checkboxes** from `Standard Settings & Assistant Preferences`:
  1. `Wake-Up Sci-Fi Chime` (`wake_sound` was never read by `wake_word_listener.py`).
  2. `Auto-Send After Command` (defaults ON automatically).
  3. `Speak Replies Aloud (Text Chat)` (typed chat stays silent).
  4. Duplicate `Hand Gesture Control` row (still accessible in the toolbar `Voice` menu).
- **Kept:** `Always-Listening Wake Word`, `Launch Gyro Sphere at Windows Startup`, and `Background Awareness`.

### 2026-12-30 — Removed Sticky Auto-Speak on Typed Chat (`voice_hud.js`)
- **Symptom:** Typed chat replies randomly spoke out loud after page reloads because `localStorage.unleash_chat_speech_enabled` persisted `true` indefinitely.
- **Fix & Result:** `initChatSpeechToggle()` now clears the stale `localStorage` flag and always starts with typed chat silent (`false`). `toggleChatSpeech()` is session-only; mic / wake-word / phone-call prompts still speak back normally.

### 2026-12-30 — `UnboundLocalError: threading` on Multi-Turn Chat (`chat_router.py`)
- **Symptom:** Sending a follow-up message in Agent Studio returned `Local Engine Error: cannot access local variable 'threading' where it is not associated with a value`.
- **Root Cause:** `threading` was imported at module level (`L9`), but 8 redundant inner `import threading` statements inside conditional branches (`L302, L587, L615, L683, L1101, L1201, L1285, L1498`) made `threading` a local variable for the entire endpoint, breaking `threading.Thread(...)` at `L557` whenever `len(req.messages) >= 3`.
- **Fix & Result:** Removed all 8 redundant local `import threading` statements and verified `py_compile`.

### 2026-12-29 — VRAM-Aware Local Image Gen Installer & First Live RTX 3050 6 GB Render
- **Goal:** Let fresh GitHub users set up offline image generation with zero Python conflicts and clear hardware/VRAM warnings (`< 4 GB` / CPU → Cloud API key; `4–11 GB` → `sd15` `DreamShaper 8`; `12 GB+` → `sdxl-turbo`).
- **Files:** Added `scripts/setup_local_image_gen.ps1` (auto-detects GPU/VRAM via `nvidia-smi`, downloads official `ComfyUI_windows_portable_nvidia_cu126.7z` + checkpoint), wired optional prompt into `setup_windows.bat`, and documented the VRAM table in `README.md`.
- **Live Verification (`RTX 3050 6 GB Laptop GPU`):**
  - Installed `ComfyUI v0.50.0` (CUDA 12.6) + `DreamShaper_8_pruned.safetensors` (`1.99 GB`) at `C:\ComfyUI_windows_portable`.
  - Unassisted `image_gen.generate_image(...)` auto-detected ComfyUI on `127.0.0.1:8188` and rendered a crisp `1024×1024` PNG (`1.35 MB`) in **`38.16s` cold** (`0` cloud APIs, `\$0/mo`), visually inspected and verified.

### 2026-12-29 — Fresh-Clone Onboarding Audit: Missing Deps, `venv` Priority & One-Click `setup_windows.bat`
- **Root Causes Found (fresh GitHub clone):**
  1. `requirements.txt` was missing 6 runtime packages imported lazily across features: `segno` (mobile QR pairing SVG), `imageio-ffmpeg` (`media_edit`), `mediapipe` (gesture cursor), `onnxruntime` (low-RAM `<= 8.5 GB` embeddings), `pycaw` + `comtypes` (CoreAudio volume control on Windows).
  2. `start_studio.bat` checked `C:\Program Files\Python312\python.exe` **before** `venv\Scripts\python.exe`, ignoring a user's virtual environment when system Python 3.12 was present, and ran `ollama serve` without verifying Ollama was installed.
  3. No single one-click installer existed to create `venv`, install requirements + Playwright Chromium, copy `.env.example` → `.env`, and check/install Ollama.
- **Fix & Result:** Added the 6 missing packages (with `sys_platform == "win32"` markers for `pycaw`/`comtypes`), switched `start_studio.bat` to prefer `venv` first + friendly Ollama warning, and added idempotent `setup_windows.bat`.

### 2026-12-29 — `edge-tts` Running Event-Loop Crash (`voice_pilot.py`)
- **Symptom:** `verify_mobile_pwa.py` failed with `edge-tts error: asyncio.run() cannot be called from a running event loop`, causing fallback TTS to take `15.5–17.3s` and expire the `15.0s` mobile call lease.
- **Root Cause:** `_synthesize_edge_tts_sync()` called `asyncio.run(_run())` directly even when invoked inside an active FastAPI/WebSocket event loop.
- **Fix & Result:** Check `asyncio.get_running_loop()`; when a loop is already running on the current thread, execute `asyncio.run(_run())` inside a short bounded worker thread (`timeout_sec + 1.5s`).

### 2026-12-29 — Decoupled Multi-Provider Image Generation Subsystem (`generate_image`)
- **Goal:** Give every Unleash agent tier (local or cloud, offline or API-key) production-grade image generation & iterative editing without hardcoding a single vendor or forcing any model.
- **Design & Files:**
  - `backend/core/image_gen.py`: Unified `generate_image()` engine + `image_gen_config.json` + sidecar asset metadata store (`backend/data/generated_images/`).
    - **Axis 1 (Model Tier):** `compact` receives a minimal 2-field schema (`prompt`, `aspect_ratio`); `balanced`/`frontier` receive the full schema including optional `reference_images` (linking `parent_id` for iterative edits).
    - **Axis 2 (Provider Router):** Explicit user choice always wins. On `auto`, probes local `comfyui` → local `a1111` → matching active cloud key (`gemini` / `openai`) → fallback cloud key → honest `not_configured`. Local GPU renders default to async background threads emitting live SSE completion events via `background_jobs._publish_job_event`.
  - `backend/api/images_router.py` (mounted in `backend/api/main.py`): `/api/images/config`, `/api/images/generate`, `/api/images/jobs/{job_id}`, `/api/images/`, `/api/images/{filename}`, `DELETE /api/images/{filename}` — strict filename traversal protection, localhost-only config/delete (blocks reverse-proxied headers), paired-mobile auth for reads/generation, zero raw API key exposure.
  - Wired into `agent_tools.py` (`AGENT_TOOLS_SCHEMA`, `FRONTIER_TOOLS_SCHEMA`, `dispatch_tool`), `balanced_harness.py`, and `compact_harness.py` (tier-adaptive 2-field schema override).
- **Verification:** `backend/tests/verify_image_gen.py` (11 tests covering config, 2-axis routing, all 4 providers mocked, async local job + SSE hook, path traversal, auth, API key secrecy, tool dispatch & FastAPI endpoints).

### 2026-12-27 — Single-Source-of-Truth Assistant Name (`get_assistant_name()`)
- **Symptom:** The executive prompt hardcoded `"You are Unleash"` / `"You are Unleash-Agent"` (and even referenced `'unleash'` as the example wake word), clashing with users' configured wake words (`wake_words: ["jarvis"]`) and baked Modelfile personas (e.g. `jarvis-qlora:latest`).
- **Root Cause:** No shared helper resolved the active assistant name from `voice_config.json`.
- **Fix & Result:** Added `get_assistant_name()` in `backend/core/voice_pilot.py` (resolution: `assistant_name` → first capitalized `wake_words` entry → `"Unleash"`) and `_assistant_name()` in `backend/core/unleash_executive.py`, replacing all 7 hardcoded `"You are Unleash"` / `"You are Unleash-Agent"` system prompts while keeping the static prefix cache-stable across turns.
- **Prevention:** Unit-tested all 3 resolution branches (`assistant_name` override, `wake_words` fallback, `"Unleash"` default) plus `verify_os_pilot_hardening.py` and `verify_wake_word_and_study_routing.py`.

### 2026-12-27 — Live `repo_bench` Battle-Test: `-39%` Steps, `-32%` Time, `-35%` Tokens & `store_relation()` `NoneType` Fix
- **Benchmark (`cloud:gemini:gemini-3.5-flash-lite`, `repo_bench` vs Dec 3 baseline):**
  - `pass@1`: **`4/5` (`80.0%`)** → **`4/5` (`80.0%`)** (0 regressions; task 5 `repo_ts_invoice_ledger` hit a 25s Gemini HTTP 429 backoff and timed out at `120s`)
  - Avg steps: `17.4` → **`10.6`** (**`-39.1%`**)
  - Avg elapsed time: `111.72s` → **`75.49s`** (**`-32.4%`**)
  - Total tokens: `7,860` → **`5,100`** (**`-35.1%`**)
- **Bug Caught:** `[RunTracer] Non-fatal exception at stage=async_memory_sync: 'NoneType' object is not subscriptable` fired on all 4 passing tasks.
- **Root Cause:** `memory_pilot.store_relation()` (`line 677–678`) subscripted `s_row[0]` / `t_row[0]` after `store_entity()` intentionally skipped ephemeral test project names (`eval_*`).
- **Fix & Result:** Added `if not s_row or not t_row: skipped = True; return` and returned `{"status": "skipped", ...}`.
- **Live Prefix Cache Verified:** Trace `run_1798352801494_af21a88b` recorded **`cached_tokens: 13,185 / 15,377` (`85.7%` hit rate!)** on Gemini immediately after our prefix-stable prompt caching pass.
- **Task 5 (`repo_ts_invoice_ledger`) Root Cause Found:** Re-running with `--timeout 180` revealed the agent burned 18+ steps trying to locate `node.exe` because inside `windows_appcontainer_pty`, `C:\Program Files\nodejs\node.exe` lacks `ALL APPLICATION PACKAGES:(RX)` (`Access is denied.`) and even a readable portable `node.exe` fails inside a zero-capability AppContainer with **`exit_code: -1073741502` (`0xC0000142 STATUS_DLL_INIT_FAILED`)**.
- **Security-Preserving Fix:** Reverted any ACL relaxation attempt and added an explicit `[Sandbox Note]` in `pty_manager.py` when Node/npm/npx/tsc fails inside `windows_appcontainer_pty` — telling the agent immediately not to loop searching for `node.exe` and that Node.js execution requires Docker Desktop (zero security weakening!).

### 2026-12-27 — Frontier Harness Parity Pass: 1M Context, Dynamic Compaction, Parallel Edits, Prefix Caching, SSE Background Jobs & 2-Axis Subagents (`9985781` → `c0e71fc`)
- **Symptom:** Even with strong cloud models, `chat_router.py` capped `context_window` at `64K` and sliced history to `prior_history[-6:]`; `balanced_harness.py` / `frontier_harness.py` used fixed `keep_recent_turns` (`8 / 16`) and `obs_char_cap` (`4500 / 7500`); `unleash_executive.py` put `Live Real-Time Clock` and ambient telemetry at line 2 (invalidating KV/prefix caches every turn); parallel batching skipped non-overlapping edits; no async background job or subagent SSE wakeups existed.
- **Fix & Result:**
  - Lifted `ChatRequest.context_window` cap to `1048576` (`1M`) and added `_pack_history_by_token_budget()` (`~40%` of live budget across all 3 tiers; verified `22/40` compact vs `40/40` frontier).
  - Scaled `keep_recent_turns` (`6–24` / `12–48`) and `obs_char_cap` (`4.5K–60K`) dynamically from `context_window`.
  - Added shared `can_run_tool_batch_parallel()` so distinct-path `edit_file`/`write_file` calls execute in parallel while collisions/shell calls stay sequential (preserving Post-Edit Verification Gate tracking).
  - Pinned static system prefixes before volatile live context in `unleash_executive.py`, `balanced_harness.py`, and `frontier_harness.py`.
  - Built `background_jobs.py` (`CREATE_NO_WINDOW`, rolling 400-line buffer, stdin forwarding, strict-sandbox guard) + `GET /api/daemon/background-jobs/stream` SSE + live Chat Arena completion cards.
  - Built `subagent_runner.py` + `resolve_subagent_policy()` (2-axis rule: Model Tier gates spawning & retries; Hardware Tier caps concurrency at `1` on CPU/edge GPU, `3` on `20 GB+`, `5` on Cloud; `max_depth=1`) sharing the SSE wakeup stream.
- **Bug Caught in Stress Test:** Fixed `_prune_old_unlocked()` in both `subagent_runner.py` and `background_jobs.py` where `break` at index `0` let finished entries accumulate behind a long-running oldest job. Fixed to skip active entries and evict oldest finished ones (`7/7` brutal edge tests passed).

### 2026-12-27 — Gesture Mode Orphaned Worker Fix, Tilt-Invariant Scroll & Option B Click/Zoom (`266de7b`)
- **Symptom:** Turning gesture mode OFF sometimes failed to stop cursor tracking; `PEACE` scroll required waving the whole hand and broke when tilted; pinching thumb+middle to zoom moved the cursor instead.
- **Root Cause:** If the backend was briefly unreachable when turning gesture ON, `unleash_desktop_hud.py` started an in-process standalone worker (`pythonw.exe`), so later HTTP `OFF` calls to `python.exe` left it running. `PEACE` scroll tracked raw palm screen-Y instead of fingers. In `_classify_pose()`, `POINT` returned before `MID_ZOOM` was checked.
- **Fix & Result:** Always stop any local HUD gesture worker on `OFF` + raised `stop()` join timeout to `2.5s`; added palm-axis-projected tilt-invariant `two_finger_scroll_val` with held auto-scroll down; moved `MID_ZOOM` above `POINT` and added quick-tap (`<0.28s`) **1× Click / 2× Double-Click** vs hold **Zoom**. Verified `verify_gesture_pilot.py`: `12/12 OK`.

### 2026-12-26 — 3-Tier Dynamic Tool Harness, Fake `"Goal completed."` & Identity Clash (`v3.1.0` / `ff4003a`)
- **Symptom:** On `jarvis-qlora:latest` (1.5B), questions like `"This is open or it's in sleep mode."` triggered `os_loop` with `query: "open"` and returned `"Goal completed."`; `"Start camera and click photo"` returned `"Stopped OS loop."`; assistant alternated between `"Unleash"` and `"Jarvis"`.
- **Root Cause:** No argument validation before launching `os_loop`, legacy canned fallback strings when `os_loop` exited with 0 steps executed and empty `reply`, overlapping `hardware_telemetry` / `desktop_perception` / `os_loop` prompt rules, and `jarvis-qlora`'s Modelfile baked `"You are Jarvis..."` colliding with the harness's `"You are Unleash..."`.
- **Fix & Result:** Added `first_step` + tightened guidelines, single validator `_validate_tool_action_args()`, tier-dynamic retries (`compact=0`, `balanced=1`, `frontier=2` in `adaptive_tier.py`), and `_narrate_tool_outcome_with_llm()` so the chosen LLM speaks real outcomes honestly (zero fake `"Goal completed."` when 0 steps ran).
- **Prevention:** Unit assertions in `verify_os_pilot_hardening.py` + empty-done guard check (`status == "aborted"`).

### 2026-12-26 — Laptop Voice Ignored on Mobile Calls & Robotic Piper Default (`v3.1.0` / `ff4003a`)
- **Symptom:** Phone calls spoke in a robotic British male voice instead of the laptop's configured `en-US-GuyNeural`.
- **Root Cause:** `_synthesize_tts_clip_and_b64()` hardcoded local Piper (`unleash-medium.onnx`, dataset `jarvis-medium`) and never read `backend/data/voice_profiles/voice_config.json`.
- **Fix & Result:** Wired mobile calls to follow `voice_config.json` by default (Edge-TTS or Piper `.onnx`, with offline Piper fallback), plus added `/api/mobile/voices*` and native Kotlin SAF file picker/uploader (`pickDocumentFile` / `uploadVoicePair`) so users can upload, name, and toggle custom offline Piper `.onnx` + `.onnx.json` voices straight from their phone.

### 2026-12-26 — Auto-Rotate Locked & Live Cam Strobe Flicker (`v3.0.3` / `e2f43dd`)
- **Symptom:** Fullscreen **Laptop Screen** / **Laptop Camera** ignored the phone's Auto-Rotate setting; **Live Cam** flashed/strobed like rapid camera snaps.
- **Root Cause:** `app.json` (`"orientation": "portrait"`) and `AndroidManifest.xml` (`android:screenOrientation="portrait"`) overrode system Auto-Rotate; Android React Native `<Image>` defaults to `fadeDuration={300}` on every frame swap. Also `CAP_MSMF` caused slow webcam cold-opens and `setInterval(..., 800)` capped Live Cam at `1.25 fps`.
- **Fix & Result:** Switched to `"orientation": "default"`, `android:screenOrientation="unspecified"`, `supportedOrientations` on the fullscreen modal, `fadeDuration={0}` on all Screen/Camera previews, `CAP_DSHOW` first (`CAP_MSMF` fallback), and a non-overlapping ~8–10 fps loop.

### 2026-12-26 — RAM Optimization Pass (`#1–#4`) (`04fb6e8`, `d2def17`, `ae75275`)
- **Symptom:** `python.exe` (Uvicorn) committed `2.85 GB` private memory while idle, and Ollama held models for `30m`.
- **Root Cause:** 3 separate in-process copies of `SentenceTransformer("all-MiniLM-L6-v2")` (`memory_pilot`, `cyber_rag`, `semantic_code_index`), `EasyOCR` and `faster-whisper` cached permanently, and two `"keep_alive": "30m"` sites.
- **Fix & Result:** Shared single `MiniLM` instance, added `release_idle_ocr_reader(300)` and `release_idle_whisper_model(900)` on the existing 30s loop (zero extra threads), standardized `keep_alive` to `"10m"`, and added dynamic `embedding_profile` (`onnx_int8` on `≤ 8.5 GB` RAM, `pytorch` above). Live `python.exe` dropped to `~1,025 MB` with zero quality loss.

### 2026-12-26 — Locked Laptop Went Offline (Modern Standby S0) (`4950021`, `4baa061`)
- **Symptom:** Locking the laptop and leaving it idle turned the phone status dot red/offline until a key was pressed.
- **Root Cause:** Windows Event Log showed Event `506` (`Entering Modern Standby`, idle timeout) at `17:34:47` and Event `507` (`Exiting Modern Standby`, keyboard) at `19:48:25` — suspending Uvicorn & Tailscale sockets.
- **Fix & Result:** Added per-thread Win32 `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` (no `ES_DISPLAY_REQUIRED`, so screen still locks & turns off normally) inside `mobile_router.py` — active when paired + plugged in **or** on battery `> 30%`, auto-released `≤ 30%` / unpaired / shutdown.

### 2026-12-26 — Stale `cognitive_hud.js` Cache Showed `0 / 1` Connected Devices (`ff4003a`)
- **Symptom:** Desktop Settings showed `Locked to: samsung SM-S921E` alongside `CONNECTED DEVICES 0 / 1 · No devices connected.`
- **Root Cause:** `frontend/index.html` referenced `/static/js/cognitive_hud.js?v=1`, so the browser served the cached JS without `renderMobileConnectedDevices()`.
- **Fix & Result:** Bumped query string to `?v=2` and removed the redundant `Send Test Message` button.

### 2026-12-26 — `brainstorm_start` Demotion Blindly Forced `web_lookup` (`"Start camera"`)
- **Symptom:** `"Start camera"` returned `"I couldn't find verified information on that."` (`router_telemetry.jsonl`: `action: "web_lookup"`, `fallback_used: "harness_web_lookup"`).
- **Root Cause:** In `unleash_executive.py` line `3196–3199`, when `jarvis-qlora` emitted `brainstorm_start` and `_resolve_compact_backup_intent()` returned `None`, the `else:` branch blindly rewrote `action` to `web_lookup` (running a DuckDuckGo search for `"Start camera"`!).
- **Fix & Result:** Replaced the blind `web_lookup` fallback with `launch_app` (if `parsed["app"]` is present) or `conversational` (otherwise).

### 2026-12-26 — Hand Gesture Cursor Mode Smoothness Optimization (`gesture_pilot.py`)
- **Symptom:** Hand gesture cursor felt heavier and jittier than a bare 30 fps webcam hand-tracking controller.
- **Root Cause:** Four CPU bottlenecks in `backend/core/gesture_pilot.py`: `num_hands=2` doubled inference cost; `GestureRecognizer` ran a redundant second CNN on top of landmarks alongside the `kinivi` MLP; `480×360` resize did extra BGR→RGB pixel work; low `0.30/0.25` confidence let noisy detections fight the `OneEuroFilter`.
- **Fix & Result:** Switched to lightweight `HandLandmarker` only, `num_hands=1`, `320×240` resize, and `0.50/0.45/0.45` confidence thresholds (keeping `OneEuroFilter` + 120 Hz cursor glide intact).

### 2026-12-26 — `harness_web_lookup` Hijacked Normal Chat into `"I couldn't find verified information on that."`
- **Symptom:** Normal questions (`"Are you hallucinating?"`, `"What do u understood"`, `"Who created u?"`) returned `"I couldn't find verified information on that."` or unrelated workstation status.
- **Root Cause:** `_resolve_compact_backup_intent()` in `unleash_executive.py` had a loose `min_score=0.50` / `0.01` margin fallback forcing `web_lookup` over `"conversational"`, and its `normal_chat` prototype only listed greetings.
- **Fix & Result:** Expanded `normal_chat` semantic prototypes to include assistant identity/meta/follow-up questions and raised override threshold from `0.50/0.01` to `0.62/0.07`. Zero hardcoded reply strings.

### 2026-12-26 — `_is_multistep_os_goal` Falsely Promoted Simple App Launches to `os_loop`
- **Symptom:** Saying `"Hello Service, Open Camera."` or `"Can you close WhatsApp?"` hung in `Thinking...` and failed with `status: "error"`.
- **Root Cause:** `router_telemetry.jsonl` showed `_is_multistep_os_goal()` (`min_score=0.52`, `len >= 4 words`) scored `0.5217` on `"Hello Service, Open Camera."` and `0.5366` on `"Can you close WhatsApp?"`, promoting 1-step commands into multi-step `os_loop`.
- **Fix & Result:** Raised `_is_multistep_os_goal()` to `len >= 6 words` and `min_score=0.64, min_margin=0.04` (blocks simple 4-word launches/closes while preserving real multi-step goals scoring `~0.70`). Also added `awaitReply.get()` to `inEchoGuard` in `UnleashCallService.kt` (`v2.8.2`) so room noise never cancels a slow model mid-thought.

### 2026-12-26 — Flashing Terminal Popups from Background `tailscale.exe` Calls
- **Symptom:** Black terminal windows flashed open briefly every ~15s while Unleash ran silently in the background.
- **Root Cause:** Three `subprocess.run([ts_bin, ...])` calls (`ip -4`, `status --json`, `serve status`) in `backend/api/mobile_router.py` were missing `creationflags=subprocess.CREATE_NO_WINDOW`.
- **Fix & Result:** Added `CREATE_NO_WINDOW` (on Windows) to all three Tailscale CLI calls in `_detect_network_info()`.

### 2026-12-26 — `desktop_perception` Harness Bug & Intercom PA Mode (`v2.8.0`)
- **Symptom:** Asking *"Is someone using my laptop? If yes what are they doing?"* even with `huihui_ai/qwen3-abliterated:14b` returned the canned line *"Your active environment includes IDE / Code Editor (Antigravity), Python Runtime. Top memory consumer is language server."* Also, long model names pushed `Unpair` off the right edge of the header.
- **Root Cause:** 100% harness bug — `_execute_parsed_executive_action` for `desktop_perception` threw away the user's question and the LLM, returning a hardcoded f-string template with no idle/activity telemetry.
- **Fix & Result:** Replaced the hardcoded template with live `GetLastInputInfo` idle seconds + active window + `dev_stack` passed straight to the selected LLM (`_call_executive_chat_text`). Added `POST /api/mobile/intercom` + `/intercom-audio` (laptop speaker PA mode via in-RAM Piper + `winsound.SND_MEMORY`), `copyToClipboard`, chat/transcript timestamps, long-press Copy, `"↓ Latest"` pill, mini live-call bar, and `maxWidth: 112` header overflow fix.

### 2026-12-26 — Missing `close_app` in Executive JSON Schema Enum
- **Symptom:** Saying `"Close WhatsApp."` / `"Close WhatsApp right now."` returned `"On it"` and never closed WhatsApp (`router_telemetry.jsonl` showed `action: "launch_app"`!).
- **Root Cause:** The prompt example instructed the model to emit `"action": "close_app"` and `_execute_parsed_executive_action` handled it, **but `"close_app"` was missing from `_EXECUTIVE_RESPONSE_JSON_SCHEMA["properties"]["action"]["enum"]`**. Ollama's constrained JSON decoding literally prevented any model from outputting `"close_app"`.
- **Fix & Result:** Added `"close_app"` to both `_EXECUTIVE_RESPONSE_JSON_SCHEMA` enum and `_CACHEABLE_FAST_ACTIONS` in `backend/core/unleash_executive.py`.

### 2026-12-26 — Stable `ANDROID_ID` Device Lock (`v2.6.2`)
- **Symptom:** After reinstalling or clearing app data, the same paired phone (`100.71.196.65`) received `403 device_locked_reject` (`mismatched_device_id`).
- **Root Cause:** `getOrCreateDeviceId()` generated a random string stored only in `SecureStore`, which wipes on uninstall/clear-data.
- **Fix & Result:** Added `UnleashCallModule.getStableDeviceId()` reading `Settings.Secure.ANDROID_ID` (scoped per phone + release signing key) as the primary `device_id`, plus a clear UX message pointing to **Revoke & Rotate** on the laptop when switching phones.

### 2026-12-26 — Modern Standby (S0) Black-Screen Sleep Freeze
- **Symptom:** Telling Unleash to "put PC on sleep" turned the screen black while the power LED stayed on, and neither keyboard nor trackpad woke the laptop (required forced shutdown).
- **Root Cause:** `powercfg /a` confirmed this laptop only supports **Standby (S0 Low Power Idle)** and **Hibernate** (S3 is disabled in firmware). Calling `powrprof.SetSuspendState(0,0,0)` / `rundll32 powrprof.dll,SetSuspendState 0,1,0` on S0-only NVIDIA laptops triggers a half-sleep black-screen deadlock.
- **Fix & Result:** `system_control("sleep_workstation")` now inspects `powercfg /a` dynamically; on S3-capable PCs it uses `SetSuspendState(False, False, False)`, and on S0-only laptops it safely calls `LockWorkStation()` + `SC_MONITORPOWER=2` (display off, wakes immediately on any key/trackpad tap). Added explicit `hibernate_workstation` (`shutdown /h`).

### 2026-12-26 — S24 Soak Fix: Voice Cutoff, Stale `interruptRequested`, & Audio Focus (`v2.6.1`)
- **Symptom:** On real S24 testing (`samsung SM-S921E`), voice occasionally cut out mid-sentence on speakerphone, and sometimes only text appeared with no spoken audio when switching to another app.
- **Root Cause:** Three compounding issues in `UnleashCallService.kt`:
  1. Barge-in set `interruptRequested = true` and `onMessage("transcript")` never reset it, so `onMessage("chunk")` silently dropped the next turn's WAV while still emitting text.
  2. `playWavBlocking` used `USAGE_MEDIA` on speakerphone, bypassing Android's `AcousticEchoCanceler` reference signal, and barge-in threshold (`1.9x / 200ms`) was too sensitive for speakerphone.
  3. `MediaPlayer` did not request `AudioFocus` (`AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`), so opening other apps interrupted audio.
- **Fix & Result:** Reset `interruptRequested = false` on `transcript`/`end_turn`/barge-in and gate chunks strictly by `turn_id`; always use `USAGE_VOICE_COMMUNICATION` so hardware AEC cancels Unleash's own output; raised speakerphone barge-in guard to `max(3.0x, 4200)` sustained `400ms` (earbuds `2.0x / 300ms`); wrapped playback in `AudioFocusRequest` (`AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK`). Verified `ws_auth_ok` with `header_auth` on real S24 before patching.
- **Prevention:** Added to S24 soak test checklist in `docs/RUNBOOK.md`.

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

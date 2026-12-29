<div align="center">

<img src="frontend/assets/logo.svg" width="88" height="88" alt="Unleash-Agent Studio Logo" />

# ⚡ Unleash-Agent Studio

### Talk to, control, and see your Windows PC from anywhere — 100% local, zero cloud fees.

**An offline-first AI OS pilot & Android companion (`v3.0.0`) with full-duplex voice calling, remote webcam/mic, Vector-KV neural memory, a floating 3D HUD, and a dynamic hardware-adaptive harness that runs smoothly even on a 6 GB laptop GPU.**

[![CI](https://github.com/sanyam47/unleash-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/sanyam47/unleash-agent/actions/workflows/ci.yml)
[![Mobile](https://img.shields.io/badge/Android%20App-v3.0.0-brightgreen?style=flat-square&logo=android)](#unleash-mobile-v300--your-pc-in-your-pocket)
[![Hardware](https://img.shields.io/badge/Hardware-RTX%203050%20(6GB)%20Safe-green?style=flat-square)](#why-it-feels-snappy-on-a-regular-laptop)
[![Ollama Engine](https://img.shields.io/badge/Ollama-100%25%20Offline-black?style=flat-square&logo=ollama)](#)
[![Voice Engine](https://img.shields.io/badge/Piper%20TTS-Offline%20Neural-purple?style=flat-square)](#)
[![Docker Test Gate](https://img.shields.io/badge/Docker%20Sandbox---network%20none-blue?style=flat-square&logo=docker)](#security--privacy)
[![Dual License](https://img.shields.io/badge/License-Dual%20(Community%20%7C%20Enterprise)-purple.svg?style=flat-square)](LICENSE)

<br/>

**[Quickstart](#-quickstart)** · **[Mobile App](#-unleash-mobile-v300--your-pc-in-your-pocket)** · **[Architecture](#-under-the-hood)** · **[Security](#-security--privacy)** · **[Docs](#-engineering-docs)**

</div>

---

## 🧭 What It Feels Like to Use

Most AI tools die when Wi-Fi drops, charge monthly fees, and can't touch your actual PC. **Unleash** gives your consumer laptop a real local brain *and* puts it in your pocket.

### 1. On Your Desk — Silent Launch, 3D HUD & Hands-Free Voice
Double-click **`Unleash Agent`** on your Desktop (zero terminal clutter) or right-click anywhere → **Open Unleash**.

| Floating 3D Gyro Sphere Menu | Dynamic Island HUD Mode |
| :---: | :---: |
| ![Floating 3D Gyro Sphere Right-Click Menu](docs/screenshots/sphere_menu.png) | ![Dynamic Island HUD Mode](docs/screenshots/dynamic_island.png) |

* **Left-click Sphere / Island** to toggle local Silero VAD + `faster-whisper` voice listening (glows emerald when active).
* **Press `Ctrl+Shift+Space`** anytime to hide or summon the HUD without stopping background agents.
* **1-Hand Gesture Cursor (`gesture_pilot.py`)** — optimized `320×240` `HandLandmarker` tracks a single hand smoothly for webcam cursor, click, drag, and zoom.
* **Screen Pointer Overlay** — on-demand click-through visual pointer right over your active window.

### 2. In Your Pocket — Full-Duplex Calling & Remote Laptop Control
Pair your Android phone once with a QR scan over private **Tailscale HTTPS** (zero port forwarding), and your laptop becomes reachable anywhere:

* **WhatsApp-Style Live Voice Calls (`WS /api/mobile/ws/call`)** — raw `16 kHz` PCM streaming straight into RAM → `faster-whisper`, with hardware `AcousticEchoCanceler` barge-in, `AudioFocusRequest`, and **in-RAM Piper TTS (`67–123 ms` warm)**.
* **Call Logs & Transcripts** — grouped call history right in the `Laptop` tab with full text transcripts, timestamps, copy, and single/bulk delete.
* **Remote Camera & Mic (`v3.0.0`)** — tap **Snap** for one photo, **Live Cam** for continuous view (auto-releases after 10s so the webcam LED goes dark), and **Listen Mic** with a live **Speaker / Earpiece** toggle.
* **Real-Time Live Intercom (`WS /api/mobile/ws/intercom`)** — speak or type from your phone and play straight out of your laptop speakers in ~100 ms chunks.
* **Pick Your Own Model** — switch between any installed Ollama model (`1.5B`, `8B`, `14B+`) from either your desk or your phone. The harness adapts dynamically — it never overrides your choice.
* **Autonomous Wake-Up Ringing** — native Android `CallStyle` incoming calls for urgent PC events, with optional killed-app **FCM HTTP v1** push and per-warning cooldowns.
* **Clean 2-Tab App + In-App Updater** — simple `Chat` · `Laptop` navigation, inverted bottom-anchored chat, floating `↓ Latest` pill, mini live-call bar, and built-in APK self-updater.

### 3. In the Studio — Memory, Agents & Fine-Tuning

| Agent Studio & Vector-KV Memory | Model Forge (LLM Studio & Fine-Tuning) |
| :---: | :---: |
| ![Unleash Agent Studio Chat Arena](docs/screenshots/chat_arena.png) | ![Unleash Model Forge LLM Studio](docs/screenshots/llm_studio.png) |

* **Agent Studio:** Run local Ollama models with **Vector-KV: ON/OFF** neural PDF/photo memory, **Agentic: ON** tool execution, **Mount Repo** indexing, and live latency/token telemetry.
* **Calm Monochrome `Lab` Drawer:** `Suggestions` (`Got it` passive tips), `Sim Lab`, `Patches`, and humanized `Activity` right beside your chat.
* **Model Forge:** Harvest datasets, run free **Kaggle Dual-T4 QLoRA/DoRA** fine-tunes, and bake quantized GGUF personas directly into local Ollama.

---

## ⚡ Why It Feels Snappy on a Regular Laptop

| Engineering Choice | What It Does for You |
| :--- | :--- |
| **In-RAM Piper TTS pre-warm** | Moves `5.9s` cold load off turn 1 → **`67–123 ms` warm** sentence synthesis |
| **Streaming NDJSON + raw-PCM WS** | Sentence 1 plays in RAM while Ollama generates sentence 2 (no temp disk files) |
| **Shared single `all-MiniLM-L6-v2`** | Deduplicated across `memory_pilot`, `cyber_rag`, and `semantic_code_index` (0% quality loss) |
| **Idle-unload + `10m` `keep_alive`** | Frees `EasyOCR` after 5 min idle, `Whisper` after 15 min idle, and LLM VRAM/RAM after 10 min |
| **Dynamic `embedding_profile`** | Automatically uses `onnx_int8` on **≤ 8.5 GB RAM** PCs and full `pytorch` above (zero drift on 16 GB+) |
| **Smart Keep-Awake (Windows)** | Screen still locks & turns off normally, but laptop stays **online** when plugged in or on battery **> 30%** (auto-sleeps ≤ 30%) |
| **Modern Standby (S0) safe sleep** | Inspects `powercfg /a` first — avoids S0 black-screen hangs on modern laptops |

---

## 📱 Unleash Mobile (`v3.0.0`) — 5-Step Setup

1. **Install [Tailscale](https://tailscale.com/)** on both your Windows PC and Android phone (same account).
2. **Start Unleash** on your PC and open **Settings → Mobile Remote & Security**.
3. **Install the Android APK** from `mobile-app/android/app/build/outputs/apk/release/Unleash-v3.0.0.apk` (or build reproducibly via `mobile-app/plugins/withUnleashNative.js` + `npx expo prebuild`).
4. **Scan the QR code** once — your phone is permanently bound via `Settings.Secure.ANDROID_ID` (reinstalling won't lock you out; every other phone is blocked).
5. *(Optional)* Add your own Firebase `google-services.json` and `backend/data/firebase_service_account.json` to enable killed-app **FCM HTTP v1** wake-up ringing.

> **Tip:** Your laptop stays reachable when **locked & plugged in** (screen turns off normally). It automatically releases Keep-Awake when **on battery** or **closed**.

---

## 🏛️ Under the Hood

```
                              ┌────────────────────────────────────────────────────────┐
                              │            UNLEASH-AGENT STUDIO + MOBILE v3.0          │
                              └──────────────────────────┬─────────────────────────────┘
                                                         │
   ┌──────────────────┬──────────────────┬───────────────┼──────────────────┬──────────────────┐
   ▼                  ▼                  ▼               ▼                  ▼                  ▼
┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│1. VECTOR-KV  │ │2. ADAPTIVE   │ │3. MODEL      │ │4. FULL-DUPLEX│ │5. REMOTE     │ │6. 6-LAYER    │
│Neural Memory │ │HARNESS & OS  │ │FORGE / QLoRA │ │VOICE & HUD   │ │MOBILE v3.0   │ │DOD & SANDBOX │
│WinOCR & KG   │ │Win32 & CDP   │ │Kaggle -> GGUF│ │Silero+Piper  │ │Tailscale+AEC │ │Docker / AST  │
└──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘
```

* **Vector-KV Neural Memory & WinOCR (`memory_pilot.py`):** Drop PDFs, docs, notes, or photos for offline extraction via Windows OCR (`win_ocr.ps1`), entity knowledge graph routing, and dynamic hardware seeding.
* **Dynamic Hardware & Model Harness (`adaptive_tier.py`):** 5 compute tiers (`cpu_safe`, `lite_edge`, `cloud_metered`, `cloud_balanced`, `frontier_ultra`) + model parameter profiling automatically scale context windows, OCR GPU/DPI, dashboard mode, and embedding runtime (`onnx_int8` vs `pytorch`).
* **Closed `See -> Act -> Verify` OS Loop (`unleash_executive.py`, `gui_pilot.py`, `browser_pilot.py`):** Windows UI Automation (UIA), live Chrome/Edge CDP browser control, CoreAudio volume (`pycaw`), dynamic Start Menu/UWP app discovery (`app_discovery.py`), and LSP/PTY integration.
* **Sequential GPU Relay Swarm:** Builder → Verifier → Auditor workers run sequentially on consumer GPUs (≤ 16 GB VRAM) to prevent OOM/driver crashes, scaling to parallel mode for cloud/high-VRAM setups.
* **6-Layer DoD Gate, Sim Lab & Self-Patcher:** Every generated workspace passes AST syntax, semantic layout parity, DOM event contracts, anti-placeholder checks, isolated Docker (`--network none`) tests, and Python AST security scanning (`security_scanner.py`). `self_patcher.py` locks safety modules read-only and auto-rolls back on healthcheck failure.
* **One-Command CI Gate:** Run `python backend/tests/run_ci_gate.py` to verify executive routing, memory isolation, HUD/voice, Sim Lab, Cognitive Core, Self-Patcher, and security scanners.

---

## ⚔️ How Unleash Compares

| Feature | Raw Ollama CLI | Cloud Coding IDEs | **Unleash-Agent Studio** |
| :--- | :---: | :---: | :---: |
| **Cost** | Free | \$20 – \$200+ / mo | **100% Free & Self-Hosted** |
| **Offline & Private** | ✅ Local | ❌ Cloud telemetry | **✅ 100% Offline Capable** |
| **Android Live Calling + Cam/Mic** | ❌ None | ❌ None | **✅ Full-Duplex WS + AEC + Intercom** |
| **Built-In Document/Photo Memory** | ❌ None | ⚠️ Cloud index | **✅ Vector-KV + WinOCR** |
| **OS Control & Live Telemetry** | ❌ None | ❌ None | **✅ Win32 UIA + CDP + `<20ms` Probes** |
| **Weight-Level Fine-Tuning** | ❌ None | ❌ Closed models | **✅ Kaggle Dual-T4 QLoRA Bridge** |
| **6 GB Laptop GPU Stability** | ⚠️ OOM prone | N/A (Cloud) | **✅ Sequential VRAM Relay + Idle GC** |

---

## 🚀 Quickstart

### Prerequisites
* Windows 10/11 *(Linux/macOS supported for core Studio)*
* Python 3.10+
* [Ollama](https://ollama.com/) (for local models)
* [Docker Desktop](https://www.docker.com/) *(optional, for isolated `--network none` sandboxes)*

### 1. One-Click Setup (Windows — Recommended)
```bash
git clone https://github.com/sanyam47/unleash-agent.git
cd unleash-agent
setup_windows.bat
```
`setup_windows.bat` automatically creates `venv\`, installs all Python dependencies + Playwright Chromium, copies `.env.example` → `.env`, checks/offers to install Ollama via `winget`, and offers to create the Desktop shortcut.

<details>
<summary><b>Manual / macOS / Linux Setup</b></summary>

```bash
python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
source venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```
</details>

### 2. Launch Silently on Windows (Recommended)
Double-click **`install_windows_shortcut.bat`** once (no admin required).
* **Double-click** the **Unleash Agent** Desktop icon — or **right-click** anywhere → **Open Unleash**.
* Boots cleanly on `http://127.0.0.1:8001` with the floating 3D Gyro Sphere HUD.
* Remove cleanly anytime with **`uninstall_windows_shortcut.bat`**.

### 3. Optional: Image Generation (VRAM-Aware Guide)
Unleash exposes one unified **`generate_image`** tool across every model tier (compact gets a minimal 2-field schema; balanced/frontier get full schema with optional `reference_images` for iterative editing). You choose the engine — Unleash never silently overrides it.

| Your Hardware | Recommended Setup | Speed & Cost |
| :--- | :--- | :--- |
| **No GPU / `< 4 GB` VRAM** | **Cloud API** — add a **Gemini** (Imagen) or **OpenAI** (`gpt-image-1`) key in Settings | **~2–5s/image**, 0 GB disk, BYOK |
| **4–8 GB VRAM** *(e.g. RTX 3050 6 GB)* | **ComfyUI Portable + `SD 1.5` (`DreamShaper 8`, ~2 GB)** | **~3–6s/image**, offline, \$0/mo |
| **12 GB+ VRAM** | **ComfyUI Portable + `SDXL-Turbo` (~6.9 GB)** or `FLUX` | Sharp 1–4 step renders, offline, \$0/mo |

> **Warning for low-end laptops:** Do **not** install local diffusion on CPU-only or `< 4 GB` VRAM machines — renders will take minutes or OOM. Use a Gemini/OpenAI API key instead.

One-command Windows installer (auto-detects your VRAM & warns before downloading):
```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_local_image_gen.ps1
```

### 4. Alternative Launchers
* **1-Click Script:** `start_studio.bat` (Windows) or `./start_studio.sh` (macOS/Linux).
* **Manual Terminal:**
  ```bash
  ollama serve
  python -m uvicorn backend.api.main:app --host 127.0.0.1 --port 8001
  ```

---

## 🔒 Security & Privacy

* **Private Mesh Only:** Designed for encrypted **Tailscale** (`100.64.0.0/10`) with zero port forwarding; optional **Tailscale-only** mode blocks even home Wi-Fi.
* **Strict 1-Device Hardware Lock:** Binds to your single phone's `ANDROID_ID` + 5-strike rate limiter (HTTP 429) + one-click **Revoke & Rotate**.
* **Header-Only Mobile Auth:** Native WebSocket (`/ws/call`, `/ws/intercom`, `/ws/laptop-mic`) and TTS downloads pass `X-Unleash-Token` in headers — never in URLs or logs.
* **Zero-Egress Sandboxes:** Test containers run with `--network none` and `--read-only` root filesystems, plus path-traversal guards blocking OS roots (`C:\Windows`, `/etc`, `/sys`).
* **Local-Only Observability:** Metrics (`call_metrics.jsonl`), audit logs (`security_audit.jsonl`), and crash reports stay strictly on your own PC — zero third-party cloud telemetry.

---

## 📚 Engineering Docs

We document real flaws, postmortems, and architecture decisions as we build:

* **[CHANGELOG.md](CHANGELOG.md)** — release-by-release history (`v2.0.0` → `v3.0.0`)
* **[docs/ENGINEERING_LOG.md](docs/ENGINEERING_LOG.md)** — real bugs, root causes, and how we solved them
* **[docs/RUNBOOK.md](docs/RUNBOOK.md)** — day-to-day operations, troubleshooting & recovery
* **[docs/adr/001-native-windows-and-dynamic-harness.md](docs/adr/001-native-windows-and-dynamic-harness.md)** — why we chose native Windows + a dynamic harness

---

## 📄 License & Commercial Rights

Unleash-Agent Studio is licensed under the **PolyForm Noncommercial License 1.0.0** with an available **Commercial Enterprise License**:

* **Community Non-Commercial Use (Free Forever):** Free for individuals, students, researchers, and hobbyists to study, run, and build on their personal machines.
* **Commercial Enterprise License:** Any commercial deployment, hosting as a paid SaaS/API, white-labeling, or enterprise internal deployment requires a written Commercial Enterprise License.
* **Author & Lead Architect:** Designed and engineered by **Sanyam** ([@sanyam47](https://github.com/sanyam47)).
* **Commercial Inquiries:** Contact [sanyam4747@gmail.com](mailto:sanyam4747@gmail.com).

See full terms in the [LICENSE](LICENSE) file.

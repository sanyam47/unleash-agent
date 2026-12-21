<div align="center">

<img src="frontend/assets/logo.svg" width="88" height="88" alt="Unleash-Agent Studio Logo" />

# ⚡ Unleash-Agent Studio

### Offline-First Voice OS Pilot, Vector-KV Neural Memory, Floating 3D HUD & Parameter-Adaptive AI Studio

**Empower compact `1.5B`, `8B`, and `14B` local models — or scale seamlessly to frontier models — with Vector-KV neural document/photo memory, real-time executive OS control, offline Silero VAD + Whisper voice, a floating 3D Gyro Sphere HUD, cloud QLoRA fine-tuning, and zero-crash sequential swarms on consumer GPUs.**

[![CI](https://github.com/sanyam47/unleash-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/sanyam47/unleash-agent/actions/workflows/ci.yml)
[![GitHub stars](https://img.shields.io/badge/GitHub-Stars%20Welcome-yellow?style=flat-square&logo=github)](https://github.com/sanyam47/unleash-agent)
[![Hardware](https://img.shields.io/badge/Hardware-Any%20GPU%20%7C%20RTX%203050%20(6GB)%20Safe-green?style=flat-square)](#)
[![Ollama Engine](https://img.shields.io/badge/Ollama-100%25%20Offline-black?style=flat-square&logo=ollama)](#)
[![Voice Engine](https://img.shields.io/badge/Piper%20TTS-Offline%20Neural-purple?style=flat-square)](#)
[![Docker Test Gate](https://img.shields.io/badge/Docker%20Sandbox---network%20none-blue?style=flat-square&logo=docker)](#)
[![Dual License](https://img.shields.io/badge/License-Dual%20(Community%20%7C%20Enterprise)-purple.svg?style=flat-square)](LICENSE)

<br/>

*Zero Cloud LLM Dependency • Vector-KV Neural Memory + WinOCR • Parameter-Adaptive Harness (`1.5B`–Frontier) • Floating 3D Gyro Sphere HUD • Silero VAD + Whisper • Cloud QLoRA Bridge*

</div>

---

## 🧭 How It Works — Daily App Flow

### Step 1: Launch Silently from Your Desktop (No Terminal Clutter)
Double-click the **`Unleash Agent`** shortcut on your Windows Desktop (installed once via `install_windows_shortcut.bat`), or right-click anywhere on your Desktop/Folder and select **Open Unleash**.
* Boots the local FastAPI engine cleanly in the background on `127.0.0.1:8001` (`launch_app_silent.py`).
* Summons the always-on-top **Floating 3D Gyro Sphere HUD** on your screen.

### Step 2: Control Voice, Gestures & Open Studio from the Floating HUD
| Floating 3D Gyro Sphere Menu | Dynamic Island HUD Mode |
| :---: | :---: |
| ![Floating 3D Gyro Sphere Right-Click Menu](docs/screenshots/sphere_menu.png) | ![Dynamic Island HUD Mode](docs/screenshots/dynamic_island.png) |

* **Left-Click Sphere / Island:** Toggle hands-free wake-word & voice microphone **ON / OFF** (glows emerald with a live voice-reactive pulse while listening, or animates white eyes in **Dynamic Island** mode).
* **Drag Anywhere:** Reposition the HUD anywhere on screen (position persists across restarts).
* **Right-Click HUD Menu:**
  * **Turn Mic ON / OFF:** Start or pause local Silero VAD + `faster-whisper` listening with hot-reloaded custom wake words.
  * **Switch HUD Mode (Gyro Sphere ↔ Dynamic Island):** Toggle between the 3D Gyro Sphere and the slim animated Dynamic Island pill.
  * **Hand Gesture Control:** Enable webcam-based cursor, click, drag, and zoom control (`gesture_pilot.py`).
  * **Open Unleash Studio:** Auto-ensures the backend is running and opens the full web Studio (`http://127.0.0.1:8001`) in your browser.
  * **Hide HUD (`Ctrl+Shift+Space`):** Dock/hide the HUD cleanly without stopping background agents or voice; press `Ctrl+Shift+Space` anytime to bring it back.
  * **Quit HUD Only / Quit Unleash App:** Close only the HUD widget, or shut down both the HUD and backend cleanly.

### Step 3: Build, Ask, & Fine-Tune Inside Unleash Studio

| Agent Studio & Vector-KV Memory | Model Forge (LLM Studio & Fine-Tuning) |
| :---: | :---: |
| ![Unleash Agent Studio Chat Arena](docs/screenshots/chat_arena.png) | ![Unleash Model Forge LLM Studio](docs/screenshots/llm_studio.png) |

* **Agent Studio:** Run local Ollama models (`1.5B`–`14B+`) or cloud bridges with **Vector-KV: ON/OFF** neural document & WinOCR photo memory, **Agentic: ON** tool/code execution, **Mount Repo** indexing, and live token/latency telemetry.
* **Model Forge (LLM Studio):** Harvest datasets from Hugging Face, Kaggle, or synthetic generation, run Cloud Dual-T4 QLoRA/DoRA fine-tunes, and bake GGUF personas directly into local Ollama.

---

## 💡 What is Unleash-Agent Studio?

Most AI tools on the market are superficial prompt wrappers around cloud APIs. If internet drops, they die; if tokens run out, they halt; and they have zero real access to your PC hardware or operating system.

**Unleash-Agent Studio** is a **local-first Autonomous AI Operating System and Training Platform**. It gives lightweight consumer hardware (like a 6GB RTX 3050 laptop) the capabilities of a high-end agentic cluster through intelligent orchestration, Vector-KV neural memory, weight-level persona baking, and deterministic OS hooks.

---

## 🏛️ Core Architecture & Frontier Pillars

```
                               ┌────────────────────────────────────────────────────────┐
                               │                 UNLEASH-AGENT STUDIO                   │
                               └──────────────────────────┬─────────────────────────────┘
                                                          │
   ┌──────────────────┬──────────────────┬────────────────┼──────────────────┬──────────────────┐
   ▼                  ▼                  ▼                ▼                  ▼                  ▼
┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│1. VECTOR-KV  │ │2. CHAT ARENA │ │3. LLM STUDIO │ │4. DYNAMIC    │ │5. DUPLEX     │ │6. 6-LAYER    │
│Neural Memory │ │Frontier ReAct│ │Cloud QLoRA/T4│ │SWARM RELAY   │ │VOICE & HUD   │ │DOD & SANDBOX │
│WinOCR & KG   │ │Win32 & LSP   │ │Ollama GGUF   │ │Zero-Crash 6GB│ │Silero+Piper  │ │Docker / AST  │
└──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘ └──────────────┘
```

### 1️⃣ Vector-KV Neural Memory & Offline WinOCR Scanner (`vector_kv_engine` & `memory_pilot.py`)
* **Any Local Model + Any File:** Toggle the **Vector-KV** pill in Chat Arena, pick any downloaded Ollama or HuggingFace model, and drop PDFs, docs, notes, or photos—no external vector DB or cloud embedding API required.
* **Dynamic Hardware Seeding & Ephemeral Isolation:** Auto-detects the host's real OS, CPU, and GPU specs at startup and filters out temporary test workspaces so personal/project memory stays clean and machine-accurate.
* **Offline WinOCR Photo/Doc Scanner:** Extracts text from screenshots, scanned PDFs, and photos locally via Windows OCR (`win_ocr.ps1`), with table-aware chunking, lazy paging, and batched ingest.
* **Knowledge Graph + Recall Vector Routing:** Combines entity matching and recall vectors (`0.80` margin gate) with tight-margin telemetry logging so personal/project entities resolve locally without unnecessary web hits.

### 2️⃣ Deliberative Frontier Agent, Closed OS Loop & Live CDP Pilot
* **Parameter-Adaptive Architecture (`adaptive_tier.py`):** Automatically detects the active model size (`COMPACT ≤4B`, `BALANCED 5B–15B`, `FRONTIER ≥16B / Cloud`) and dynamically scales context compaction (`4K` vs `32K`), few-shot hints, Dynamic App/Search Grounding, and JSON auto-repair, with automatic fallback across installed Ollama models.
* **Closed Multi-Step `See -> Act -> Verify` OS Loop (`unleash_executive.py` & `gui_pilot.py`):** Executes multi-step desktop workflows using Windows UI Automation (UIA) accessibility trees (with `≤4.0s` snapshot reuse) and visual verification after every action.
* **Live CDP Browser Attach (`browser_pilot.py`):** Attaches directly to a live Chromium/Edge Chrome DevTools Protocol (CDP) session for real-tab navigation, DOM inspection, and form automation.
* **Sub-20ms Telemetry & Ambient Watchdog:** Direct Win32 C-types hooks (`kernel32.GlobalMemoryStatusEx`, `nvidia-smi`) monitor RAM, VRAM, battery, and thermals in `<20ms`, with proactive cooldown-debounced advisories.
* **Dynamic Application Discovery (`app_discovery.py`):** Auto-indexes installed **Microsoft Store / UWP apps (`Get-StartApps`)**, **Start Menu `.lnk` shortcuts**, **Windows Registry (`App Paths`)**, and system `PATH` with fuzzy matching—zero static app lists.
* **LSP Diagnostics & Persistent PTY:** Integrates live language-server diagnostics (`lsp_client.py`) and sandboxed persistent shells (`pty_manager.py` with Docker air-gap / Windows AppContainer isolation).

### 3️⃣ Full-Duplex Offline Voice, Dynamic Island & Hand Gesture HUD
* **Offline Silero VAD + `faster-whisper` (`base`, INT8 CPU):** Pairs quick ambient noise calibration (`adjust_for_ambient_noise`) and clamped energy bounds (`165–360`) with Silero VAD (`threshold=0.45`) and `no_speech_prob < 0.65` gating before STT runs, plus customizable, hot-reloaded wake words (no hardcoded wake phrase required).
* **Sub-15ms Duplex Barge-In & Anti-Self-Echo Guard:** Hardware-level audio interrupt via Windows `winmm.dll` halts host speaker playback in `<15ms` on explicit stop/wake commands while ignoring speaker self-echo.
* **Floating 3D Gyro Sphere & Dynamic Island HUD (`unleash_desktop_hud.py`):** Per-pixel alpha Win32 desktop widget (`0` GDI leaks) toggled anytime with **`Ctrl+Shift+Space`**, supporting both the **3D Gyro Sphere** and **Dynamic Island** pill (`dynamic_island_renderer.py`), plus offline **Piper ONNX TTS** (`unleash-medium.onnx`) and **Hand Gesture Control** (`gesture_pilot.py`).

### 4️⃣ LLM Studio & Cloud QLoRA Bridge
* **Zero-Overheating Dual-Tier Architecture:** Heavy fine-tuning runs on free cloud GPUs (Kaggle Dual T4), protecting local laptop GPUs from thermal stress.
* **Weight-Level Persona Grounding:** Compiles fine-tuned LoRA adapters into quantized GGUFs (`Q4_K_M`) and bakes Modelfiles directly into local Ollama—creating true synaptic identity rather than fragile prompt wrappers.

### 5️⃣ Dynamic Hardware-Aware Swarm (Builder ➔ Verifier ➔ Auditor)
* **Sequential GPU Relay Mode:** On modest GPUs (`≤16GB` VRAM / RTX 3050 6GB), workers run in a synchronized relay, reusing resident weights with **zero display driver crashes and zero OOM errors**.
* **Parallel Cloud Mode:** Scales automatically to concurrent worker swarms when high-VRAM or cloud inference (Groq, OpenRouter) is active.

### 6️⃣ The 6-Layer Definition of Done (DoD) Gate, Simulation Lab & AST Security
No code is marked "complete" without passing deterministic automated verification:
1. **Layer 1: AST Syntax Gate** (`node -c`, Python `ast.parse`)
2. **Layer 2: Semantic Layout Parity** (intercepts hollow mockups)
3. **Layer 3: DOM Event Contract** (verifies bound interactive listeners)
4. **Layer 4: Anti-Placeholder Shield** (catches `// TODO` stubs and auto-repairs)
5. **Layer 5A & 5B: Isolated Docker (`--network none`) & Browser Gates**
6. **Layer 6: Python AST Security Scanner (`security_scanner.py`)** (audits generated workspaces for unsafe execution, path traversal, and secret leakage)

* **Autonomous Simulation Lab (`sim_lab.py` & `sim_lab.js`):** Runs multi-round self-improving code synthesis & verification loops in isolated workspaces, gating every round through `security_scanner.py`, saving the highest-scoring `best_checkpoint/`, and letting you open the generated workspace folder directly from the UI (`/api/daemon/sim-lab/open-folder`).
* **One-Command CI Gate (`backend/tests/run_ci_gate.py`):** Executes the full backend verification suite across executive routing, memory isolation, HUD/voice, Simulation Lab, Cognitive Core, Self-Patcher, and security scanners in a single command.

### 7️⃣ Cognitive Core (`Lab` Drawer), Sandboxed Self-Patching & QLoRA Evolution
* **Event/Idle-Triggered Cognitive Reflection (`cognitive_loop.py`):** Non-hardcoded `Perceive -> Reflect -> Act` loop using live active window, UIA accessibility elements, recent workspace files, open goals, Vector-KV memories, and strategy lessons. Wakes only on app switches or OS idle with automatic thermal, RAM, cooldown, and state-fingerprint guards.
* **Calm Monochrome Right-Side `Lab` Drawer (`cognitive_hud.js`):** Houses `Suggestions`, `Sim Lab`, `Patches`, and humanized `Activity` tabs beside your chat (with a subtle amber dot only when a suggestion is waiting). Background Awareness (`Quiet / Balanced / Active`) and Hand Gesture controls live cleanly in Settings.
* **Sandboxed Self-Patching Orchestrator (`self_patcher.py`):** Patches single modules inside an isolated workspace while locking safety modules (`security_scanner.py`, `self_patcher.py`, `sandbox.py`) and existing `backend/tests/` read-only. Enforces diff blast-radius limits, AST syntax + security scans, isolated regression `unittest`, real `run_ci_gate.py` baseline overlay, model escalation, and backup/auto-rollback on healthcheck failure.
* **Behavioral Lessons & QLoRA Trajectory Harvesting (`habit_miner.py` & `trajectories.jsonl`):** Records execution outcomes (`strategy_outcomes` in `unleash_habits.db`) plus verified self-patches, passed Simulation Lab runs, and semantically detected chat/voice user corrections — exported directly from **Model Forge (`Fine-Tuning Studio`)** as `self_improvement_sft.jsonl` for Kaggle Dual-T4 QLoRA fine-tuning.

---

## ⚔️ How Unleash-Agent Studio Compares

| Feature | Raw Ollama CLI | Proprietary Cloud (Cursor / Copilot) | **Unleash-Agent Studio** |
| :--- | :---: | :---: | :---: |
| **Cost** | Free | \$20 – \$200+ / mo | **100% Free & Self-Hosted** |
| **Privacy & Air-Gap** | ✅ Local | ❌ Cloud telemetry / logging | **✅ 100% Offline Capable** |
| **Zero-RAG Document/Photo Memory** | ❌ None | ⚠️ Cloud index / RAG only | **✅ Bundled Vector-KV + WinOCR** |
| **OS & Hardware Telemetry** | ❌ None | ❌ None | **✅ Sub-20ms Win32 C-Types** |
| **Hands-Free Duplex Voice** | ❌ None | ❌ Basic Web Speech | **✅ Sub-15ms Barge-in + Piper ONNX** |
| **Weight-Level Fine-Tuning** | ❌ None | ❌ Closed proprietary models | **✅ 1-Click Kaggle Dual T4 Bridge** |
| **6GB Laptop GPU Stability** | ⚠️ OOM crashes | N/A (Cloud hosted) | **✅ 0-Crash VRAM Relay Guard** |

---

## 🚀 Quickstart & Starting Unleash-Agent

### Prerequisites
* Windows 10/11, Linux, or macOS
* Python 3.10+
* [Ollama](https://ollama.com/) (for offline local models)
* [Docker Desktop](https://www.docker.com/) *(optional, for isolated backend container testing)*

### 1. Clone & Set Up Environment
```bash
git clone https://github.com/sanyam47/unleash-agent.git
cd unleash-agent

# Create virtual environment
python -m venv venv

# Windows:
venv\Scripts\activate
# Mac / Linux:
source venv/bin/activate

# Install dependencies & Playwright
pip install -r requirements.txt
playwright install chromium
```

### 2. Install Desktop Shortcut & Right-Click **"Open Unleash"** (Windows)
Want the exact 1-click desktop experience (silent background launch, no terminal clutter, `Ctrl+Shift+Space` Gyro Sphere HUD, plus right-click **"Open Unleash"** on your Desktop & folders)?

1. Double-click **`install_windows_shortcut.bat`** in the repo root (no admin rights required).
2. You now have two instant ways to start Unleash-Agent anytime:
   * **Right-click anywhere** on your Windows Desktop or inside any folder ➔ click **Open Unleash**
   * **Double-click** the **Unleash Agent** icon created on your Desktop
3. *(Optional)* Run **`uninstall_windows_shortcut.bat`** anytime to cleanly remove both.

### 3. Alternative Launchers (Terminal / macOS / Linux)

#### ⚡ 1-Click Script Launch
* **Windows:** Double-click `start_studio.bat` (or run `start_studio.bat` in cmd).
* **macOS / Linux:**
  ```bash
  chmod +x start_studio.sh
  ./start_studio.sh
  ```
*Automatically audits Ollama status, frees stale port `8001`, sets `PYTHONPATH`, and opens `http://localhost:8001` in your browser (`start_studio.bat` also arms the Windows Gyro Sphere HUD).*

#### Manual Launch (Terminal)
```bash
# Terminal 1: Start local Ollama daemon
ollama serve

# Terminal 2: Start Unleash-Agent Studio
python -m uvicorn backend.api.main:app --host 127.0.0.1 --port 8001
```
Open your browser at **`http://127.0.0.1:8001`**.

---

## 🔒 Security & Air-Gap Guarantee
* **Zero Egress in Sandboxes:** Test containers execute strictly with `--network none` and `--read-only` root filesystems.
* **Path Traversal Protection:** Built-in path validators block agents from accessing or modifying OS system roots (`C:\Windows`, `/etc`, `/sys`).
* **Hardware Thermals First:** Adaptive compute tiers enforce VRAM safety quotas to protect physical consumer hardware.

---

## 📄 License & Commercial Rights

Unleash-Agent Studio is licensed under the **PolyForm Noncommercial License 1.0.0** with an available **Commercial Enterprise License**:

* **Community Non-Commercial Use (Free Forever):** Free for individuals, students, researchers, and hobbyists to study, run, and build on their personal machines.
* **Commercial Enterprise License:** Any commercial deployment, hosting as a paid SaaS/API, white-labeling, or enterprise internal deployment requires a written Commercial Enterprise License.
* **Author & Lead Architect:** Designed and engineered by **Sanyam** ([@sanyam47](https://github.com/sanyam47)).
* **Commercial Inquiries:** Contact [sanyam4747@gmail.com](mailto:sanyam4747@gmail.com).

See full terms in the [LICENSE](LICENSE) file.

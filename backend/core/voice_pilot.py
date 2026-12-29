"""
Voice Pilot - Multi-Tier Voice & Speech Engine.

Enables:
1. Flexible synthesis modes:
   - "work": Low-latency Neural Mode (instant, responsive edge neural synthesis).
   - "cinema": Resonant Studio Mode (deep, high-dynamic-range acoustic profile).
   - Offline fallback: If internet is down or disabled, automatically uses native Windows SAPI.
2. Direct speaker playback via Windows native winmm.dll (mciSendStringW).
3. Speech-to-Text transcription via multi-modal AI / local Whisper.
4. Persistent configuration saved in backend/data/voice_profiles/voice_config.json.
"""

import os
import sys
import time
import json
import asyncio
import ctypes
import queue
import threading
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

# Paths (Absolute resolution to prevent C:\coding pollution)
BASE_DIR = Path(__file__).resolve().parent.parent
VOICE_DIR = BASE_DIR / "data" / "voice_profiles"
VOICE_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = VOICE_DIR / "voice_config.json"
AUDIO_CACHE_DIR = VOICE_DIR / "cache"
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Phase 7: Serialized Speech Queue (Ensures two Unleash voices never talk over each other)
_SPEECH_QUEUE = queue.Queue()
_SPEECH_WORKER_STARTED = False
_SPEECH_LOCK = threading.RLock()
_STOP_REQUESTED = threading.Event()
_IS_SPEAKING = False
_SPEECH_SESSION_LOCK = threading.Lock()
_SPEECH_SESSION: Dict[str, Any] = {"id": 0, "started_at": 0.0, "envelope": None}


def is_speaking() -> bool:
    """Returns True if Unleash is currently outputting audio via system speakers."""
    global _IS_SPEAKING
    return _IS_SPEAKING or not _SPEECH_QUEUE.empty()


def _extract_audio_envelope_async(audio_path: str, session_id: int):
    """Computes a lightweight 20 Hz RMS speech amplitude envelope asynchronously with zero playback delay."""
    def _worker():
        try:
            samples = None
            sr = 24000
            lower = audio_path.lower()
            if lower.endswith(".wav"):
                import wave
                import numpy as np
                with wave.open(audio_path, "rb") as wf:
                    sr = wf.getframerate() or 24000
                    n_channels = wf.getnchannels() or 1
                    sampwidth = wf.getsampwidth()
                    raw = wf.readframes(wf.getnframes())
                dtype = np.int16 if sampwidth == 2 else (np.int32 if sampwidth == 4 else np.uint8)
                arr = np.frombuffer(raw, dtype=dtype).astype(np.float32)
                if sampwidth == 1:
                    arr = (arr - 128.0) / 128.0
                else:
                    arr = arr / float(1 << (8 * sampwidth - 1))
                if n_channels > 1 and len(arr) >= n_channels:
                    arr = arr.reshape(-1, n_channels).mean(axis=1)
                samples = arr
            else:
                import numpy as np
                import soundfile as sf
                arr, sr = sf.read(audio_path, dtype="float32")
                if arr.ndim > 1:
                    arr = arr.mean(axis=1)
                samples = arr

            if samples is not None and len(samples) > 0:
                import numpy as np
                hop = max(1, int(sr / 20))  # 20 Hz = 50ms buckets
                usable = (len(samples) // hop) * hop
                if usable > 0:
                    frames = samples[:usable].reshape(-1, hop)
                    rms = np.sqrt(np.mean(frames * frames, axis=1))
                    peak = float(np.percentile(rms, 95)) if len(rms) > 4 else float(np.max(rms))
                    scale = max(peak, 1e-4)
                    norm = np.clip(rms / scale, 0.0, 1.0).tolist()
                    with _SPEECH_SESSION_LOCK:
                        if _SPEECH_SESSION["id"] == session_id:
                            _SPEECH_SESSION["envelope"] = norm
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _begin_speech_session(audio_path: Optional[str] = None) -> int:
    """Marks the start of an active speech utterance and schedules optional amplitude extraction."""
    with _SPEECH_SESSION_LOCK:
        sid = _SPEECH_SESSION["id"] + 1
        _SPEECH_SESSION["id"] = sid
        _SPEECH_SESSION["started_at"] = time.monotonic()
        _SPEECH_SESSION["envelope"] = None
    if audio_path and os.path.exists(audio_path):
        _extract_audio_envelope_async(audio_path, sid)
    return sid


def _end_speech_session():
    with _SPEECH_SESSION_LOCK:
        _SPEECH_SESSION["id"] += 1
        _SPEECH_SESSION["envelope"] = None


def get_speech_energy() -> float:
    """Returns normalized real-time speaker energy [0.0..1.0] for reactive UI animations."""
    if not is_speaking():
        return 0.0
    import math
    with _SPEECH_SESSION_LOCK:
        started_at = float(_SPEECH_SESSION.get("started_at", 0.0) or 0.0)
        envelope = _SPEECH_SESSION.get("envelope")
    t = max(0.0, time.monotonic() - started_at)
    if envelope:
        idx = min(len(envelope) - 1, int(t * 20.0))
        val = float(envelope[idx])
        return round(min(1.0, max(0.08, val)), 3)
    # Prosody fallback before envelope decode completes (or for non-file utterances)
    cadence = abs(math.sin(t * 11.5) * math.cos(t * 5.3))
    return round(min(1.0, 0.30 + 0.62 * cadence), 3)


def _speech_queue_worker():
    """Background worker that serializes voice utterances politely without overlapping audio."""
    global _IS_SPEAKING
    winmm = ctypes.windll.winmm
    while True:
        try:
            item = _SPEECH_QUEUE.get()
            if item is None:
                break
            if _STOP_REQUESTED.is_set():
                _SPEECH_QUEUE.task_done()
                continue

            _IS_SPEAKING = True
            audio_path = item.get("audio_path")
            if audio_path and os.path.exists(audio_path):
                abs_path = os.path.abspath(audio_path)
                _begin_speech_session(abs_path)
                alias = f"unleash_{int(time.time() * 1000)}"
                file_type = "mpegvideo" if abs_path.lower().endswith(".mp3") else "waveaudio"
                winmm.mciSendStringW(f'open "{abs_path}" type {file_type} alias {alias}', None, 0, None)
                # Play with 'wait' so it completes before starting the next queued audio
                winmm.mciSendStringW(f"play {alias} wait", None, 0, None)
                winmm.mciSendStringW(f"close {alias}", None, 0, None)
                time.sleep(0.12)  # Natural conversational spacing
            _SPEECH_QUEUE.task_done()
            if _SPEECH_QUEUE.empty():
                _IS_SPEAKING = False
                _end_speech_session()
        except Exception as e:
            _IS_SPEAKING = False
            _end_speech_session()
            print(f"[Voice Pilot] Queue playback notice: {e}")


def _ensure_speech_worker():
    global _SPEECH_WORKER_STARTED
    with _SPEECH_LOCK:
        if not _SPEECH_WORKER_STARTED:
            t = threading.Thread(target=_speech_queue_worker, daemon=True)
            t.start()
            _SPEECH_WORKER_STARTED = True

VOICES_DIR = VOICE_DIR.parent / "voices"
VOICES_DIR.mkdir(parents=True, exist_ok=True)

AVAILABLE_INTERNET_VOICES = [
    {"id": "en-US-GuyNeural", "name": "🇺🇸 US English - Male (Guy Neural) — Recommended Default", "gender": "male", "lang": "en-US"},
    {"id": "en-US-JennyNeural", "name": "🇺🇸 US English - Female (Jenny Neural)", "gender": "female", "lang": "en-US"},
    {"id": "en-GB-RyanNeural", "name": "🇬🇧 British English - Male (Ryan Neural)", "gender": "male", "lang": "en-GB"},
    {"id": "en-IE-EmilyNeural", "name": "🇮🇪 Irish English - Female (Emily Neural)", "gender": "female", "lang": "en-IE"},
    {"id": "en-AU-WilliamNeural", "name": "🇦🇺 Australian English - Male (William Neural)", "gender": "male", "lang": "en-AU"},
    {"id": "en-US-BrianNeural", "name": "🇺🇸 US English - Authoritative Male (Brian Neural)", "gender": "male", "lang": "en-US"},
    {"id": "en-IN-PrabhatNeural", "name": "🇮🇳 Indian English - Male (Prabhat Neural)", "gender": "male", "lang": "en-IN"},
    {"id": "none", "name": "🚫 None / Null (Pure Offline Mode — No Internet Audio)", "gender": "none", "lang": "offline"}
]

AVAILABLE_FALLBACK_VOICES = [
    {"id": "default", "name": "💻 Windows Default Local System Voice"},
    {"id": "male", "name": "💻 Windows SAPI Male (Microsoft David)"},
    {"id": "female", "name": "💻 Windows SAPI Female (Microsoft Zira)"},
    {"id": "none", "name": "🚫 None (Silent when offline / network drops)"}
]

DEFAULT_CONFIG = {
    "mode": "work",  # "work" (fast) or "cinema" (authoritative profile)
    "work_voice": "en-US-GuyNeural",
    "work_pitch": "-0Hz",
    "work_rate": "+0%",
    "cinema_voice": "en-US-BrianNeural",
    "cinema_pitch": "-3Hz",
    "cinema_rate": "-2%",
    "default_internet_voice": "en-US-GuyNeural",
    "default_fallback_voice": "default",
    "stt_model": "auto",
    "auto_speak_replies": True,
    "wake_word_enabled": False,
    "wake_words": ["assistant", "hey assistant"],
    "wake_sound": True,
    "auto_submit_speech": True
}


def get_installed_sapi_voices() -> List[Dict[str, str]]:
    """Scans and returns all offline Windows SAPI voices installed on this PC."""
    try:
        import win32com.client
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        voices = speaker.GetVoices()
        res = []
        for i in range(voices.Count):
            desc = voices.Item(i).GetDescription()
            res.append({"id": f"sapi_{i}", "name": desc, "description": desc})
        return res
    except Exception:
        return []


def get_custom_local_voices() -> List[Dict[str, str]]:
    """Scans backend/data/voices/ for any downloaded .onnx or custom voice model files."""
    custom = []
    if VOICES_DIR.exists():
        for f in VOICES_DIR.glob("*.*"):
            if f.suffix.lower() in (".onnx", ".bin", ".pt", ".wav", ".mp3") and not f.name.startswith("README"):
                custom.append({
                    "id": f.name,
                    "name": f"📁 Local Model: {f.name}",
                    "path": str(f.resolve())
                })
    return custom


def get_model_voice_profile(model_name: Optional[str] = None) -> Tuple[str, str]:
    """
    Resolves the internet voice and fallback voice for a given model:
    1. If model has a baked persona config in backend/data/personas/<model>/persona_config.json, use it.
    2. If model name suggests Unleash/cyber-specialist, default to Ryan British.
    3. Otherwise, use global default_internet_voice and default_fallback_voice.
    """
    cfg = load_voice_config()
    def_internet = cfg.get("default_internet_voice", "en-US-GuyNeural")
    def_fallback = cfg.get("default_fallback_voice", "default")

    if not model_name:
        return def_internet, def_fallback

    clean_model = model_name.lower().split(":")[0].strip()

    # Check baked personas directory
    personas_dir = BASE_DIR / "data" / "personas"
    if personas_dir.exists():
        # Try direct or normalized directory
        for p_dir in personas_dir.iterdir():
            if p_dir.is_dir() and (p_dir.name.lower() == clean_model or clean_model.startswith(p_dir.name.lower())):
                p_cfg_file = p_dir / "persona_config.json"
                if p_cfg_file.exists():
                    try:
                        p_data = json.loads(p_cfg_file.read_text(encoding="utf-8"))
                        i_v = p_data.get("internet_voice")
                        f_v = p_data.get("fallback_voice")
                        return (i_v if i_v is not None else def_internet), (f_v or def_fallback)
                    except Exception:
                        pass

    return def_internet, def_fallback


def load_voice_config() -> Dict[str, Any]:
    """Loads voice configuration or creates default."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {**DEFAULT_CONFIG, **data}
        except Exception:
            pass
    save_voice_config(DEFAULT_CONFIG)
    return DEFAULT_CONFIG.copy()


def get_voice_config() -> Dict[str, Any]:
    """Alias for load_voice_config to support backwards compatibility."""
    return load_voice_config()


def get_assistant_name() -> str:
    """Single source of truth for the assistant's display/persona name.

    Resolution order:
    1. Explicit ``assistant_name`` in voice_config.json (when non-empty).
    2. First non-empty entry in ``wake_words`` (capitalized, e.g. ``"Jarvis"``).
    3. ``"Unleash"`` default.
    """
    cfg = load_voice_config()
    explicit = str(cfg.get("assistant_name") or "").strip()
    if explicit:
        return explicit
    wake_words = cfg.get("wake_words")
    if isinstance(wake_words, list):
        for w in wake_words:
            cleaned = str(w or "").strip()
            if cleaned:
                return cleaned.capitalize()
    return "Unleash"


def save_voice_config(config: Dict[str, Any]):
    """Saves voice configuration to disk."""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except Exception as e:
        print(f"[Voice Pilot] Failed to save config: {e}")


def update_voice_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Updates arbitrary voice and wake word configuration settings."""
    cfg = load_voice_config()
    safe_updates = {k: v for k, v in (updates or {}).items() if k not in ("stt_api_key", "clear_stt_api_key", "stt_api_provider")}
    cfg.update(safe_updates)
    save_voice_config(cfg)
    return cfg


STT_LOCAL_SIZES = ("auto", "tiny", "base", "small", "medium")
STT_CLOUD_PROVIDERS = ("groq", "openai", "deepgram")


def parse_stt_model_choice(stt_model: Optional[str]) -> Tuple[str, Optional[str], str]:
    """
    Parses an STT selection into (mode, provider, model_id).
    Examples:
      'auto' -> ('local', None, 'auto')
      'local:small' / 'small' -> ('local', None, 'small')
      'cloud:groq:whisper-large-v3-turbo' -> ('cloud', 'groq', 'whisper-large-v3-turbo')
    """
    raw = str(stt_model or "auto").strip()
    if not raw:
        return "local", None, "auto"
    low = raw.lower()
    if low.startswith("cloud:"):
        parts = raw.split(":", 2)
        provider = parts[1].strip().lower() if len(parts) >= 2 else ""
        model_id = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else (
            "whisper-large-v3-turbo" if provider == "groq"
            else "whisper-1" if provider == "openai"
            else "nova-2" if provider == "deepgram"
            else ""
        )
        if provider in STT_CLOUD_PROVIDERS:
            return "cloud", provider, model_id
        return "local", None, "auto"
    size = low[len("local:"):].strip() if low.startswith("local:") else low
    if size in STT_LOCAL_SIZES:
        return "local", None, size
    return "local", None, "auto"


def save_stt_api_key(provider: str, api_key: Optional[str]) -> Dict[str, Any]:
    """Encrypts or clears a Cloud STT provider API key inside CredentialVault."""
    clean_p = str(provider or "").strip().lower()
    if clean_p not in STT_CLOUD_PROVIDERS:
        return {"status": "error", "error": f"Unsupported STT provider '{provider}'."}
    from backend.core.credential_vault import store_secret, delete_secret
    vault_key = f"stt_{clean_p}"
    clean_val = str(api_key or "").strip()
    if not clean_val:
        delete_secret(vault_key)
        return {"status": "success", "provider": clean_p, "configured": False}
    store_secret(vault_key, clean_val)
    return {"status": "success", "provider": clean_p, "configured": True}


def get_stt_api_key(provider: str) -> Optional[str]:
    """Retrieves encrypted STT key, falling back to shared Cloud LLM key for groq/openai."""
    clean_p = str(provider or "").strip().lower()
    if clean_p not in STT_CLOUD_PROVIDERS:
        return None
    from backend.core.credential_vault import get_secret
    key = get_secret(f"stt_{clean_p}")
    if key:
        return key
    if clean_p in ("groq", "openai"):
        return get_secret(clean_p)
    return None


def get_stt_status() -> Dict[str, Any]:
    """Returns safe STT configuration & encrypted-key availability (never returns raw keys)."""
    cfg = load_voice_config()
    stt_model = str(cfg.get("stt_model") or "auto").strip() or "auto"
    mode, provider, model_id = parse_stt_model_choice(stt_model)
    keys_configured = {p: bool(get_stt_api_key(p)) for p in STT_CLOUD_PROVIDERS}
    return {
        "stt_model": stt_model,
        "mode": mode,
        "provider": provider,
        "model_id": model_id,
        "keys_configured": keys_configured,
    }


def transcribe_with_cloud_stt_bytes(
    audio_bytes: bytes,
    provider: str,
    model_id: str,
    filename: str = "audio.wav",
    mime_type: str = "audio/wav",
) -> Optional[str]:
    """Transcribed speech via BYOK Cloud STT (Groq, OpenAI, or Deepgram)."""
    if not audio_bytes or len(audio_bytes) < 100:
        return None
    try:
        from backend.core.privacy_mode import is_air_gapped
        if is_air_gapped():
            return None
    except Exception:
        pass

    clean_p = str(provider or "").strip().lower()
    api_key = get_stt_api_key(clean_p)
    if not api_key:
        return None

    try:
        import httpx
        if clean_p in ("groq", "openai"):
            url = (
                "https://api.groq.com/openai/v1/audio/transcriptions"
                if clean_p == "groq"
                else "https://api.openai.com/v1/audio/transcriptions"
            )
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (filename, audio_bytes, mime_type)},
                data={"model": model_id, "language": "en"},
                timeout=15.0,
            )
            if resp.status_code == 200:
                txt = str(resp.json().get("text") or "").strip()
                return txt or None
        elif clean_p == "deepgram":
            resp = httpx.post(
                f"https://api.deepgram.com/v1/listen?model={model_id}&smart_format=true&language=en",
                headers={
                    "Authorization": f"Token {api_key}",
                    "Content-Type": mime_type or "audio/wav",
                },
                content=audio_bytes,
                timeout=15.0,
            )
            if resp.status_code == 200:
                alts = (
                    resp.json()
                    .get("results", {})
                    .get("channels", [{}])[0]
                    .get("alternatives", [{}])
                )
                if alts:
                    txt = str(alts[0].get("transcript") or "").strip()
                    return txt or None
    except Exception as e:
        print(f"[Voice Pilot] Cloud STT ({clean_p}) error: {e}")
    return None


def get_voice_mode() -> str:
    """Returns the current voice mode ('work' or 'cinema')."""
    return load_voice_config().get("mode", "work")


def set_voice_mode(mode: str) -> Dict[str, Any]:
    """Switches between 'work' and 'cinema' mode."""
    clean_mode = str(mode).strip().lower()
    if clean_mode not in ("work", "cinema"):
        if any(w in clean_mode for w in ("movie", "bettany", "film")):
            clean_mode = "cinema"
        else:
            clean_mode = "work"

    cfg = load_voice_config()
    cfg["mode"] = clean_mode
    save_voice_config(cfg)

    desc = "⚡ Low-Latency Mode (Fast Neural)" if clean_mode == "work" else "🎬 Resonant Studio Mode (Deep Dynamic Range)"
    return {
        "success": True,
        "mode": clean_mode,
        "description": desc,
        "message": f"Voice mode set to {desc}"
    }


def _synthesize_edge_tts_sync(text: str, voice: str, pitch: str = "+0Hz", rate: str = "+0%", output_file: str = "", timeout_sec: float = 2.5) -> bool:
    """Synthesizes speech using edge-tts synchronously with network timeout."""
    try:
        import edge_tts

        async def _run():
            comm = edge_tts.Communicate(text, voice, pitch=pitch, rate=rate)
            await asyncio.wait_for(comm.save(output_file), timeout=timeout_sec)

        try:
            asyncio.get_running_loop()
            loop_running = True
        except RuntimeError:
            loop_running = False

        if loop_running:
            err_box: List[BaseException] = []

            def _thread_runner() -> None:
                try:
                    asyncio.run(_run())
                except BaseException as exc:
                    err_box.append(exc)

            t = threading.Thread(target=_thread_runner, daemon=True)
            t.start()
            t.join(timeout=timeout_sec + 1.5)
            if t.is_alive():
                raise TimeoutError(f"edge-tts thread timed out after {timeout_sec + 1.5}s")
            if err_box:
                raise err_box[0]
        else:
            asyncio.run(_run())
        return os.path.exists(output_file) and os.path.getsize(output_file) > 100
    except Exception as e:
        print(f"[Voice Pilot] edge-tts error (or timeout): {e}")
        return False


def _synthesize_sapi_fallback(text: str, output_wav: str, voice_hint: str = "default") -> bool:
    """Offline fallback: Windows SAPI5 supporting male, female, default, or none."""
    hint = str(voice_hint or "default").strip().lower()
    if hint in ("none", "null", "false"):
        return False

    try:
        import win32com.client
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        voices = speaker.GetVoices()
        chosen = None

        if hint == "female":
            for i in range(voices.Count):
                desc = voices.Item(i).GetDescription()
                if any(f in desc for f in ("Zira", "Hazel", "Female", "Eva")):
                    chosen = voices.Item(i)
                    break
        elif hint in ("male", "work", "cinema"):
            for i in range(voices.Count):
                desc = voices.Item(i).GetDescription()
                if any(m in desc for m in ("David", "George", "Mark", "Male", "Guy")):
                    chosen = voices.Item(i)
                    break

        if chosen:
            speaker.Voice = chosen

        # Save to WAV file
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Open(output_wav, 3, False)  # 3 = SSFMCreateForWrite
        speaker.AudioOutputStream = stream
        speaker.Speak(text)
        stream.Close()
        return os.path.exists(output_wav) and os.path.getsize(output_wav) > 100
    except Exception as e:
        print(f"[Voice Pilot] SAPI fallback error: {e}")
        return False


def clean_phonetics_for_speech(text: str) -> str:
    """
    Normalizes technical terms and punctuation for natural British TTS delivery:
    - Replaces 'RAM' / 'R.A.M.' with 'ram' so TTS doesn't spell it out as letters 'R - A - M'.
    - Replaces underscores in identifiers (e.g. language_server -> language server, python_language -> python language)
      so TTS never reads out the literal word 'underscore'.
    - Cleans markdown symbols and bullet points.
    """
    import re
    s = str(text or "").strip()
    if not s:
        return ""
    # 1. RAM pronunciation: 'ram' instead of 'R.A.M.' or spelled out
    s = re.sub(r'\bR\.?\s*A\.?\s*M\.?', 'ram', s)
    # 2. Underscores in process/code names (language_server -> language server)
    s = re.sub(r'([a-zA-Z0-9])_([a-zA-Z0-9])', r'\1 \2', s)
    # 3. Strip code blocks and markdown markers
    s = re.sub(r'```[\s\S]*?```', '', s)
    s = re.sub(r'[*#`_~]', '', s)
    # 4. Clean extra spaces
    s = re.sub(r'\s+', ' ', s).strip()
    return s


_PIPER_VOICE_CACHE: Dict[str, Any] = {}


def _discover_local_piper_model() -> Optional[str]:
    """Dynamically discovers the first available .onnx voice model in VOICES_DIR."""
    try:
        if VOICES_DIR.exists():
            for p in sorted(VOICES_DIR.glob("*.onnx")):
                if p.is_file() and p.stat().st_size > 1000:
                    return p.name
    except Exception:
        pass
    return None


def _get_cached_piper_voice(model_filename: Optional[str] = None):
    """Loads and caches the local Piper ONNX voice instance (thread-safe best-effort)."""
    import piper

    chosen_name = model_filename or _discover_local_piper_model() or ""
    if not chosen_name:
        return None
    model_candidates = [
        VOICES_DIR / chosen_name,
        Path.home() / "Downloads" / chosen_name
    ]
    target_model = None
    for cand in model_candidates:
        if cand.exists():
            target_model = cand
            break
    if not target_model:
        return None
    cache_key = str(target_model.resolve())
    voice = _PIPER_VOICE_CACHE.get(cache_key)
    if voice is None:
        config_path = str(target_model) + ".json"
        if not os.path.exists(config_path):
            config_path = str(target_model.with_suffix(".onnx.json"))
        voice = piper.PiperVoice.load(
            str(target_model),
            config_path=config_path if os.path.exists(config_path) else None,
        )
        _PIPER_VOICE_CACHE[cache_key] = voice
    return voice


def prewarm_piper_voice(model_filename: Optional[str] = None) -> bool:
    """Pre-loads the local Piper ONNX model into memory so the first voice turn is instant."""
    try:
        voice = _get_cached_piper_voice(model_filename)
        if voice is None:
            return False
        import io
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav("ok", wf)
        return len(buf.getvalue()) > 128
    except Exception:
        return False


def synthesize_piper_wav_bytes(text: str, model_filename: Optional[str] = None) -> bytes:
    """Synthesizes speech directly to in-memory WAV bytes (zero temp-file disk I/O)."""
    try:
        import io
        import wave

        voice = _get_cached_piper_voice(model_filename)
        if voice is None:
            return b""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf)
        data = buf.getvalue()
        return data if len(data) > 128 else b""
    except Exception as e:
        print(f"[Voice Pilot] Piper RAM synthesis exception: {e}")
        return b""


def synthesize_with_piper(text: str, output_path: str, model_filename: Optional[str] = None) -> bool:
    """Synthesizes speech using cached local Piper ONNX model without external binaries."""
    try:
        wav_bytes = synthesize_piper_wav_bytes(text, model_filename=model_filename)
        if not wav_bytes:
            return False
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(wav_bytes)
        return os.path.exists(output_path) and os.path.getsize(output_path) > 100
    except Exception as e:
        print(f"[Voice Pilot] Piper ONNX synthesis exception: {e}")
        return False


def synthesize_speech(
    text: str,
    mode: Optional[str] = None,
    voice: Optional[str] = None,
    fallback_voice: Optional[str] = None,
    model: Optional[str] = None
) -> Dict[str, Any]:
    """
    Synthesizes speech for the given text.
    Handles 'work' (instant) and 'cinema' (movie clone profile) with smart fallback and persistent MD5 cache.
    Supports per-model custom voice bindings and pure offline mode (voice='none').
    """
    clean_text = clean_phonetics_for_speech(text)
    if not clean_text:
        return {"success": False, "error": "No text provided to synthesize."}

    cfg = load_voice_config()
    active_mode = (mode or cfg.get("mode", "work")).lower().strip()
    if active_mode not in ("work", "cinema"):
        active_mode = "work"

    # Resolve target voice and fallback:
    # 1. Explicit arguments
    # 2. Per-model persona profile (if model provided)
    # 3. Global config defaults
    model_internet_v, model_fallback_v = get_model_voice_profile(model)
    target_voice = voice if voice is not None else model_internet_v
    target_fallback = fallback_voice if fallback_voice is not None else model_fallback_v

    import hashlib
    cache_key = hashlib.md5(f"{clean_text}_{active_mode}_{target_voice}_{target_fallback}".encode("utf-8")).hexdigest()
    out_mp3 = str(AUDIO_CACHE_DIR / f"speech_{cache_key}.mp3")
    out_wav = str(AUDIO_CACHE_DIR / f"speech_{cache_key}.wav")

    # Instant hit on previously cached speech
    if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 100:
        return {
            "success": True,
            "audio_path": out_mp3,
            "mode": active_mode,
            "voice": target_voice,
            "cached": True,
            "format": "mp3"
        }
    if os.path.exists(out_wav) and os.path.getsize(out_wav) > 100:
        return {
            "success": True,
            "audio_path": out_wav,
            "mode": active_mode,
            "voice": f"Windows SAPI ({target_fallback})",
            "cached": True,
            "format": "wav"
        }

    # Case 0: Local-first Piper ONNX only if explicitly requested (.onnx voice) or UNLEASH_PREFER_LOCAL_TTS=1
    prefer_local_tts = os.environ.get("UNLEASH_PREFER_LOCAL_TTS", "0").strip().lower() in ("1", "true", "yes")
    local_onnx = _discover_local_piper_model() if prefer_local_tts else None
    if (target_voice and str(target_voice).endswith(".onnx")) or local_onnx:
        chosen_onnx = str(target_voice) if (target_voice and str(target_voice).endswith(".onnx")) else local_onnx
        piper_ok = synthesize_with_piper(clean_text, out_wav, model_filename=chosen_onnx)
        if piper_ok:
            return {
                "success": True,
                "audio_path": out_wav,
                "mode": active_mode,
                "voice": f"Piper ONNX ({chosen_onnx})",
                "format": "wav",
                "offline": True
            }

    # Case 1: Internet voice is explicitly None / Null / Offline-only or Fallback is Piper ONNX
    if str(target_voice).lower() in ("none", "null", "offline", "") or "unleash-medium" in str(target_fallback):
        if str(target_fallback).endswith(".onnx") or "unleash-medium" in str(target_fallback):
            piper_ok = synthesize_with_piper(clean_text, out_wav, model_filename=str(target_fallback))
            if piper_ok:
                return {
                    "success": True,
                    "audio_path": out_wav,
                    "mode": active_mode,
                    "voice": f"Piper ONNX Offline ({target_fallback})",
                    "format": "wav",
                    "offline": True
                }

        if str(target_fallback).lower() in ("none", "null"):
            return {"success": False, "error": "Both internet voice and offline fallback are disabled."}
        sapi_ok = _synthesize_sapi_fallback(clean_text, out_wav, voice_hint=target_fallback)
        if sapi_ok:
            return {
                "success": True,
                "audio_path": out_wav,
                "mode": active_mode,
                "voice": f"Windows SAPI Offline ({target_fallback})",
                "format": "wav",
                "offline": True
            }
        return {"success": False, "error": "Offline SAPI speech synthesis failed."}

    # Case 2: Neural Internet Voice with Offline Fallback
    pitch = cfg.get(f"{active_mode}_pitch", "-2Hz" if active_mode == "work" else "-5Hz")
    rate = cfg.get(f"{active_mode}_rate", "+0%" if active_mode == "work" else "-2%")
    success = _synthesize_edge_tts_sync(clean_text, target_voice, pitch=pitch, rate=rate, output_file=out_mp3)

    if not success:
        # Fallback 1: Local cached Piper ONNX (if available) before robotic SAPI
        fallback_onnx = _discover_local_piper_model()
        if fallback_onnx and str(target_fallback).lower() not in ("none", "null"):
            if synthesize_with_piper(clean_text, out_wav, model_filename=fallback_onnx):
                return {
                    "success": True,
                    "audio_path": out_wav,
                    "mode": active_mode,
                    "voice": f"Piper ONNX Offline ({fallback_onnx})",
                    "format": "wav",
                    "offline": True,
                }
        # Fallback 2: local offline Windows SAPI
        if str(target_fallback).lower() not in ("none", "null"):
            print(f"[Voice Pilot] Neural stream failed, falling back to SAPI ({target_fallback})...")
            sapi_ok = _synthesize_sapi_fallback(clean_text, out_wav, voice_hint=target_fallback)
            if sapi_ok:
                return {
                    "success": True,
                    "audio_path": out_wav,
                    "mode": active_mode,
                    "voice": f"Windows SAPI Fallback ({target_fallback})",
                    "fallback": True,
                    "format": "wav"
                }

    if success:
        return {
            "success": True,
            "audio_path": out_mp3,
            "mode": active_mode,
            "voice": target_voice,
            "fallback": False,
            "format": "mp3"
        }

    return {"success": False, "error": "Speech synthesis failed across both cloud neural and local offline engines."}


def play_audio_file(audio_path: str, serialize: bool = True) -> Dict[str, Any]:
    """Plays an audio file directly through the system speakers with serial queue support."""
    global _IS_SPEAKING
    if not os.path.exists(audio_path):
        return {"success": False, "error": f"Audio file not found: {audio_path}"}

    abs_path = os.path.abspath(audio_path)
    if serialize:
        _IS_SPEAKING = True
        _ensure_speech_worker()
        _SPEECH_QUEUE.put({"audio_path": abs_path})
        return {
            "success": True,
            "audio_path": abs_path,
            "message": f"Queued audio via serialized speaker queue ({os.path.basename(abs_path)})"
        }

    alias = f"unleash_{int(time.time() * 1000)}"
    winmm = ctypes.windll.winmm
    file_type = "mpegvideo" if abs_path.lower().endswith(".mp3") else "waveaudio"
    res_open = winmm.mciSendStringW(f'open "{abs_path}" type {file_type} alias {alias}', None, 0, None)
    if res_open != 0:
        return {"success": False, "error": f"Failed to open audio: winmm code {res_open}"}

    _begin_speech_session(abs_path)
    _IS_SPEAKING = True
    res_play = winmm.mciSendStringW(f"play {alias}", None, 0, None)
    return {
        "success": res_play == 0,
        "audio_path": abs_path,
        "message": f"Playing audio via system speakers ({os.path.basename(abs_path)})"
    }


def split_sentences_for_pipeline(text: str) -> list:
    """Splits response text into natural conversational sentence chunks for progressive voice streaming."""
    import re
    clean = re.sub(r'```[\s\S]*?```', ' [code omitted] ', text or '')
    clean = re.sub(r'[*_#`]', '', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()
    parts = re.split(r'(?<=[.!?])\s+', clean)
    sentences = [p.strip() for p in parts if len(p.strip()) > 2]
    return sentences if sentences else [clean] if clean else []


_LAST_CUTOFF_MS: float = 0.0


def get_duplex_state() -> Dict[str, Any]:
    """Returns real-time duplex voice playback & barge-in readiness state."""
    return {
        "is_speaking": is_speaking(),
        "speech_energy": get_speech_energy(),
        "last_cutoff_ms": _LAST_CUTOFF_MS,
        "barge_in_ready": True,
    }


def stop_speaking() -> float:
    """Immediately stops all active audio playback and flushes the queue (Duplex Barge-in)."""
    global _IS_SPEAKING, _LAST_CUTOFF_MS
    t0 = time.perf_counter()
    _STOP_REQUESTED.set()
    _IS_SPEAKING = False
    _end_speech_session()
    if os.name == "nt":
        try:
            winmm = ctypes.windll.winmm
            winmm.mciSendStringW("close all", None, 0, None)
        except Exception:
            pass
    with _SPEECH_LOCK:
        while not _SPEECH_QUEUE.empty():
            try:
                _SPEECH_QUEUE.get_nowait()
                _SPEECH_QUEUE.task_done()
            except Exception:
                break
    threading.Timer(0.3, _STOP_REQUESTED.clear).start()
    cutoff_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    _LAST_CUTOFF_MS = cutoff_ms
    return cutoff_ms


def speak_pipelined_async(
    text: str,
    mode: Optional[str] = None,
    voice: Optional[str] = None,
    fallback_voice: Optional[str] = None,
    model: Optional[str] = None
):
    """
    Seamless full-utterance voice synthesis with fast fallback:
    Generates single unified audio track and queues for playback.
    """
    global _IS_SPEAKING
    clean_text = str(text or "").strip()
    if not clean_text:
        return

    _IS_SPEAKING = True

    def _worker():
        global _IS_SPEAKING
        try:
            res = synthesize_speech(clean_text, mode=mode, voice=voice, fallback_voice=fallback_voice, model=model)
            if res.get("success") and res.get("audio_path"):
                play_audio_file(res["audio_path"], serialize=True)
            else:
                _IS_SPEAKING = False
        except Exception as e:
            print(f"[Speech Generation Error]: {e}")
            _IS_SPEAKING = False

    threading.Thread(target=_worker, daemon=True).start()


def _sanitize_for_tts(text: str) -> str:
    """Strip code blocks, ReAct traces, JSON blobs, file paths, and backslashes before TTS."""
    import re
    cleaned = re.sub(r"```[\s\S]*?```", " ", text or "")
    cleaned = re.sub(r"\{[^{}]*\}", " ", cleaned)
    cleaned = re.sub(r"\b(Thought|Action Input|Action|Observation|Final Answer)\s*:", "", cleaned, flags=re.I)
    cleaned = re.sub(r"[A-Za-z]:\\[^\s'\"]+", "that file", cleaned)
    cleaned = cleaned.replace("\\", " ").replace("`", "").replace("*", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "Done."


def speak_aloud(
    text: str,
    mode: Optional[str] = None,
    voice: Optional[str] = None,
    fallback_voice: Optional[str] = None,
    model: Optional[str] = None
) -> Dict[str, Any]:
    """Synthesizes speech and immediately plays it through the user's speakers."""
    text = _sanitize_for_tts(text)
    synth = synthesize_speech(text, mode=mode, voice=voice, fallback_voice=fallback_voice, model=model)
    if not synth.get("success"):
        return synth

    audio_path = synth["audio_path"]
    play_res = play_audio_file(audio_path)
    return {
        "success": play_res.get("success", False),
        "text": text,
        "mode": synth.get("mode"),
        "voice": synth.get("voice"),
        "fallback": synth.get("fallback", False),
        "audio_path": audio_path,
        "message": f"Spoke aloud: '{text[:60]}...'" if len(text) > 60 else f"Spoke aloud: '{text}'"
    }


def transcribe_speech(audio_bytes: bytes, mime_type: str = "audio/mp3") -> Dict[str, Any]:
    """Transcribes user voice audio using the configured STT engine (local faster-whisper or BYOK Cloud STT), with Gemini fallback."""
    if not audio_bytes or len(audio_bytes) < 100:
        return {"success": False, "error": "Audio recording was empty or too short."}

    cfg = load_voice_config()
    mode, provider, model_id = parse_stt_model_choice(cfg.get("stt_model"))
    ext = "wav" if "wav" in (mime_type or "").lower() else "webm" if "webm" in (mime_type or "").lower() else "mp3"

    # Tier 1: Configured BYOK Cloud STT (Groq / OpenAI / Deepgram)
    if mode == "cloud" and provider:
        txt = transcribe_with_cloud_stt_bytes(
            audio_bytes,
            provider=provider,
            model_id=model_id,
            filename=f"speech.{ext}",
            mime_type=mime_type or "audio/wav",
        )
        if txt:
            return {"success": True, "text": txt, "engine": f"Cloud STT ({provider}:{model_id})"}

    # Tier 2: Offline local faster-whisper for WAV uploads
    if "wav" in (mime_type or "").lower():
        try:
            from backend.core.wake_word_listener import transcribe_wav_bytes_local
            local_txt = transcribe_wav_bytes_local(audio_bytes)
            if local_txt:
                return {"success": True, "text": local_txt, "engine": f"Local faster-whisper ({model_id})"}
        except Exception:
            pass

    # Tier 3: Fast Gemini Multi-Modal Speech Recognition (if frontier allowed)
    try:
        from backend.core.gemini_client import gemini_available, _get_client
        if gemini_available():
            client = _get_client()
            from google.genai import types
            part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
            models = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.0-flash"]
            for m in models:
                try:
                    resp = client.models.generate_content(
                        model=m,
                        contents=[part, "Transcribe this audio recording verbatim. Output ONLY the transcribed words with zero commentary."]
                    )
                    txt = (resp.text or "").strip()
                    if txt:
                        return {"success": True, "text": txt, "engine": f"Cloud Gemini ({m})"}
                except Exception:
                    continue
    except Exception as e:
        pass

    return {"success": False, "error": "Speech transcription was unavailable."}

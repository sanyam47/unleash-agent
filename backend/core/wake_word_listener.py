"""
Native Background Wake Word Listener - Phase 5 / OS Level

Listens in the background for "Hey Unleash", "Unleash", or configured wake words.
When detected:
1. Plays the Arc Reactor activation prompt chime or speaks "At your service, Sir."
2. Captures user voice command.
3. Transcribes and executes via dispatch_unleash_executive_action.
4. Speaks back the response using cultured British speech.
"""

import os
import re
import sys
import time
import json
import threading
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List, Tuple

# Ensure project root is in path
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.voice_pilot import speak_aloud, is_speaking, stop_speaking, get_duplex_state
from backend.core.unleash_executive import dispatch_unleash_executive_action, send_desktop_notification

CONFIG_PATH = PROJECT_ROOT / "backend" / "data" / "voice_profiles" / "voice_config.json"

_LISTENER_THREAD: Optional[threading.Thread] = None
_STOP_EVENT = threading.Event()
_IS_LISTENING = False
_DUPLEX_STATE = "IDLE"  # "IDLE", "LISTENING", "THINKING", "SPEAKING"
_LAST_BARGE_IN: Optional[Dict[str, Any]] = None
_BARGE_IN_COUNT = 0
_MIC_ENERGY = 0.0
_WHISPER_MODEL = None
_WHISPER_DEVICE = "cpu"
_WHISPER_LOCK = threading.Lock()
_FOLLOWUP_LISTEN_UNTIL = 0.0
_PENDING_VOICE_APPROVAL: Optional[Dict[str, Any]] = None
_APPROVAL_LOCK = threading.Lock()
_BRAINSTORM_ACTIVE = False
_BRAINSTORM_LAST_ACTIVE = 0.0
_BRAINSTORM_HISTORY: List[Dict[str, str]] = []
_BRAINSTORM_LOCK = threading.Lock()


_VOICE_BRAINSTORM_PROTOS: Dict[str, str] = {
    "brainstorm_enter": "Start a live continuous voice brainstorming, pair-programming, or talk naturally without repeating the wake word",
    "brainstorm_exit": "Stop brainstorming mode, wrap up and save this conversation, end voice chat, go to sleep or standby",
    "normal_command": "Execute a single quick OS command, open an app, check battery or time, or ask one standalone question",
}


def _detect_brainstorm_enter(text: str) -> bool:
    """Semantically detects intents to enter continuous live voice brainstorming via neural embeddings (zero regex)."""
    clean = (text or "").strip()
    if not clean:
        return False
    try:
        from backend.core.tool_rag import match_semantic_intent
        hit = match_semantic_intent(clean, _VOICE_BRAINSTORM_PROTOS, min_score=0.52, min_margin=0.06)
        return bool(hit and hit[0] == "brainstorm_enter")
    except Exception:
        return False


def _detect_brainstorm_exit(text: str) -> bool:
    """Semantically detects intents to end continuous voice brainstorming via neural embeddings (zero regex)."""
    clean = (text or "").strip()
    if not clean:
        return False
    try:
        from backend.core.tool_rag import match_semantic_intent
        hit = match_semantic_intent(clean, _VOICE_BRAINSTORM_PROTOS, min_score=0.52, min_margin=0.06)
        return bool(hit and hit[0] == "brainstorm_exit")
    except Exception:
        return False


def _get_active_voice_model() -> str:
    """Resolves active LLM for voice executive & brainstorming dynamically."""
    env_m = os.environ.get("UNLEASH_VOICE_MODEL", "").strip()
    if env_m:
        return env_m
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg_m = str(cfg.get("voice_llm_model") or cfg.get("active_model") or "").strip()
            if cfg_m:
                return cfg_m
    except Exception:
        pass
    try:
        from backend.core.unleash_executive import _resolve_available_executive_model
        from backend.core.paths import get_ollama_base_url
        return _resolve_available_executive_model("unleash-qlora:latest", get_ollama_base_url())
    except Exception:
        return "unleash-qlora:latest"


def start_brainstorm_session() -> Dict[str, Any]:
    """Activates continuous multi-turn voice brainstorming mode."""
    global _BRAINSTORM_ACTIVE, _BRAINSTORM_LAST_ACTIVE, _BRAINSTORM_HISTORY
    with _BRAINSTORM_LOCK:
        _BRAINSTORM_ACTIVE = True
        _BRAINSTORM_LAST_ACTIVE = time.monotonic()
        _BRAINSTORM_HISTORY = []
    return {"status": "success", "brainstorm_active": True, "turns": 0}


def stop_brainstorm_session(reason: str = "user_ended") -> Dict[str, Any]:
    """Ends brainstorming mode and archives full verbatim transcript + summary to memory_pilot."""
    global _BRAINSTORM_ACTIVE, _BRAINSTORM_LAST_ACTIVE, _BRAINSTORM_HISTORY
    with _BRAINSTORM_LOCK:
        was_active = _BRAINSTORM_ACTIVE
        turns_copy = list(_BRAINSTORM_HISTORY)
        _BRAINSTORM_ACTIVE = False
        _BRAINSTORM_LAST_ACTIVE = 0.0
        _BRAINSTORM_HISTORY = []

    if turns_copy:
        def _persist():
            try:
                from backend.core.memory_pilot import store_voice_session_transcript
                store_voice_session_transcript(turns_copy, tags=f"voice,brainstorm,{reason}", salience=7)
            except Exception as e:
                print(f"[Brainstorm Archive Notice]: {e}")

        threading.Thread(target=_persist, daemon=True, name="UnleashBrainstormArchive").start()

    return {
        "status": "success",
        "was_active": was_active,
        "brainstorm_active": False,
        "archived_turns": len(turns_copy),
        "reason": reason,
    }


def _append_brainstorm_turn(role: str, content: str) -> None:
    """Thread-safely records a turn in the active brainstorming session."""
    global _BRAINSTORM_LAST_ACTIVE
    clean_c = (content or "").strip()
    if not clean_c:
        return
    with _BRAINSTORM_LOCK:
        _BRAINSTORM_LAST_ACTIVE = time.monotonic()
        _BRAINSTORM_HISTORY.append({
            "role": role,
            "content": clean_c,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        if len(_BRAINSTORM_HISTORY) > 60:
            _BRAINSTORM_HISTORY[:] = _BRAINSTORM_HISTORY[-60:]


def _check_brainstorm_idle_timeout() -> bool:
    """Archives and exits an active brainstorming session if silent beyond UNLEASH_BRAINSTORM_IDLE_SEC."""
    if not _BRAINSTORM_ACTIVE:
        return False
    idle_limit = float(os.environ.get("UNLEASH_BRAINSTORM_IDLE_SEC", "90.0"))
    if _BRAINSTORM_LAST_ACTIVE > 0 and (time.monotonic() - _BRAINSTORM_LAST_ACTIVE) > idle_limit:
        stop_brainstorm_session(reason="idle_timeout")
        print("[Brainstorm]: Idle timeout reached; archived session to memory.")
        return True
    return False


def _handle_brainstorm_utterance(raw_text: str, wake_words: List[str]) -> str:
    """
    Shared handler for spoken turns (and barge-ins) during active brainstorming mode.
    Returns next duplex state ('LISTENING' or 'IDLE').
    """
    global _DUPLEX_STATE, _BRAINSTORM_LAST_ACTIVE
    hil_reply = _handle_pending_voice_approval(raw_text)
    if hil_reply is not None:
        print(f"[Voice HIL]: '{hil_reply}'")
        _DUPLEX_STATE = "SPEAKING"
        speak_aloud(hil_reply)
        with _BRAINSTORM_LOCK:
            _BRAINSTORM_LAST_ACTIVE = time.monotonic()
        return "LISTENING"

    if _detect_brainstorm_exit(raw_text):
        stop_brainstorm_session(reason="voice_exit")
        exit_msg = "Got it, I saved our full conversation to memory. Say Unleash whenever you need me."
        _DUPLEX_STATE = "SPEAKING"
        speak_aloud(exit_msg)
        deadline = time.monotonic() + 6.0
        while is_speaking() and time.monotonic() < deadline:
            time.sleep(0.05)
        return "IDLE"

    _, command_part = match_wake_word(raw_text, wake_words)
    turn_text = (command_part or raw_text).strip()
    if not turn_text:
        return "LISTENING"

    _DUPLEX_STATE = "THINKING"
    _append_brainstorm_turn("user", turn_text)
    next_state = "LISTENING"
    try:
        from backend.core.unleash_executive import dispatch_brainstorm_turn
        with _BRAINSTORM_LOCK:
            hist_snap = list(_BRAINSTORM_HISTORY[:-1])
        b_res = dispatch_brainstorm_turn(turn_text, history=hist_snap, model=_get_active_voice_model())
        if isinstance(b_res, dict) and b_res.get("action") == "brainstorm_end":
            stop_brainstorm_session(reason="semantic_exit")
            b_reply = b_res.get("reply") or "Got it, I saved our full conversation to memory."
            next_state = "IDLE"
        else:
            b_reply = (b_res or {}).get("reply") or "Go ahead, I'm with you."
    except Exception as e:
        b_reply = f"I hit an error thinking about that: {e}"

    if next_state == "LISTENING":
        _append_brainstorm_turn("assistant", b_reply)
    _DUPLEX_STATE = "SPEAKING"
    print(f"[Brainstorm Replying]: '{b_reply[:120]}'")
    speak_aloud(b_reply)
    deadline = time.monotonic() + 12.0
    while is_speaking() and time.monotonic() < deadline:
        time.sleep(0.05)
    if next_state == "LISTENING":
        with _BRAINSTORM_LOCK:
            _BRAINSTORM_LAST_ACTIVE = time.monotonic()
    return next_state


def _open_voice_followup_window(seconds: Optional[float] = None, wait_for_tts: bool = True) -> None:
    """Opens a short wake-word-free listen window after Unleash finishes speaking a question or HIL prompt."""
    global _FOLLOWUP_LISTEN_UNTIL
    if wait_for_tts:
        deadline = time.monotonic() + 8.0
        while is_speaking() and time.monotonic() < deadline:
            time.sleep(0.05)
    dur = float(seconds if seconds is not None else os.environ.get("UNLEASH_VOICE_FOLLOWUP_SEC", "10.0"))
    _FOLLOWUP_LISTEN_UNTIL = time.monotonic() + max(2.0, dur)


def _handle_pending_voice_approval(raw_text: str) -> Optional[str]:
    """Resolves a pending voice HIL confirmation ('yes'/'cancel') without starting a new query."""
    global _PENDING_VOICE_APPROVAL, _FOLLOWUP_LISTEN_UNTIL
    low = (raw_text or "").lower().strip(" .!?")
    if not low:
        return None
    with _APPROVAL_LOCK:
        pending = _PENDING_VOICE_APPROVAL
        if not pending or (time.time() - float(pending.get("ts", 0))) > 90.0:
            _PENDING_VOICE_APPROVAL = None
            return None

    affirmatives = {"yes", "yeah", "yep", "sure", "confirm", "send", "send it", "go ahead", "do it", "ok", "okay", "approve", "yes send it", "yes please"}
    negatives = {"no", "nope", "cancel", "stop", "dont", "don't", "abort", "nevermind", "never mind", "no cancel"}
    is_yes = low in affirmatives or any(low.startswith(w + " ") for w in ("yes", "confirm", "send", "approve"))
    is_no = low in negatives or any(low.startswith(w + " ") for w in ("no", "cancel", "don't", "dont", "abort"))
    if not (is_yes or is_no):
        return None

    with _APPROVAL_LOCK:
        pending = _PENDING_VOICE_APPROVAL
        _PENDING_VOICE_APPROVAL = None
    _FOLLOWUP_LISTEN_UNTIL = 0.0

    t_id = pending.get("task_id")
    p_action = pending.get("pending_action")
    target_app = str((pending.get("payload") or {}).get("target_app") or "").strip()

    if is_no:
        if p_action == "desktop_message_send_enter" and target_app:
            try:
                from backend.core.vision_pilot import focus_window
                from backend.core.gui_pilot import desktop_hotkey
                if focus_window(target_app).get("success"):
                    desktop_hotkey("ctrl+a")
                    desktop_hotkey("backspace")
            except Exception:
                pass
        if t_id:
            try:
                from backend.core.task_daemon import _update_task_row
                _update_task_row(t_id, status="cancelled", current_step="Cancelled by user via voice")
            except Exception:
                pass
        return "Cancelled."

    # Confirmed (is_yes)
    if p_action == "desktop_message_send_enter" and target_app:
        try:
            from backend.core.vision_pilot import focus_window
            from backend.core.gui_pilot import desktop_hotkey
            focus_window(target_app)
            time.sleep(0.2)
            desktop_hotkey("enter")
            if t_id:
                from backend.core.task_daemon import _update_task_row
                _update_task_row(t_id, status="completed", progress=100.0, current_step="Sent after confirmation")
            return f"Sent on {target_app}."
        except Exception as e:
            return f"Couldn't press send in {target_app}: {e}"

    if t_id:
        try:
            from backend.core.task_daemon import _update_task_row
            _update_task_row(t_id, status="running", current_step="Approved via voice; resuming")
        except Exception:
            pass
    orig_prompt = str(pending.get("prompt") or "").strip()
    if orig_prompt:
        def _resume_approved():
            try:
                from backend.core.agent_engine import run_agentic_react_loop
                from backend.core.permission_controller import LocalPermissionController
                from backend.core.voice_pilot import speak_aloud
                orig_mode = LocalPermissionController.get_mode("default_project")
                LocalPermissionController.set_mode("default_project", "turbo")
                try:
                    res = run_agentic_react_loop(
                        model=str(pending.get("model") or "unleash-qlora:latest"),
                        user_prompt=orig_prompt,
                        max_steps=12,
                    )
                finally:
                    LocalPermissionController.set_mode("default_project", orig_mode)
                ans = (res.get("reply") or res.get("final_answer") or "Done.").strip()[:220] if isinstance(res, dict) else "Done."
                if t_id:
                    from backend.core.task_daemon import _update_task_row
                    _update_task_row(t_id, status="completed", progress=100.0, current_step="Complete")
                speak_aloud(ans)
            except Exception as e:
                print(f"[Voice HIL Resume Error]: {e}")
        threading.Thread(target=_resume_approved, daemon=True, name="UnleashHILResume").start()
        return "Confirmed. Completing that now."
    return "Confirmed."
_VAD_MODEL = None
_VAD_LOCK = threading.Lock()


def _get_silero_vad_model():
    """Lazy-loads bundled offline Silero VAD ONNX model cleanly with zero downloads."""
    global _VAD_MODEL
    if _VAD_MODEL is not None:
        return _VAD_MODEL if _VAD_MODEL is not False else None
    # Share _WHISPER_LOCK so faster_whisper and faster_whisper.vad never race on Python's _ModuleLock
    with _WHISPER_LOCK:
        if _VAD_MODEL is not None:
            return _VAD_MODEL if _VAD_MODEL is not False else None
        try:
            from faster_whisper.vad import get_vad_model
            _VAD_MODEL = get_vad_model()
        except Exception as e:
            print(f"[WakeWord VAD Notice]: Silero VAD unavailable ({e}).")
            if "deadlock" not in str(e).lower() and "_modulelock" not in str(e).lower():
                _VAD_MODEL = False
    return _VAD_MODEL if (_VAD_MODEL is not None and _VAD_MODEL is not False) else None


def has_human_speech(samples_f32) -> bool:
    """Returns True only if Silero VAD detects genuine human speech in 16kHz float32 samples."""
    if samples_f32 is None or len(samples_f32) < 1600:
        return False
    vad_model = _get_silero_vad_model()
    if vad_model is None:
        return True  # Fail-open cleanly if VAD library unavailable
    try:
        from faster_whisper.vad import get_speech_timestamps, VadOptions
        opts = VadOptions(threshold=0.45, min_speech_duration_ms=140, min_silence_duration_ms=120)
        segments = get_speech_timestamps(samples_f32, opts)
        return bool(segments)
    except Exception:
        return True


def _update_mic_energy_from_pcm(pcm_bytes: bytes) -> float:
    """Computes normalized live mic amplitude [0.0..1.0] for Gyro Sphere HUD visualization."""
    global _MIC_ENERGY
    try:
        import numpy as np
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        if len(arr) == 0:
            return _MIC_ENERGY
        arr = arr - float(np.mean(arr))
        rms = float(np.sqrt(np.mean(arr * arr))) / 32768.0
        # Map quiet-to-normal laptop array mic RMS (~0.0008..0.025) onto crisp [0.0..1.0]
        instant = max(0.0, min(1.0, (rms - 0.0008) / 0.025))
        if instant >= _MIC_ENERGY:
            _MIC_ENERGY = 0.65 * instant + 0.35 * _MIC_ENERGY
        else:
            _MIC_ENERGY = 0.25 * instant + 0.75 * _MIC_ENERGY
    except Exception:
        pass
    return round(_MIC_ENERGY, 4)


class _MeteredAudioStream:
    """Lightweight transparent proxy over sr.Microphone stream updating real-time mic_energy."""

    def __init__(self, inner_stream):
        self._inner = inner_stream

    def read(self, size: int) -> bytes:
        data = self._inner.read(size)
        if data:
            _update_mic_energy_from_pcm(data)
        return data

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


_OWW_MODEL = None
_OWW_LOCK = threading.Lock()


def _get_openwakeword_model():
    """Lazy-loads openWakeWord ONNX acoustic wake-word detector (opt-in via UNLEASH_OPENWAKEWORD_ENABLED=1)."""
    global _OWW_MODEL
    if os.environ.get("UNLEASH_OPENWAKEWORD_ENABLED", "0").strip().lower() not in ("1", "true", "yes"):
        return None
    if _OWW_MODEL is not None:
        return _OWW_MODEL if _OWW_MODEL is not False else None
    with _OWW_LOCK:
        if _OWW_MODEL is not None:
            return _OWW_MODEL if _OWW_MODEL is not False else None
        try:
            from openwakeword.model import Model
            oww_name = (os.environ.get("UNLEASH_OPENWAKEWORD_MODEL") or "hey_unleash").strip()
            try:
                _OWW_MODEL = Model(wakeword_models=[oww_name], inference_framework="onnx")
            except Exception:
                import openwakeword
                openwakeword.utils.download_models([oww_name])
                _OWW_MODEL = Model(wakeword_models=[oww_name], inference_framework="onnx")
            print(f"[WakeWord Acoustic]: openWakeWord ({oww_name}, ONNX) loaded.")
        except Exception as e:
            print(f"[WakeWord Acoustic]: openWakeWord unavailable ({e}); using Silero+Whisper.")
            _OWW_MODEL = False
    return _OWW_MODEL if _OWW_MODEL is not False else None


def _openwakeword_acoustic_gate(audio, wake_words: list) -> bool:
    """
    Fast (<20ms) acoustic pre-filter before running Whisper.
    Returns True if Whisper should transcribe this clip; False to skip background chatter.
    """
    if not any("unleash" in str(w).lower() for w in (wake_words or [])):
        return True  # Custom non-Unleash wake word configured; let Whisper handle it
    oww = _get_openwakeword_model()
    if oww is None:
        return True
    try:
        import numpy as np
        raw_16k = audio.get_raw_data(convert_rate=16000, convert_width=2)
        samples = np.frombuffer(raw_16k, dtype=np.int16)
        if len(samples) < 1280:
            return True
        thresh = float(os.environ.get("UNLEASH_OPENWAKEWORD_THRESHOLD", "0.25"))
        max_score = 0.0
        oww.reset()
        for idx in range(0, len(samples) - 1279, 1280):
            preds = oww.predict(samples[idx:idx + 1280])
            for score in preds.values():
                if float(score) > max_score:
                    max_score = float(score)
            if max_score >= thresh:
                return True
        return False
    except Exception:
        return True


def _prewarm_local_tts() -> None:
    """Pre-loads the local Piper ONNX voice model during WARMING_UP so the 1st reply is ~150ms."""
    try:
        from backend.core.voice_pilot import _discover_local_piper_model, synthesize_with_piper, AUDIO_CACHE_DIR
        onnx_name = _discover_local_piper_model()
        if onnx_name:
            warm_wav = str((AUDIO_CACHE_DIR / "_warmup.wav").resolve())
            synthesize_with_piper("Ready.", warm_wav, model_filename=onnx_name)
            print(f"[WakeWord Warmup]: Pre-warmed local Piper TTS ({onnx_name}).")
    except Exception:
        pass


def _prewarm_executive_llm() -> None:
    """Pre-loads the executive router LLM and nomic-embed-text semantic prototypes during WARMING_UP."""
    try:
        from backend.scripts.launch_app_silent import ensure_ollama_running
        ensure_ollama_running(wait_secs=5.0)
    except Exception:
        pass
    try:
        import requests
        from backend.core.paths import get_ollama_base_url
        model_name = (os.environ.get("UNLEASH_EXECUTIVE_MODEL") or "unleash-qlora:latest").strip()
        requests.post(
            f"{get_ollama_base_url()}/api/chat",
            json={"model": model_name, "messages": [], "keep_alive": "10m"},
            timeout=15.0,
        )
        print(f"[WakeWord Warmup]: Pre-warmed executive model ({model_name}).")
    except Exception:
        pass
    try:
        from backend.core.tool_rag import _ensure_intent_vectors
        _ensure_intent_vectors(_VOICE_BRAINSTORM_PROTOS)
    except Exception:
        pass


def _register_dynamic_cuda_dirs() -> None:
    """Discovers existing CUDA runtime DLL folders (e.g. Ollama's bundled cuda_v12) without extra installs."""
    if os.name != "nt":
        return
    import shutil
    from pathlib import Path
    candidates = []
    ollama_exe = shutil.which("ollama")
    if ollama_exe:
        candidates.append(Path(ollama_exe).resolve().parent / "lib" / "ollama" / "cuda_v12")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Ollama" / "lib" / "ollama" / "cuda_v12")
    cuda_path = os.environ.get("CUDA_PATH")
    if cuda_path:
        candidates.append(Path(cuda_path) / "bin")
    for d in candidates:
        try:
            if d.is_dir() and (d / "cublas64_12.dll").exists():
                d_str = str(d)
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(d_str)
                if d_str.lower() not in os.environ.get("PATH", "").lower():
                    os.environ["PATH"] = d_str + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            pass


def _resolve_whisper_device_profiles() -> list[tuple[str, str]]:
    """
    Dynamically selects Whisper (device, compute_type) pairs.
    Honors UNLEASH_WHISPER_DEVICE ('auto', 'cuda', 'cpu'); defaults to CUDA if available,
    with automatic CPU int8 fallback.
    """
    req = (os.environ.get("UNLEASH_WHISPER_DEVICE") or "auto").strip().lower()
    if req == "cpu":
        return [("cpu", "int8")]
    has_cuda = False
    try:
        _register_dynamic_cuda_dirs()
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            import ctypes
            ctypes.CDLL("cublas64_12.dll")
            has_cuda = True
    except Exception:
        has_cuda = False
    if req == "cuda":
        return [("cuda", "int8_float16"), ("cuda", "float16"), ("cpu", "int8")]
    if has_cuda:
        return [("cuda", "int8_float16"), ("cpu", "int8")]
    return [("cpu", "int8")]


_WHISPER_ACTIVE_SIZE: Optional[str] = None


def reset_whisper_model_cache() -> None:
    """Clears the cached faster-whisper instance so updated Settings take effect cleanly."""
    global _WHISPER_MODEL, _WHISPER_DEVICE, _WHISPER_ACTIVE_SIZE
    with _WHISPER_LOCK:
        _WHISPER_MODEL = None
        _WHISPER_DEVICE = "cpu"
        _WHISPER_ACTIVE_SIZE = None


def _resolve_preferred_local_whisper_size(uses_cuda: bool) -> Tuple[str, bool]:
    """Returns (preferred_size, is_explicit_user_choice)."""
    env_pref = os.environ.get("UNLEASH_WHISPER_MODEL", "").strip().lower()
    if env_pref:
        return env_pref, True
    try:
        from backend.core.voice_pilot import load_voice_config, parse_stt_model_choice
        cfg = load_voice_config()
        mode, _, model_id = parse_stt_model_choice(cfg.get("stt_model"))
        if mode == "local" and model_id and model_id != "auto":
            return model_id, True
    except Exception:
        pass
    return ("small" if uses_cuda else "base"), False


_WHISPER_LAST_USED_TS = 0.0


def _get_local_whisper_model():
    """Lazy-loads offline Whisper model using user-configured size or adaptive GPU/CPU INT8 default."""
    global _WHISPER_MODEL, _WHISPER_DEVICE, _WHISPER_ACTIVE_SIZE, _WHISPER_LAST_USED_TS
    if _WHISPER_MODEL is not None:
        if _WHISPER_MODEL is not False:
            _WHISPER_LAST_USED_TS = time.time()
            return _WHISPER_MODEL
        return None
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is not None:
            if _WHISPER_MODEL is not False:
                _WHISPER_LAST_USED_TS = time.time()
                return _WHISPER_MODEL
            return None
        try:
            from faster_whisper import WhisperModel
            profiles = _resolve_whisper_device_profiles()
            uses_cuda = any(dev == "cuda" for dev, _ in profiles)
            preferred, is_explicit = _resolve_preferred_local_whisper_size(uses_cuda)
            candidates = [preferred] if (is_explicit or preferred == "tiny") else [preferred, "base", "tiny"]
            cpu_threads = min(4, max(1, os.cpu_count() or 2))

            for dev, ctype in profiles:
                for model_name in candidates:
                    try:
                        cand_model = WhisperModel(
                            model_name,
                            device=dev,
                            compute_type=ctype,
                            cpu_threads=cpu_threads,
                            local_files_only=True,
                        )
                        if dev == "cuda":
                            import numpy as np
                            segs, _ = cand_model.transcribe(np.zeros(1600, dtype=np.float32), beam_size=1)
                            list(segs)
                        _WHISPER_MODEL = cand_model
                        _WHISPER_DEVICE = dev
                        _WHISPER_ACTIVE_SIZE = model_name
                        print(f"[WakeWord STT]: Local cached faster-whisper ({model_name}, {ctype} {dev.upper()}) loaded.")
                        break
                    except Exception as e:
                        if dev == "cuda":
                            print(f"[WakeWord STT]: CUDA unavailable ({e}); falling back to CPU.")
                        continue
                if _WHISPER_MODEL is not None:
                    break

            if _WHISPER_MODEL is None:
                for dev, ctype in profiles:
                    try:
                        _WHISPER_MODEL = WhisperModel(
                            preferred,
                            device=dev,
                            compute_type=ctype,
                            cpu_threads=cpu_threads,
                        )
                        _WHISPER_DEVICE = dev
                        _WHISPER_ACTIVE_SIZE = preferred
                        print(f"[WakeWord STT]: Local offline faster-whisper ({preferred}, {ctype} {dev.upper()}) loaded.")
                        break
                    except Exception:
                        continue
        except Exception as e:
            print(f"[WakeWord STT]: Local faster-whisper unavailable ({e}).")
            if "deadlock" not in str(e).lower() and "_modulelock" not in str(e).lower():
                _WHISPER_MODEL = False
    if _WHISPER_MODEL is not None and _WHISPER_MODEL is not False:
        _WHISPER_LAST_USED_TS = time.time()
        return _WHISPER_MODEL
    return None


def release_idle_whisper_model(idle_sec: float = 900.0) -> bool:
    """Frees cached faster-whisper model after idle_sec of inactivity (reloads lazily on next call)."""
    global _WHISPER_MODEL, _WHISPER_DEVICE, _WHISPER_ACTIVE_SIZE, _WHISPER_LAST_USED_TS
    if _WHISPER_MODEL is None or _WHISPER_MODEL is False:
        return False
    if _WHISPER_LAST_USED_TS <= 0.0 or (time.time() - _WHISPER_LAST_USED_TS) < idle_sec:
        return False
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is None or _WHISPER_MODEL is False:
            return False
        if (time.time() - _WHISPER_LAST_USED_TS) < idle_sec:
            return False
        was_cuda = (_WHISPER_DEVICE == "cuda")
        _WHISPER_MODEL = None
        _WHISPER_DEVICE = None
        _WHISPER_ACTIVE_SIZE = None
        _WHISPER_LAST_USED_TS = 0.0
    try:
        import gc
        gc.collect()
        if was_cuda:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
    except Exception:
        pass
    print(f"[RAM GC] Unloaded idle faster-whisper model (>{int(idle_sec)}s idle).")
    return True


def _condition_pcm_for_whisper(samples):
    """Removes DC offset, normalizes low mic gain, and pads brief boundary silence."""
    import numpy as np
    if len(samples) == 0:
        return samples
    # Remove microphone DC bias
    samples = samples - float(np.mean(samples))
    # Soft noise-floor gate to attenuate steady fan/room hum before Whisper
    noise_mask = np.abs(samples) < 0.004
    if np.any(noise_mask):
        samples = np.where(noise_mask, samples * 0.35, samples)
    # Gently normalize quiet laptop mic gain without clipping
    peak = float(np.max(np.abs(samples)))
    if 0.005 < peak < 0.75:
        gain = min(0.75 / peak, 8.0)
        samples = np.clip(samples * gain, -1.0, 1.0)
    # Pad 150ms silence on both sides so initial/final consonants aren't clipped
    pad = np.zeros(2400, dtype=np.float32)
    return np.concatenate((pad, samples, pad))


def _pcm_float32_to_wav_bytes(samples, sample_rate: int = 16000) -> bytes:
    """Encodes float32 [-1, 1] mono audio into in-memory 16-bit PCM WAV bytes."""
    import io
    import wave
    import numpy as np
    pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


_WHISPER_PHANTOM_EXACT = {
    "thank you",
    "thank you very much",
    "thanks for watching",
    "thank you all so much for being here today",
    "outro music",
    "music",
    "subtitles by",
    "bye",
    "you",
    "i",
    "and",
}


def is_whisper_hallucination(text: str) -> bool:
    """Detects Whisper silence/noise hallucinations (repetition loops & outro artifacts)."""
    import re
    clean = re.sub(r"[^\w\s]", " ", (text or "").lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return True
    if clean in _WHISPER_PHANTOM_EXACT:
        return True

    words = clean.split()
    if len(words) >= 4:
        streak = 1
        for idx in range(1, len(words)):
            if words[idx] == words[idx - 1]:
                streak += 1
                if streak >= 4:
                    return True
            else:
                streak = 1

    if len(words) >= 6 and (len(set(words)) / float(len(words))) < 0.38:
        return True

    if len(words) >= 8:
        # Catch 2-word / 3-word phrase loops (e.g. "look at that look at that look at that")
        bigrams = [f"{words[i]} {words[i+1]}" for i in range(len(words) - 1)]
        if bigrams and max(bigrams.count(bg) for bg in set(bigrams)) >= 3:
            return True

    return False


_SCREEN_HW_CACHE: Dict[str, Any] = {"ts": 0.0, "window": "", "terms": ""}
_SCREEN_HW_LOCK = threading.Lock()


def _get_active_screen_hotwords(ttl_sec: float = 6.0, max_chars: int = 180) -> str:
    """
    Zero-hardcoding STT biasing: extracts visible contact/channel/tab names from the
    active foreground window via Windows UIA and caches them for `ttl_sec` seconds so
    Whisper transcribes non-English names (e.g. WhatsApp contacts) accurately.
    """
    now = time.monotonic()
    cur_win = ""
    try:
        from backend.core.workstation_sensors import get_live_active_window
        aw = get_live_active_window() or {}
        cur_win = str(aw.get("title") or aw.get("process") or "")[:120]
    except Exception:
        pass

    with _SCREEN_HW_LOCK:
        if cur_win == _SCREEN_HW_CACHE["window"] and (now - float(_SCREEN_HW_CACHE["ts"])) < ttl_sec:
            return str(_SCREEN_HW_CACHE["terms"])

    terms: List[str] = []
    seen = set()

    def _add(raw_label: str) -> None:
        cleaned = re.sub(r"[^a-zA-Z0-9\s\-']", " ", str(raw_label or "")).strip()
        if not (2 <= len(cleaned) <= 28):
            return
        if len(cleaned.split()) > 3:
            return
        low = cleaned.lower()
        if low in seen or low.isdigit():
            return
        seen.add(low)
        terms.append(cleaned)

    if cur_win:
        for part in re.split(r"[\-|\u2014]+", cur_win):
            _add(part)

    try:
        from backend.core.gui_pilot import get_ui_state_snapshot
        snap = get_ui_state_snapshot(limit=22) or {}
        for el in (snap.get("elements") or [])[:22]:
            et = str(el.get("type") or "").lower()
            # Structural content roles only — zero hardcoded word stoplists
            if et in ("listitem", "tabitem", "hyperlink", "treeitem"):
                _add(str(el.get("name") or ""))
    except Exception:
        pass

    packed = ""
    for t in terms:
        cand = f"{packed}, {t}" if packed else t
        if len(cand) > max_chars:
            break
        packed = cand

    with _SCREEN_HW_LOCK:
        _SCREEN_HW_CACHE["ts"] = now
        _SCREEN_HW_CACHE["window"] = cur_win
        _SCREEN_HW_CACHE["terms"] = packed
    return packed


def _transcribe_pcm16_samples(pcm_bytes: bytes) -> str:
    """Runs AEC + Silero VAD + PCM conditioning, then dispatches to Cloud STT (if configured) or local faster-whisper."""
    import numpy as np
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if len(samples) <= 1200:
        return ""
    samples = samples - float(np.mean(samples))
    # Cancel laptop speaker playback (YouTube/music/TTS) via WASAPI loopback AEC if active
    try:
        from backend.core.audio_aec import cancel_speaker_echo
        samples = cancel_speaker_echo(samples, sample_rate=16000)
    except Exception:
        pass
    # Fast exit on near-zero digital silence before VAD/Whisper
    if float(np.max(np.abs(samples))) < 0.0025:
        return ""
    # Normalize quiet laptop mic gain before Silero VAD so normal-distance speech isn't dropped
    samples = _condition_pcm_for_whisper(samples)
    # Reject ambient room hum/noise cleanly via bundled Silero VAD before running Whisper or Cloud STT
    if not has_human_speech(samples):
        return ""

    # Optional BYOK Cloud STT (Groq / OpenAI / Deepgram) when explicitly chosen and frontier allowed
    try:
        from backend.core.voice_pilot import load_voice_config, parse_stt_model_choice, transcribe_with_cloud_stt_bytes
        stt_cfg = load_voice_config().get("stt_model")
        mode, provider, model_id = parse_stt_model_choice(stt_cfg)
        if mode == "cloud" and provider:
            wav_bytes = _pcm_float32_to_wav_bytes(samples, sample_rate=16000)
            cloud_txt = transcribe_with_cloud_stt_bytes(wav_bytes, provider=provider, model_id=model_id)
            if cloud_txt:
                return cloud_txt
    except Exception:
        pass

    model = _get_local_whisper_model()
    if model is not None:
        wake_hw = sorted({w.split()[-1] for w in load_wake_words() if w.strip()})
        screen_hw = _get_active_screen_hotwords()
        hw_parts = list(wake_hw)
        if screen_hw:
            hw_parts.append(screen_hw)
        active_hw = (", ".join(hw_parts))[:220] or None
        beam_sz = int(os.environ.get("UNLEASH_WHISPER_BEAM_SIZE") or ("3" if _WHISPER_DEVICE == "cuda" else "1"))
        segments, _ = model.transcribe(
            samples,
            language="en",
            beam_size=beam_sz,
            temperature=0.0,
            vad_filter=False,
            condition_on_previous_text=False,
            compression_ratio_threshold=1.85,
            no_speech_threshold=0.52,
            log_prob_threshold=-0.85,
            hotwords=active_hw,
        )
        text = " ".join(
            seg.text.strip()
            for seg in segments
            if seg.text
            and getattr(seg, "no_speech_prob", 0.0) < 0.55
            and getattr(seg, "compression_ratio", 0.0) < 1.9
        ).strip()
        if text and not is_whisper_hallucination(text):
            return text
    return ""


def transcribe_wav_bytes_local(wav_bytes: bytes) -> str:
    """Transcribes raw WAV bytes locally via faster-whisper + Silero VAD."""
    try:
        import io
        import wave
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            if wf.getsampwidth() == 2 and wf.getframerate() == 16000 and wf.getnchannels() == 1:
                return _transcribe_pcm16_samples(wf.readframes(wf.getnframes()))
    except Exception:
        pass
    return ""


def transcribe_audio_local_or_cloud(recognizer, audio) -> str:
    """
    Privacy-aware hybrid speech recognition:
    1. Runs AEC + Silero VAD upfront on 16kHz PCM so ambient silence never reaches STT.
    2. Dispatches to user-selected Cloud STT (if configured & frontier allowed) or local faster-whisper.
    3. Falls back to Google Web Speech only when NOT in air_gapped mode and primary STT failed.
    """
    try:
        pcm_bytes = audio.get_raw_data(convert_rate=16000, convert_width=2)
        text = _transcribe_pcm16_samples(pcm_bytes)
        if text:
            return text
    except Exception as e:
        print(f"[WakeWord STT Notice]: {e}")

    # Cloud fallback only when privacy mode is not air_gapped
    try:
        from backend.core.privacy_mode import is_air_gapped
        if is_air_gapped():
            return ""
    except Exception:
        pass

    try:
        return (recognizer.recognize_google(audio) or "").strip()
    except Exception:
        return ""


def get_duplex_listener_status() -> Dict[str, Any]:
    """Returns the real-time duplex state machine and telemetry."""
    global _IS_LISTENING, _DUPLEX_STATE, _LAST_BARGE_IN, _BARGE_IN_COUNT, _MIC_ENERGY, _BRAINSTORM_ACTIVE, _BRAINSTORM_HISTORY
    duplex_audio = get_duplex_state()
    thread_alive = bool(_LISTENER_THREAD and _LISTENER_THREAD.is_alive())
    listening_now = bool(_IS_LISTENING and thread_alive)
    current_state = "SPEAKING" if duplex_audio["is_speaking"] else _DUPLEX_STATE
    actively_capturing = bool(listening_now and not duplex_audio["is_speaking"])
    return {
        "status": "success",
        "is_listening": listening_now,
        "is_speaking": duplex_audio["is_speaking"],
        "speech_energy": duplex_audio.get("speech_energy", 0.0),
        "mic_energy": round(float(_MIC_ENERGY), 4) if actively_capturing else 0.0,
        "duplex_state": current_state,
        "active_playback_alias": duplex_audio.get("active_alias"),
        "barge_in_count": _BARGE_IN_COUNT,
        "last_barge_in": _LAST_BARGE_IN,
        "last_cutoff_ms": duplex_audio.get("last_cutoff_ms", 0.0),
        "barge_in_enabled": True,
        "brainstorm_active": bool(_BRAINSTORM_ACTIVE),
        "brainstorm_turns": len(_BRAINSTORM_HISTORY),
    }


def trigger_manual_barge_in(reason: str = "manual_api") -> Dict[str, Any]:
    """Manually triggers real-time barge-in, cutting off assistant speech in <15ms."""
    global _DUPLEX_STATE, _LAST_BARGE_IN, _BARGE_IN_COUNT
    cutoff_ms = stop_speaking()
    _DUPLEX_STATE = "LISTENING"
    _BARGE_IN_COUNT += 1
    _LAST_BARGE_IN = {
        "timestamp": time.time(),
        "reason": reason,
        "cutoff_ms": cutoff_ms
    }
    print(f"[Duplex Barge-In Triggered]: Speech playback halted in {cutoff_ms:.2f}ms (Reason: {reason})")
    return {
        "status": "success",
        "cutoff_ms": cutoff_ms,
        "duplex_state": _DUPLEX_STATE,
        "message": f"Barge-in executed successfully in {cutoff_ms:.2f}ms."
    }


def load_wake_words() -> list:
    """Reads configured wake words from voice_config.json."""
    defaults = ["hey unleash", "hi unleash", "hello unleash", "ok unleash", "okay unleash", "unleash"]
    try:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                return [w.strip().lower() for w in cfg.get("wake_words", defaults) if w.strip()]
    except Exception:
        pass
    return defaults


def match_wake_word(transcribed_text: str, wake_words: Optional[list] = None) -> tuple[Optional[str], str]:
    """
    Normalizes punctuation and matches configured wake words anchored near utterance start
    (tolerance: up to 2 leading filler words) so casual mid-sentence words never false-trigger.
    Returns `(matched_word, trailing_command)`.
    """
    import re
    clean_words = re.sub(r"[^\w\s]", " ", (transcribed_text or "").lower())
    clean_words = re.sub(r"\s+", " ", clean_words).strip()
    if not clean_words or is_whisper_hallucination(clean_words):
        return None, ""

    candidates = [w.strip().lower() for w in (wake_words or load_wake_words()) if w and w.strip()]
    # Only include phonetic spellings of 'unleash' if 'unleash' is actually an active wake word
    if any("unleash" in w for w in candidates):
        for alias in ("hey unleash", "unleash", "jarvus", "jervis", "unleashh"):
            if alias not in candidates:
                candidates.append(alias)
    # Match multi-word wake phrases before single words so 'hey' doesn't linger in command_part
    candidates.sort(key=lambda s: len(s), reverse=True)

    for w in candidates:
        norm_w = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", w.lower())).strip()
        if not norm_w:
            continue
        m = re.search(rf"\b{re.escape(norm_w)}\b", clean_words)
        if m:
            prefix = clean_words[:m.start()].strip()
            # Anchor near utterance start: ignore casual mid-sentence mentions (>2 words before wake word)
            if prefix and len(prefix.split()) > 2:
                continue
            trailing = clean_words[m.end():].strip()
            # Strip repeated wake-word echo (e.g. "hey unleash, unleash," -> "")
            echoes = tuple(sorted(set(candidates), key=len, reverse=True))
            changed = True
            while changed and trailing:
                changed = False
                for echo in echoes:
                    norm_e = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", echo)).strip()
                    if norm_e and (trailing == norm_e or trailing.startswith(norm_e + " ")):
                        trailing = trailing[len(norm_e):].strip()
                        changed = True
                        break
            return norm_w, trailing
    return None, ""


_BARGE_IN_STOP_KEYWORDS = ("stop", "quiet", "shut up", "pause", "never mind", "cancel", "hold on", "silence", "wait")


def is_valid_barge_in_text(transcribed_text: str, wake_words: Optional[list] = None) -> tuple[bool, str]:
    """
    Guards against acoustic speaker self-echo cutting off Unleash's own voice:
    Only interrupts active playback on explicit stop directives or addressed wake phrases.
    Returns `(should_interrupt, directive_text)`.
    """
    import re
    clean = re.sub(r"[^\w\s]", " ", (transcribed_text or "").lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return False, ""

    for kw in _BARGE_IN_STOP_KEYWORDS:
        if clean == kw or clean.startswith(kw + " "):
            return True, clean

    matched_w, trailing = match_wake_word(clean, wake_words=wake_words)
    if matched_w:
        return True, (trailing or clean)

    return False, ""


def listen_for_wake_words(
    on_wake_callback: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None
):
    """
    Continuous background loop that listens to the default Windows microphone
    for configured wake words with minimal CPU footprint.
    """
    global _IS_LISTENING, _DUPLEX_STATE, _BARGE_IN_COUNT, _LAST_BARGE_IN, _BRAINSTORM_LAST_ACTIVE, _FOLLOWUP_LISTEN_UNTIL
    try:
        import speech_recognition as sr
    except ImportError:
        from backend.core.runtime_diagnostics import record_diagnostic
        record_diagnostic(
            "Wake Word Listener",
            "missing_dep",
            "speech_recognition package is not installed.",
            fallback="Wake-word listener disabled.",
            fix_hint="pip install SpeechRecognition",
        )
        print("[WakeWord]: speech_recognition not installed. Wake-word listener disabled.")
        return

    # Signal WARMING_UP while Silero VAD, Whisper, and mic calibration initialize sequentially (no import lock race)
    _DUPLEX_STATE = "WARMING_UP"
    vad_ready_evt = threading.Event()
    whisper_ready_evt = threading.Event()

    def _prewarm_vad_then_whisper():
        try:
            _get_silero_vad_model()
        finally:
            vad_ready_evt.set()
        try:
            _get_local_whisper_model()
        finally:
            whisper_ready_evt.set()

    t_stt = threading.Thread(target=_prewarm_vad_then_whisper, daemon=True)
    t_oww = threading.Thread(target=_get_openwakeword_model, daemon=True)
    t_llm = threading.Thread(target=_prewarm_executive_llm, daemon=True)
    t_tts = threading.Thread(target=_prewarm_local_tts, daemon=True)
    t_stt.start()
    t_oww.start()
    t_llm.start()
    t_tts.start()
    try:
        from backend.core.audio_aec import start_aec_loopback
        start_aec_loopback()
    except Exception:
        pass

    recognizer = sr.Recognizer()
    recognizer.energy_threshold = 75
    recognizer.dynamic_energy_threshold = True
    recognizer.pause_threshold = 1.30
    recognizer.non_speaking_duration = 0.65

    try:
        mic = sr.Microphone()
    except Exception as e:
        print(f"[WakeWord]: Failed to initialize microphone: {e}")
        return

    wake_words = load_wake_words()
    try:
        _cfg_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
    except Exception:
        _cfg_mtime = 0.0
    print(f"[WakeWord]: Native OS Background Listener Online. Active Wake Words: {wake_words}")
    _IS_LISTENING = True
    _DUPLEX_STATE = "WARMING_UP"

    try:
        with mic as source:
            if getattr(source, "stream", None) is not None:
                source.stream = _MeteredAudioStream(source.stream)
            try:
                recognizer.adjust_for_ambient_noise(source, duration=0.35)
                recognizer.energy_threshold = min(320.0, max(45.0, float(recognizer.energy_threshold)))
                print(f"[WakeWord]: Mic calibrated (energy_threshold={recognizer.energy_threshold:.1f})")
            except Exception:
                pass
            # Wait until Silero VAD and Whisper finish warming (bounded timeout) before leaving WARMING_UP
            # so the HUD never shows a premature green ready light while STT is still loading.
            vad_ready_evt.wait(timeout=3.0)
            whisper_ready_evt.wait(timeout=20.0)
            _DUPLEX_STATE = "IDLE"

            while stop_event is None or not stop_event.is_set():
                # Hot-reload wake words immediately when Settings updates voice_config.json (zero restart needed)
                try:
                    cur_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
                    if cur_mtime != _cfg_mtime:
                        _cfg_mtime = cur_mtime
                        new_words = load_wake_words()
                        if new_words != wake_words:
                            wake_words = new_words
                            print(f"[WakeWord]: Hot-reloaded Active Wake Words: {wake_words}")
                except Exception:
                    pass

                # Check brainstorm idle timeout BEFORE blocking on listen() so quiet rooms trigger exit
                if _check_brainstorm_idle_timeout():
                    _DUPLEX_STATE = "IDLE"

                # ================================================================
                # DUPLEX BARGE-IN PROTOCOL:
                # When Unleash is speaking, monitor ONLY for explicit stop or wake-word
                # commands at elevated threshold so laptop speaker echo never cuts off reply.
                # ================================================================
                if is_speaking():
                    _DUPLEX_STATE = "SPEAKING"
                    saved_thresh = float(recognizer.energy_threshold)
                    saved_dyn = bool(recognizer.dynamic_energy_threshold)
                    try:
                        recognizer.dynamic_energy_threshold = False
                        recognizer.energy_threshold = max(saved_thresh * 2.2, 420.0)
                        barge_audio = recognizer.listen(source, timeout=0.6, phrase_time_limit=2.5)
                        interrupted_text = transcribe_audio_local_or_cloud(recognizer, barge_audio)

                        if _PENDING_VOICE_APPROVAL is not None:
                            hil_reply = _handle_pending_voice_approval(interrupted_text)
                            if hil_reply is not None:
                                stop_speaking()
                                _DUPLEX_STATE = "SPEAKING"
                                speak_aloud(hil_reply)
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue

                        # In continuous brainstorm mode, any non-empty human interruption can steer or exit
                        if _BRAINSTORM_ACTIVE and interrupted_text and len(interrupted_text.strip()) >= 2:
                            cutoff_ms = stop_speaking()
                            _BARGE_IN_COUNT += 1
                            _LAST_BARGE_IN = {
                                "timestamp": time.time(),
                                "reason": "brainstorm_barge_in",
                                "cutoff_ms": cutoff_ms,
                            }
                            if any(interrupted_text.lower().strip(" .!?") == kw for kw in _BARGE_IN_STOP_KEYWORDS):
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue
                            _DUPLEX_STATE = _handle_brainstorm_utterance(interrupted_text, wake_words)
                            continue

                        should_cut, directive = is_valid_barge_in_text(interrupted_text, wake_words)
                        if should_cut:
                            cutoff_ms = stop_speaking()
                            _BARGE_IN_COUNT += 1
                            _LAST_BARGE_IN = {
                                "timestamp": time.time(),
                                "reason": "speech_activity",
                                "cutoff_ms": cutoff_ms
                            }
                            _DUPLEX_STATE = "LISTENING"
                            print(f"[Duplex Barge-In Activated]: Detected verified interruption '{interrupted_text}' ({cutoff_ms:.2f}ms cutoff). Audio halted.")

                            is_pure_stop = any(directive == kw or directive.startswith(kw + " ") for kw in _BARGE_IN_STOP_KEYWORDS)
                            directive_words = [w for w in re.findall(r"[a-zA-Z0-9]+", directive) if len(w) >= 2]
                            if is_pure_stop or not directive:
                                print(f"[Duplex Barge-In]: User requested silence ('{interrupted_text}'). Standing by.")
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue
                            if len(directive_words) < 2:
                                print(f"[Duplex Barge-In Ignored]: Fragment/echo '{interrupted_text}' too short to dispatch.")
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue

                            # User interrupted with an addressed new instruction
                            print(f"[Duplex Barge-In Executing]: Routing new directive: '{directive}'")
                            fast_reply = None
                            try:
                                from backend.core.fast_path_router import try_fast_path_os_dispatch
                                fast_res = try_fast_path_os_dispatch(directive)
                                if fast_res is not None:
                                    fast_reply = fast_res.get("reply")
                            except Exception:
                                pass

                            if fast_reply:
                                _DUPLEX_STATE = "SPEAKING"
                                speak_aloud(fast_reply)
                            else:
                                _DUPLEX_STATE = "THINKING"
                                res = dispatch_unleash_executive_action(directive)
                                reply = (res or {}).get("reply", "Standing by.")
                                _DUPLEX_STATE = "SPEAKING"
                                speak_aloud(reply)
                        continue
                    except sr.WaitTimeoutError:
                        # Assistant still speaking, user hasn't spoken yet
                        continue
                    except Exception:
                        time.sleep(0.1)
                        continue
                    finally:
                        recognizer.energy_threshold = saved_thresh
                        recognizer.dynamic_energy_threshold = saved_dyn

                # ================================================================
                # STANDALONE WAKE-WORD DETECTION PROTOCOL:
                # ================================================================
                # Prevent dynamic drift from calibrating threshold above normal speaking volume
                recognizer.energy_threshold = min(300.0, max(45.0, float(recognizer.energy_threshold)))
                _DUPLEX_STATE = "LISTENING" if (_BRAINSTORM_ACTIVE or time.monotonic() < _FOLLOWUP_LISTEN_UNTIL) else "IDLE"
                try:
                    audio = recognizer.listen(source, timeout=2.5, phrase_time_limit=20.0)
                except sr.WaitTimeoutError:
                    continue
                except Exception:
                    time.sleep(0.3)
                    continue

                if stop_event is not None and stop_event.is_set():
                    break

                # Fast acoustic wake-word gate (<20ms) — bypass during active follow-up or brainstorming
                in_direct_window = _BRAINSTORM_ACTIVE or (time.monotonic() < _FOLLOWUP_LISTEN_UNTIL)
                if not in_direct_window and not _openwakeword_acoustic_gate(audio, wake_words):
                    continue

                # Transcribe phrase locally/lightweight
                try:
                    text = transcribe_audio_local_or_cloud(recognizer, audio).lower().strip()
                    if not text:
                        continue

                    print(f"[WakeWord Heard]: '{text}'")

                    # Active continuous brainstorming / pair-programming mode (no wake word required)
                    if _BRAINSTORM_ACTIVE:
                        _DUPLEX_STATE = _handle_brainstorm_utterance(text, wake_words)
                        continue

                    # Active voice follow-up / HIL confirmation window (only valid while HIL approval is pending)
                    if time.monotonic() < _FOLLOWUP_LISTEN_UNTIL:
                        with _APPROVAL_LOCK:
                            has_pending_hil = _PENDING_VOICE_APPROVAL is not None
                        if not has_pending_hil:
                            _FOLLOWUP_LISTEN_UNTIL = 0.0
                        else:
                            hil_reply = _handle_pending_voice_approval(text)
                            if hil_reply is not None:
                                print(f"[Voice HIL]: '{hil_reply}'")
                                _DUPLEX_STATE = "SPEAKING"
                                speak_aloud(hil_reply)
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue
                            matched_word, command_part = match_wake_word(text, wake_words)
                            followup_cmd = command_part if matched_word else text
                            if followup_cmd:
                                print(f"[Voice Follow-Up Direct]: '{followup_cmd}'")
                                if on_wake_callback:
                                    on_wake_callback(followup_cmd)
                                else:
                                    handle_wake_activation(followup_cmd, recognizer, source)
                                _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"
                                continue

                    # Mute laptop wake-word speaker while user is actively talking on the Unleash phone app
                    try:
                        from backend.api.mobile_router import is_mobile_call_active
                        if is_mobile_call_active():
                            print("[WakeWord]: Suppressed (active phone call — answering on phone only).")
                            _DUPLEX_STATE = "IDLE"
                            continue
                    except Exception:
                        pass

                    matched_word, command_part = match_wake_word(text, wake_words)
                    if matched_word:
                        print(f"[WakeWord Detected]: Matched '{matched_word}'! Command: '{command_part}'")
                        _DUPLEX_STATE = "LISTENING"

                        try:
                            if on_wake_callback:
                                on_wake_callback(command_part)
                            else:
                                handle_wake_activation(command_part, recognizer, source)
                        except Exception as wake_exc:
                            print(f"[WakeWord Directive Error]: {wake_exc}")

                        _DUPLEX_STATE = "LISTENING" if _BRAINSTORM_ACTIVE else "IDLE"

                except sr.UnknownValueError:
                    pass
                except sr.RequestError:
                    time.sleep(1.0)
                except Exception:
                    time.sleep(0.3)
    finally:
        global _MIC_ENERGY
        if _BRAINSTORM_ACTIVE:
            stop_brainstorm_session(reason="listener_exit")
        if _LISTENER_THREAD is None or _LISTENER_THREAD is threading.current_thread():
            _IS_LISTENING = False
            _DUPLEX_STATE = "IDLE"
            _MIC_ENERGY = 0.0
            try:
                from backend.core.audio_aec import stop_aec_loopback
                stop_aec_loopback()
            except Exception:
                pass
        print("[WakeWord]: Background Listener stopped.")


def _fallback_voice_reply(text: str) -> str:
    """Routes general conversational voice queries through privacy-aware LLM when executive actions don't match."""
    try:
        from backend.core.privacy_mode import is_frontier_allowed
        if is_frontier_allowed():
            from backend.core.gemini_client import gemini_available, _call_gemini
            if gemini_available():
                ans = _call_gemini(
                    f"Answer concisely in 1-2 natural spoken sentences for a desktop voice assistant:\nUser: {text}"
                )
                if ans and ans.strip():
                    return ans.strip()
    except Exception:
        pass
    for _attempt in range(2):
        try:
            import urllib.request
            payload = json.dumps({
                "model": "unleash-qlora:latest",
                "messages": [
                    {"role": "system", "content": "Answer concisely in 1-2 natural spoken sentences with no markdown."},
                    {"role": "user", "content": text},
                ],
                "stream": False,
                "options": {"temperature": 0.4, "num_predict": 140},
            }).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:11434/api/chat",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                content = (data.get("message") or {}).get("content", "").strip()
                if content:
                    return content
            break
        except Exception:
            if _attempt == 0:
                try:
                    from backend.scripts.launch_app_silent import ensure_ollama_running
                    if ensure_ollama_running(wait_secs=5.0):
                        continue
                except Exception:
                    pass
            break
    return "Directive noted, though my reasoning engine is currently offline."


def dispatch_complex_background_task(text: str) -> str:
    """Runs multi-step agentic tasks asynchronously with live daemon progress tracking."""
    task_id = None
    try:
        from backend.core.task_daemon import spawn_daemon_task, _update_task_row
        t_rec = spawn_daemon_task(
            title=text[:72],
            description=text,
            steps=["Planning directive", "Executing agentic workflow", "Summarizing result"],
            simulate=False,
        )
        task_id = t_rec.get("task_id") if isinstance(t_rec, dict) else None
    except Exception:
        _update_task_row = None

    def _runner():
        global _DUPLEX_STATE
        try:
            from backend.core.agent_engine import run_agentic_react_loop
            env_agent_model = os.environ.get("UNLEASH_AGENT_MODEL", "").strip()
            model_name = (env_agent_model or _get_active_voice_model() or "unleash-qlora:latest").strip()

            res = run_agentic_react_loop(model=model_name, user_prompt=text, max_steps=12)
            summary = ""
            res_status = "success"
            if isinstance(res, dict):
                summary = (res.get("reply") or res.get("final_answer") or "").strip()
                if res.get("status") == "error" or res.get("error"):
                    res_status = "failed"
                elif res.get("confirmation_required") or "approval" in summary.lower() or "action required" in summary.lower():
                    res_status = "awaiting_approval"

            task_result_json = json.dumps({
                "status": res_status,
                "summary": summary[:600],
                "model": model_name,
            }, ensure_ascii=False)
            if task_id and _update_task_row is not None:
                if res_status == "failed":
                    _update_task_row(task_id, status="failed", current_step="Stopped on error", result=task_result_json)
                elif res_status == "awaiting_approval":
                    _update_task_row(task_id, status="awaiting_approval", current_step="Awaiting confirmation", result=task_result_json)
                else:
                    _update_task_row(task_id, status="completed", progress=100.0, current_step="Complete", result=task_result_json)

            if res_status == "awaiting_approval":
                with _APPROVAL_LOCK:
                    global _PENDING_VOICE_APPROVAL
                    _PENDING_VOICE_APPROVAL = {
                        "task_id": task_id,
                        "prompt": text,
                        "model": model_name,
                        "pending_action": res.get("pending_action") if isinstance(res, dict) else None,
                        "payload": res.get("pending_payload") if isinstance(res, dict) else None,
                        "ts": time.time(),
                    }
                ask_msg = summary if (summary and len(summary) <= 220) else "I need your confirmation before completing that action. Should I go ahead?"
                _DUPLEX_STATE = "SPEAKING"
                speak_aloud(ask_msg)
                _open_voice_followup_window()
            elif summary:
                low_sum = summary.lower()
                if "reached step limit" in low_sum or "do not call any tool" in low_sum:
                    short_summary = "I couldn't finish that multi-step task within the step limit."
                else:
                    short_summary = summary[:240].replace("`", "")
                with _BRAINSTORM_LOCK:
                    if _BRAINSTORM_ACTIVE:
                        _BRAINSTORM_HISTORY.append({"role": "assistant", "content": short_summary})
                _DUPLEX_STATE = "SPEAKING"
                speak_aloud(short_summary)
        except Exception as e:
            print(f"[WakeWord Complex Task Error]: {e}")
            if task_id and _update_task_row is not None:
                _update_task_row(task_id, status="failed", current_step=str(e)[:80])
        finally:
            _DUPLEX_STATE = "IDLE"

    threading.Thread(target=_runner, daemon=True, name="UnleashVoiceComplexTask").start()
    return "On it. Running that task in the background now."


def handle_wake_activation(initial_command: str, recognizer, source):
    """Handles prompt playback and command execution when wake word fires."""
    global _DUPLEX_STATE
    send_desktop_notification("Voice Assistant Active", "Listening for your directive...")

    def _execute_directive(text: str):
        global _DUPLEX_STATE, _BRAINSTORM_LAST_ACTIVE
        _DUPLEX_STATE = "THINKING"
        reply = ""
        if _detect_brainstorm_enter(text):
            start_brainstorm_session()
            _append_brainstorm_turn("user", text)
            try:
                from backend.core.unleash_executive import dispatch_brainstorm_turn
                b_res = dispatch_brainstorm_turn(text, history=[], model=_get_active_voice_model())
                reply = (b_res or {}).get("reply") or "Live brainstorming mode is on. What are we looking at?"
            except Exception:
                reply = "Live brainstorming mode is on. Talk naturally without repeating my name."
            _append_brainstorm_turn("assistant", reply)
            _DUPLEX_STATE = "SPEAKING"
            try:
                print(f"[Brainstorm Enter Replying]: '{reply[:120]}'")
                speak_aloud(reply)
                deadline = time.monotonic() + 10.0
                while is_speaking() and time.monotonic() < deadline:
                    time.sleep(0.05)
                with _BRAINSTORM_LOCK:
                    _BRAINSTORM_LAST_ACTIVE = time.monotonic()
            finally:
                _DUPLEX_STATE = "LISTENING"
            return

        try:
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            fast_res = try_fast_path_os_dispatch(text)
            if isinstance(fast_res, dict) and fast_res.get("reply"):
                reply = fast_res["reply"]
        except Exception:
            pass

        if not reply:
            try:
                res = dispatch_unleash_executive_action(text, model=_get_active_voice_model())
                if isinstance(res, dict) and res.get("action") == "brainstorm_start":
                    if _detect_brainstorm_enter(text):
                        start_brainstorm_session()
                        _append_brainstorm_turn("user", text)
                        reply = res.get("reply") or "Live brainstorming mode is on."
                        _append_brainstorm_turn("assistant", reply)
                    else:
                        reply = _fallback_voice_reply(text)
                elif isinstance(res, dict) and res.get("reply"):
                    cand_r = str(res["reply"]).strip()
                    low_r = cand_r.lower()
                    if (
                        "not sure how to respond" not in low_r
                        and "couldn't find verified information" not in low_r
                    ):
                        reply = cand_r
            except Exception as e:
                print(f"[WakeWord Directive Error]: {e}")

        if not reply:
            reply = _fallback_voice_reply(text)

        _DUPLEX_STATE = "SPEAKING"
        try:
            print(f"[WakeWord Replying]: '{reply[:120]}'")
            speak_aloud(reply)
            # Only open wake-word-free follow-up when a pending HIL confirmation exists;
            # never open hot-mic follow-up just because a chatty reply ended with '?'
            with _APPROVAL_LOCK:
                has_pending = _PENDING_VOICE_APPROVAL is not None
            if has_pending:
                _open_voice_followup_window()
        finally:
            _DUPLEX_STATE = "IDLE"

    if initial_command and len(initial_command) > 2:
        # User spoke the directive in the same breath
        print(f"[WakeWord Processing Direct Command]: '{initial_command}'")
        _execute_directive(initial_command)
        return

    # Acknowledge and prompt user cleanly without clipping
    _DUPLEX_STATE = "SPEAKING"
    speak_aloud("Listening.")
    deadline = time.monotonic() + 2.0
    while is_speaking() and time.monotonic() < deadline:
        time.sleep(0.05)

    # Listen for directive
    _DUPLEX_STATE = "LISTENING"
    try:
        print("[WakeWord]: Awaiting your directive...")
        cmd_audio = recognizer.listen(source, timeout=6.0, phrase_time_limit=20.0)
        cmd_text = transcribe_audio_local_or_cloud(recognizer, cmd_audio)
        print(f"[WakeWord Directive Captured]: '{cmd_text}'")
        if cmd_text and not is_whisper_hallucination(cmd_text):
            _execute_directive(cmd_text)
    except Exception as e:
        print(f"[WakeWord Notice]: {e}")
    finally:
        if not _BRAINSTORM_ACTIVE:
            _DUPLEX_STATE = "IDLE"


_WAKEWORD_MUTEX_HANDLE = None


def _acquire_wakeword_os_mutex() -> bool:
    """Prevent duplicate wake-word listeners across multiple backend processes on Windows."""
    global _WAKEWORD_MUTEX_HANDLE
    if _WAKEWORD_MUTEX_HANDLE is not None:
        return True
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\UnleashUnleashWakeWordMutex")
        err = kernel32.GetLastError()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _WAKEWORD_MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def _release_wakeword_os_mutex() -> None:
    global _WAKEWORD_MUTEX_HANDLE
    if _WAKEWORD_MUTEX_HANDLE is not None and os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(_WAKEWORD_MUTEX_HANDLE)
        except Exception:
            pass
    _WAKEWORD_MUTEX_HANDLE = None


def start_native_wake_word_daemon(in_background: bool = True):
    """Starts the native OS wake-word listener thread."""
    global _LISTENER_THREAD, _STOP_EVENT
    if _LISTENER_THREAD and _LISTENER_THREAD.is_alive():
        if not _STOP_EVENT.is_set():
            print("[WakeWord]: Daemon is already running.")
            return
        # Wait briefly for a stopping previous thread to release the microphone before spawning a new one
        _LISTENER_THREAD.join(timeout=3.2)
    if not _acquire_wakeword_os_mutex():
        print("[WakeWord]: Another process already owns the wake-word mutex. Skipping duplicate listener.")
        return

    # Always bind a fresh stop_event so a stopping previous thread never cancels the new one
    _STOP_EVENT = threading.Event()
    _LISTENER_THREAD = threading.Thread(
        target=listen_for_wake_words,
        kwargs={"stop_event": _STOP_EVENT},
        daemon=True,
        name="UnleashNativeWakeWordThread"
    )
    _LISTENER_THREAD.start()
    print("[WakeWord]: Native Windows Wake Word Thread dispatched.")


def stop_native_wake_word_daemon():
    """Stops the native OS wake-word listener thread."""
    global _STOP_EVENT, _IS_LISTENING, _DUPLEX_STATE
    if _BRAINSTORM_ACTIVE:
        stop_brainstorm_session(reason="daemon_stop")
    _STOP_EVENT.set()
    _IS_LISTENING = False
    if _DUPLEX_STATE == "LISTENING":
        _DUPLEX_STATE = "IDLE"
    _release_wakeword_os_mutex()
    print("[WakeWord]: Stop signal dispatched.")


if __name__ == "__main__":
    print("Testing Native Unleash OS Wake Word Daemon. Say 'Hey Unleash' or 'Unleash'...")
    listen_for_wake_words()

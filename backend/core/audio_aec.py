"""
WASAPI Speaker Loopback + Pure-NumPy Acoustic Echo Cancellation (AEC).
Captures the default Windows speaker output via pyaudiowpatch and subtracts
aligned speaker playback from microphone PCM before Silero VAD & Whisper.
Gracefully no-ops on non-Windows or systems without a loopback endpoint.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Optional

import numpy as np


class LoopbackEchoMonitor:
    """Background WASAPI loopback reader maintaining a 16kHz mono speaker reference ring buffer."""

    def __init__(self, target_rate: int = 16000, max_seconds: float = 22.0) -> None:
        self.target_rate = target_rate
        self.max_samples = int(target_rate * max_seconds)
        self._lock = threading.Lock()
        self._ring: deque[float] = deque(maxlen=self.max_samples)
        self._speaker_rms: float = 0.0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def speaker_rms(self) -> float:
        return self._speaker_rms

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return self._active
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="UnleashWasapiLoopback")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self._active = False
        self._speaker_rms = 0.0

    def get_recent_reference(self, num_samples: int) -> np.ndarray:
        with self._lock:
            if not self._ring:
                return np.array([], dtype=np.float32)
            arr = np.fromiter(self._ring, dtype=np.float32)
        if len(arr) > num_samples:
            return arr[-num_samples:]
        return arr

    def _run_loop(self) -> None:
        try:
            import pyaudiowpatch as pyaudio
        except Exception:
            return

        pa = None
        stream = None
        try:
            pa = pyaudio.PyAudio()
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            if not default_speakers.get("isLoopbackDevice", False):
                for loopback in pa.get_loopback_device_info_generator():
                    if default_speakers["name"] in loopback["name"]:
                        default_speakers = loopback
                        break
                else:
                    return

            src_rate = int(default_speakers.get("defaultSampleRate", 48000))
            channels = max(1, int(default_speakers.get("maxInputChannels", 2)))
            chunk = max(256, int(src_rate * 0.04))  # 40ms frames

            stream = pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=src_rate,
                frames_per_buffer=chunk,
                input=True,
                input_device_index=default_speakers["index"],
            )
            self._active = True

            while not self._stop_event.is_set():
                raw = stream.read(chunk, exception_on_overflow=False)
                pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                if channels > 1:
                    pcm = pcm.reshape(-1, channels).mean(axis=1)
                if src_rate != self.target_rate and len(pcm) > 1:
                    new_len = max(1, int(round(len(pcm) * (self.target_rate / float(src_rate)))))
                    x_old = np.linspace(0.0, 1.0, len(pcm), endpoint=False)
                    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
                    pcm = np.interp(x_new, x_old, pcm).astype(np.float32)

                rms = float(np.sqrt(np.mean(pcm * pcm))) if len(pcm) else 0.0
                self._speaker_rms = 0.6 * rms + 0.4 * self._speaker_rms
                with self._lock:
                    self._ring.extend(pcm.tolist())
        except Exception:
            self._active = False
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if pa is not None:
                    pa.terminate()
            except Exception:
                pass
            self._active = False


_GLOBAL_LOOPBACK = LoopbackEchoMonitor(max_seconds=120.0)


def start_aec_loopback() -> bool:
    return _GLOBAL_LOOPBACK.start()


def stop_aec_loopback() -> None:
    _GLOBAL_LOOPBACK.stop()


def get_recent_speaker_audio_f32(seconds: float = 90.0) -> Optional[np.ndarray]:
    """Returns recent 16kHz float32 speaker loopback audio if active and non-empty."""
    if not _GLOBAL_LOOPBACK.is_active:
        return None
    n = max(1600, int(_GLOBAL_LOOPBACK.target_rate * float(seconds)))
    ref = _GLOBAL_LOOPBACK.get_recent_reference(n)
    if ref is None or len(ref) < 3200:
        return None
    return ref


def cancel_speaker_echo(mic_samples: np.ndarray, sample_rate: int = 16000) -> np.ndarray:
    """
    Aligns recent WASAPI speaker loopback audio with mic_samples via cross-correlation
    and subtracts scaled speaker echo. Returns mic_samples unchanged if loopback is inactive.
    """
    if len(mic_samples) < 320 or not _GLOBAL_LOOPBACK.is_active:
        return mic_samples

    max_lag = int(sample_rate * 0.16)  # +/- 160ms acoustic propagation window
    ref = _GLOBAL_LOOPBACK.get_recent_reference(len(mic_samples) + max_lag)
    if len(ref) < len(mic_samples):
        return mic_samples

    ref_tail = ref[-len(mic_samples):]
    ref_rms = float(np.sqrt(np.mean(ref_tail * ref_tail)))
    if ref_rms < 0.003:
        return mic_samples  # Speakers are quiet; nothing to cancel

    # Coarse lag search at 4x decimation for fast O(N) alignment
    step = 4
    m_ds = mic_samples[::step]
    r_ds = ref[::step]
    if len(r_ds) < len(m_ds):
        return mic_samples

    corr = np.correlate(r_ds, m_ds, mode="valid")
    if len(corr) == 0:
        return mic_samples
    best_idx = int(np.argmax(np.abs(corr))) * step
    if best_idx + len(mic_samples) > len(ref):
        return mic_samples

    aligned_ref = ref[best_idx: best_idx + len(mic_samples)]
    denom = float(np.dot(aligned_ref, aligned_ref)) + 1e-8
    alpha = float(np.dot(mic_samples, aligned_ref)) / denom
    # Clamp coupling gain to realistic acoustic speaker-to-mic range
    alpha = max(-1.5, min(1.5, alpha))
    if abs(alpha) < 0.02:
        return mic_samples

    cleaned = (mic_samples - alpha * aligned_ref).astype(np.float32)
    return np.clip(cleaned, -1.0, 1.0)

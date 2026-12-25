"""
Zero-Disk Shared-Memory (SHM) Screen Capture for Unleash-Agent.

Captures desktop frames straight into a reusable `multiprocessing.shared_memory`
RAM buffer (no temporary PNG/JPEG writes on SSD). Includes a fast `visual_delta_pct`
change detector so vision/OCR fallback only fires when the screen actually changed.
"""

from __future__ import annotations

import io
import threading
import time
from multiprocessing import shared_memory
from typing import Any, Dict, Optional, Tuple

_SHM_LOCK = threading.RLock()
_SHM_BUF: Optional[shared_memory.SharedMemory] = None
_SHM_CAPACITY = 0
_FRAME_META: Dict[str, Any] = {
    "seq": 0,
    "width": 0,
    "height": 0,
    "channels": 3,
    "size_bytes": 0,
    "ts": 0.0,
    "shm_name": None,
}
_LAST_SAMPLE_BYTES: Optional[bytes] = None


def _ensure_shm(needed_bytes: int) -> shared_memory.SharedMemory:
    global _SHM_BUF, _SHM_CAPACITY
    if _SHM_BUF is not None and _SHM_CAPACITY >= needed_bytes:
        return _SHM_BUF
    if _SHM_BUF is not None:
        try:
            _SHM_BUF.close()
            _SHM_BUF.unlink()
        except Exception:
            pass
        _SHM_BUF = None
        _SHM_CAPACITY = 0
    cap = max(needed_bytes, 4 * 1024 * 1024)
    _SHM_BUF = shared_memory.SharedMemory(create=True, size=cap)
    _SHM_CAPACITY = cap
    return _SHM_BUF


def cleanup_shm() -> None:
    """Releases and unlinks the shared-memory frame buffer cleanly."""
    global _SHM_BUF, _SHM_CAPACITY, _LAST_SAMPLE_BYTES
    with _SHM_LOCK:
        if _SHM_BUF is not None:
            try:
                _SHM_BUF.close()
                _SHM_BUF.unlink()
            except Exception:
                pass
            _SHM_BUF = None
            _SHM_CAPACITY = 0
        _LAST_SAMPLE_BYTES = None
        _FRAME_META.update({"width": 0, "height": 0, "size_bytes": 0, "shm_name": None})


def compute_visual_delta_pct(prev_bytes: Optional[bytes], curr_bytes: bytes, stride: int = 256) -> float:
    """Fast subsampled byte-delta percentage (0.0–100.0) without heavy numpy/disk ops."""
    if not prev_bytes or not curr_bytes or len(prev_bytes) != len(curr_bytes):
        return 100.0
    total = 0
    changed = 0
    step = max(1, int(stride))
    for i in range(0, len(curr_bytes), step):
        total += 1
        if abs(curr_bytes[i] - prev_bytes[i]) > 8:
            changed += 1
    return round((changed / max(1, total)) * 100.0, 2)


def capture_frame_to_shm(region: Optional[Tuple[int, int, int, int]] = None) -> Dict[str, Any]:
    """
    Captures a desktop frame straight into RAM shared memory (zero disk I/O).
    Returns compact metadata including `visual_delta_pct` vs the prior frame.
    """
    global _LAST_SAMPLE_BYTES
    t0 = time.perf_counter()
    from PIL import ImageGrab

    img = ImageGrab.grab(bbox=region) if region else ImageGrab.grab()
    rgb = img.convert("RGB")
    raw = rgb.tobytes()
    size_bytes = len(raw)

    with _SHM_LOCK:
        shm = _ensure_shm(size_bytes)
        shm.buf[:size_bytes] = raw
        curr_sample = raw[::256]
        delta_pct = compute_visual_delta_pct(_LAST_SAMPLE_BYTES, curr_sample, stride=1)
        _LAST_SAMPLE_BYTES = curr_sample
        seq = int(_FRAME_META["seq"]) + 1
        _FRAME_META.update({
            "seq": seq,
            "width": rgb.width,
            "height": rgb.height,
            "channels": 3,
            "size_bytes": size_bytes,
            "ts": time.time(),
            "shm_name": shm.name,
        })
        return {
            "status": "success",
            "zero_disk": True,
            "seq": seq,
            "width": rgb.width,
            "height": rgb.height,
            "size_bytes": size_bytes,
            "shm_name": shm.name,
            "visual_delta_pct": delta_pct,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


def read_shm_frame_jpeg(max_width: int = 1280, quality: int = 68, capture_new: bool = True) -> bytes:
    """Returns JPEG bytes directly from RAM shared memory (zero disk I/O)."""
    if capture_new or int(_FRAME_META.get("size_bytes", 0)) == 0:
        capture_frame_to_shm()

    from PIL import Image
    with _SHM_LOCK:
        if _SHM_BUF is None or int(_FRAME_META["size_bytes"]) <= 0:
            raise RuntimeError("No frame in shared memory.")
        w = int(_FRAME_META["width"])
        h = int(_FRAME_META["height"])
        sz = int(_FRAME_META["size_bytes"])
        raw = bytes(_SHM_BUF.buf[:sz])

    img = Image.frombytes("RGB", (w, h), raw)
    if max_width > 0 and img.width > max_width:
        ratio = float(max_width) / float(img.width)
        img = img.resize((max_width, int(round(img.height * ratio))))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(quality))
    return buf.getvalue()


def shm_capture_status() -> Dict[str, Any]:
    with _SHM_LOCK:
        return {
            "active": _SHM_BUF is not None,
            "capacity_bytes": _SHM_CAPACITY,
            "zero_disk": True,
            **dict(_FRAME_META),
        }

"""
Deterministic Video & Audio Media Editing Tool for Unleash-Agent.
Uses system `ffmpeg` if on PATH, or falls back seamlessly to bundled `imageio_ffmpeg`.
All input/output paths pass through `resolve_safe_project_path` to enforce workspace/OS security.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Optional


def resolve_ffmpeg_executable() -> Optional[str]:
    """Returns path to ffmpeg executable via system PATH or bundled imageio_ffmpeg."""
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return str(exe)
    except Exception:
        pass
    return None


def _run_ffmpeg(cmd: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess:
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=cflags,
    )


def _probe_stream_info(ffmpeg_exe: str, input_path: Path) -> Dict[str, Any]:
    """Parses duration, resolution, fps, and audio presence via `ffmpeg -i` stderr."""
    proc = _run_ffmpeg([ffmpeg_exe, "-hide_banner", "-i", str(input_path)], timeout=20.0)
    stderr = proc.stderr or ""
    info: Dict[str, Any] = {
        "file_path": str(input_path),
        "size_bytes": input_path.stat().st_size if input_path.exists() else 0,
        "has_video": False,
        "has_audio": "Audio:" in stderr,
    }
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if m_dur:
        hrs, mins, secs = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
        info["duration_sec"] = round(hrs * 3600 + mins * 60 + secs, 3)

    m_vid = re.search(r"Video:\s*([^,\s]+).*?,\s*(\d{2,5})x(\d{2,5})", stderr)
    if m_vid:
        info["has_video"] = True
        info["video_codec"] = m_vid.group(1)
        info["width"] = int(m_vid.group(2))
        info["height"] = int(m_vid.group(3))

    m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", stderr)
    if m_fps:
        info["fps"] = float(m_fps.group(1))
    return info


def _build_default_output_path(in_path: Path, operation: str, ext_override: Optional[str] = None) -> Path:
    suffix = ext_override if ext_override else (in_path.suffix or ".mp4")
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    return in_path.with_name(f"{in_path.stem}_{operation}{suffix}")


def edit_media(
    project_name: str,
    operation: str,
    input_path: str,
    resolve_path_fn: Callable[[str, str], Path],
    output_path: Optional[str] = None,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    speed_factor: Optional[float] = None,
    audio_format: str = "mp3",
) -> Dict[str, Any]:
    """
    Executes safe, deterministic media operations:
    - probe: Inspect duration, resolution, codecs, and audio track presence
    - trim: Cut clip between start_sec and end_sec / duration_sec
    - crop_vertical: Center-crop landscape video to 9:16 Reels/Shorts aspect ratio
    - speed: Adjust playback speed via speed_factor (e.g. 1.5, 2.0, 0.75)
    - extract_audio: Export audio stream to mp3 / wav / m4a
    - mute: Strip audio track cleanly
    - convert: Transcode video to clean H.264/yuv420p MP4 (or requested extension)
    """
    ffmpeg_exe = resolve_ffmpeg_executable()
    if not ffmpeg_exe:
        return {"status": "error", "error": "Neither system ffmpeg nor imageio_ffmpeg is available."}

    op = str(operation or "probe").strip().lower()
    in_p = resolve_path_fn(project_name, input_path)
    if not in_p.exists() or not in_p.is_file():
        return {"status": "error", "error": f"Input media file not found: {in_p}"}

    if op == "probe":
        info = _probe_stream_info(ffmpeg_exe, in_p)
        return {"status": "success", "operation": "probe", **info}

    ext_ovr = audio_format if op == "extract_audio" else (".mp4" if op == "convert" and not output_path else None)
    out_p = resolve_path_fn(project_name, output_path) if output_path else _build_default_output_path(in_p, op, ext_ovr)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    probe = _probe_stream_info(ffmpeg_exe, in_p)
    cmd = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error"]

    if op == "trim":
        if start_sec is not None and float(start_sec) > 0:
            cmd.extend(["-ss", str(float(start_sec))])
        cmd.extend(["-i", str(in_p)])
        if duration_sec is not None and float(duration_sec) > 0:
            cmd.extend(["-t", str(float(duration_sec))])
        elif end_sec is not None and float(end_sec) > float(start_sec or 0.0):
            cmd.extend(["-t", str(float(end_sec) - float(start_sec or 0.0))])
        cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast"])
        if probe.get("has_audio"):
            cmd.extend(["-c:a", "aac"])
        cmd.append(str(out_p))

    elif op in ("crop_vertical", "crop_9_16", "vertical"):
        cmd.extend(["-i", str(in_p), "-vf", "crop=trunc(ih*9/16/2)*2:ih", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast"])
        if probe.get("has_audio"):
            cmd.extend(["-c:a", "copy"])
        cmd.append(str(out_p))

    elif op == "speed":
        spd = max(0.25, min(4.0, float(speed_factor or 1.5)))
        v_pts = round(1.0 / spd, 6)
        cmd.extend(["-i", str(in_p), "-vf", f"setpts={v_pts}*PTS", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast"])
        if probe.get("has_audio"):
            # atempo supports [0.5 .. 2.0] per filter stage; chain when outside range
            if spd > 2.0:
                a_flt = f"atempo=2.0,atempo={round(spd / 2.0, 4)}"
            elif spd < 0.5:
                a_flt = f"atempo=0.5,atempo={round(spd / 0.5, 4)}"
            else:
                a_flt = f"atempo={spd}"
            cmd.extend(["-af", a_flt, "-c:a", "aac"])
        cmd.append(str(out_p))

    elif op == "extract_audio":
        if not probe.get("has_audio"):
            return {"status": "error", "error": f"No audio stream found in {in_p.name}."}
        cmd.extend(["-i", str(in_p), "-vn", str(out_p)])

    elif op == "mute":
        cmd.extend(["-i", str(in_p), "-an", "-c:v", "copy", str(out_p)])

    elif op == "convert":
        cmd.extend(["-i", str(in_p), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast"])
        if probe.get("has_audio"):
            cmd.extend(["-c:a", "aac"])
        cmd.append(str(out_p))

    else:
        return {
            "status": "error",
            "error": f"Unknown media_edit operation '{op}'. Supported: probe, trim, crop_vertical, speed, extract_audio, mute, convert.",
        }

    proc = _run_ffmpeg(cmd, timeout=180.0)
    if proc.returncode != 0 or not out_p.exists():
        return {"status": "error", "operation": op, "error": (proc.stderr or "ffmpeg failed").strip()[:400]}

    out_info = _probe_stream_info(ffmpeg_exe, out_p)
    return {
        "status": "success",
        "operation": op,
        "output_path": str(out_p),
        "media_info": out_info,
    }

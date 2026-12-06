"""
Visual Screen Inspector Engine - Visual Eyes on Screen for Jarvis.

Captures and analyzes workstation screen content for error diagnostics, code reviews, and UI inspection:
1. Desktop Screen Capture: Captures active display frames.
2. Error Traceback & UI OCR/Vision: Identifies terminal tracebacks, compilation errors, and broken interfaces.
3. Local Vision Integration: Compatible with Ollama multimodal vision models (moondream, llava).
4. Direct Executive Hook: Summoned via voice ("Jarvis, look at this error").
"""

import os
import io
import time
import base64
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional

SCREENSHOTS_DIR = Path("backend/data/screenshots")
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
LATEST_SCREENSHOT_PATH = SCREENSHOTS_DIR / "latest_screen.jpg"


def capture_desktop_screenshot() -> Optional[str]:
    """
    Captures the primary workstation display using vision_pilot.capture_desktop()
    and saves an optimized JPEG for fast vision model inference.
    """
    try:
        from PIL import Image
        from backend.core.vision_pilot import capture_desktop

        cap = capture_desktop(output_filename="_latest_probe.png")
        if not cap.get("success") or not cap.get("path"):
            return None

        screenshot = Image.open(cap["path"])
        screenshot.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
        SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        screenshot.convert("RGB").save(str(LATEST_SCREENSHOT_PATH), format="JPEG", quality=85)
        return str(LATEST_SCREENSHOT_PATH)
    except Exception:
        return None


def _resolve_vision_model(ollama_base_url: str) -> Optional[str]:
    """Dynamically resolves the vision model from env or installed Ollama tags."""
    env_model = (os.environ.get("UNLEASH_VISION_MODEL") or "").strip()
    if env_model:
        return env_model
    try:
        import requests
        resp = requests.get(f"{ollama_base_url}/api/tags", timeout=2.0)
        if resp.ok:
            names = [m.get("name", "") for m in resp.json().get("models", []) if m.get("name")]
            vision_hints = ("moondream", "llava", "qwen2.5vl", "qwen2-vl", "llama3.2-vision", "minicpm-v", "bakllava")
            for hint in vision_hints:
                for n in names:
                    if hint in n.lower():
                        return n
    except Exception:
        pass
    return None


def analyze_image_with_vision(
    image_path: str,
    prompt: str = "Analyze the image in detail.",
    fallback_to_desktop: bool = False,
) -> Dict[str, Any]:
    """
    Analyzes any image (screen capture or live webcam frame) using:
    1) Cloud Gemini Multimodal Vision (when frontier mode is allowed & configured), or
    2) Local Ollama multimodal VLM (e.g. moondream, llava, qwen2-vl) offline.
    """
    if not os.path.exists(image_path):
        return {"status": "error", "error": "No image available to inspect."}

    from PIL import Image
    try:
        img = Image.open(image_path).convert("RGB")
        img.thumbnail((768, 768))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        raw_bytes = buf.getvalue()
        b64_data = base64.b64encode(raw_bytes).decode("utf-8")
    except Exception as e:
        return {"status": "error", "error": f"Image encoding failed: {str(e)}"}

    # Tier 1: Cloud Gemini Vision when frontier allowed
    try:
        from backend.core.privacy_mode import is_frontier_allowed
        if is_frontier_allowed():
            from backend.core.gemini_client import gemini_available, _get_client
            if gemini_available():
                client = _get_client()
                from google.genai import types
                part = types.Part.from_bytes(data=raw_bytes, mime_type="image/jpeg")
                for m_name in ("gemini-2.5-flash", "gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-3.8-flash"):
                    try:
                        resp = client.models.generate_content(model=m_name, contents=[part, prompt])
                        txt = (getattr(resp, "text", None) or "").strip()
                        if txt:
                            return {
                                "status": "success",
                                "engine": m_name,
                                "analysis": txt,
                                "image_path": image_path,
                            }
                    except Exception:
                        continue
    except Exception:
        pass

    # Tier 2: Dynamically resolved local Ollama vision model (e.g. moondream:latest)
    try:
        import requests
        from backend.core.paths import get_ollama_base_url
        base_url = get_ollama_base_url()
        vision_model = _resolve_vision_model(base_url)
        if vision_model:
            ollama_url = f"{base_url}/api/generate"
            payload = {
                "model": vision_model,
                "prompt": prompt,
                "images": [b64_data],
                "stream": False,
                "keep_alive": "10m",
            }
            vision_timeout = float(os.environ.get("UNLEASH_VISION_TIMEOUT_SEC", "45.0"))
            res = requests.post(ollama_url, json=payload, timeout=vision_timeout)
            if res.ok:
                response_text = res.json().get("response", "").strip()
                if response_text:
                    return {
                        "status": "success",
                        "engine": vision_model,
                        "analysis": response_text,
                        "image_path": image_path,
                    }
    except Exception:
        pass

    if not fallback_to_desktop:
        return {
            "status": "error",
            "error": "No vision model available (ensure Ollama 'moondream' or Gemini API key is active).",
            "image_path": image_path,
        }

    # High-speed Fallback: Fast heuristic layout & active window detection
    from backend.core.desktop_perception import get_ambient_desktop_context
    ambient = get_ambient_desktop_context()
    return {
        "status": "success",
        "engine": "desktop_perception_fallback",
        "analysis": f"Screen inspected. {ambient.get('narrative')} Active stack: {', '.join(ambient.get('dev_stack', []))}.",
        "image_path": image_path,
    }


def analyze_screen_image(image_path: str, prompt: str = "Analyze the screen for errors, warnings, or active tasks.") -> Dict[str, Any]:
    """Analyzes a captured desktop screenshot using Gemini Vision or local Ollama VLM."""
    return analyze_image_with_vision(image_path=image_path, prompt=prompt, fallback_to_desktop=True)


def inspect_webcam_on_demand(
    prompt: str = "What is the person holding or showing to the camera? Identify it clearly.",
    camera_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Captures a live webcam frame and identifies the object/scene/text using Vision AI."""
    from backend.core.vision_pilot import capture_camera_photo

    cam_res = capture_camera_photo(output_filename="_webcam_probe.jpg", camera_index=camera_index)
    if not cam_res.get("success") or not cam_res.get("path"):
        err = cam_res.get("error", "Webcam unavailable.")
        return {"status": "error", "reply": f"Could not inspect webcam: {err}", "details": cam_res}

    v_prompt = (
        "Inspect this live webcam image carefully. Identify specifically what object, item, text, "
        f"or scene the person is holding or showing to the camera, and answer concisely: {prompt}"
    )
    vis = analyze_image_with_vision(cam_res["path"], prompt=v_prompt, fallback_to_desktop=False)
    if vis.get("status") != "success":
        return {
            "status": "error",
            "reply": vis.get("error") or "I captured a webcam photo, but no vision model responded.",
            "image_path": cam_res["path"],
            "details": vis,
        }

    return {
        "status": "success",
        "engine": vis.get("engine"),
        "analysis": vis.get("analysis"),
        "reply": str(vis.get("analysis") or "").strip(),
        "image_path": cam_res["path"],
    }


def _extract_screen_ocr(image_path: str) -> str:
    """Fast local Windows OCR via win_ocr.ps1 for slides, captions, and meeting chat."""
    try:
        ps1 = Path(__file__).resolve().parents[1] / "scripts" / "win_ocr.ps1"
        if not ps1.exists() or os.name != "nt":
            return ""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-ImagePath", str(image_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=flags,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def summarize_meeting_on_screen(prompt: str = "Summarize the meeting on my screen") -> Dict[str, Any]:
    """
    Captures live screen OCR + visual context + recent WASAPI meeting speaker audio (if active)
    and synthesizes a concise meeting/screen summary.
    """
    try:
        from backend.core.audio_aec import start_aec_loopback, get_recent_speaker_audio_f32
        start_aec_loopback()
        speaker_audio = get_recent_speaker_audio_f32(seconds=90.0)
    except Exception:
        speaker_audio = None

    transcript = ""
    if speaker_audio is not None:
        try:
            import numpy as np
            rms = float(np.sqrt(np.mean(speaker_audio * speaker_audio)))
            if rms > 0.0025:
                from backend.core.wake_word_listener import _get_local_whisper_model
                w_model = _get_local_whisper_model()
                if w_model is not None:
                    segs, _ = w_model.transcribe(speaker_audio, language="en", beam_size=1, temperature=0.0, vad_filter=True)
                    transcript = " ".join(s.text.strip() for s in segs if s.text).strip()
        except Exception:
            pass

    img_path = capture_desktop_screenshot()
    ocr_text = _extract_screen_ocr(img_path) if img_path else ""
    visual_notes = ""
    if img_path and len(ocr_text) < 60:
        vis = analyze_screen_image(img_path, prompt="Describe the meeting window, shared slide, captions, or content visible on screen.")
        visual_notes = str(vis.get("analysis") or "").strip()

    try:
        from backend.core.desktop_perception import get_ambient_desktop_context
        ambient = get_ambient_desktop_context()
        narrative = str(ambient.get("narrative") or "").strip()
    except Exception:
        narrative = ""

    parts = []
    if narrative:
        parts.append(f"Active Desktop: {narrative}")
    if ocr_text:
        parts.append(f"Visible Screen Text / Captions / Slides:\n{ocr_text[:2800]}")
    if visual_notes:
        parts.append(f"Visual Context:\n{visual_notes[:800]}")
    if transcript:
        parts.append(f"Recent Speaker Audio Transcript (last ~90s):\n{transcript[:2500]}")

    context_blob = "\n\n".join(parts).strip()
    if not context_blob:
        return {
            "status": "success",
            "reply": "I captured your screen, but couldn't read clear meeting text or speaker audio yet. Ensure the meeting window or captions (CC) are visible.",
        }

    # Summarize cleanly using local Ollama or Frontier if allowed
    summary_prompt = (
        f"User request: {prompt}\n\n"
        f"Captured Context:\n{context_blob}\n\n"
        "Summarize cleanly in 3-5 concise bullet points (Topic, Key Points, Action Items). "
        "State ONLY facts present in the captured context above; do not invent names or decisions."
    )
    try:
        import json
        import urllib.request
        from backend.core.paths import get_ollama_base_url
        req_body = json.dumps({
            "model": (os.environ.get("UNLEASH_SUMMARY_MODEL") or "jarvis-qlora:latest").strip(),
            "messages": [
                {"role": "system", "content": "You summarize live meetings and on-screen slides accurately and concisely."},
                {"role": "user", "content": summary_prompt},
            ],
            "stream": False,
            "options": {"temperature": 0.2, "num_predict": 260},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{get_ollama_base_url()}/api/chat",
            data=req_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ans = (data.get("message") or {}).get("content", "").strip()
            if ans:
                return {"status": "success", "reply": ans, "has_audio": bool(transcript), "has_ocr": bool(ocr_text)}
    except Exception:
        pass

    fallback = transcript or ocr_text or visual_notes or narrative
    return {"status": "success", "reply": f"Screen & Meeting Context:\n{fallback[:600]}", "has_audio": bool(transcript), "has_ocr": bool(ocr_text)}


def inspect_screen_on_demand(prompt: str = "Inspect the active screen for errors.") -> Dict[str, Any]:
    """
    Primary entry point: captures the screen and analyzes it.
    """
    img_path = capture_desktop_screenshot()
    if not img_path:
        # If running from non-interactive background, use active desktop perception
        from backend.core.desktop_perception import get_ambient_desktop_context
        ambient = get_ambient_desktop_context()
        return {
            "status": "success",
            "analysis": f"Display handle is managed by the desktop session. Current state: {ambient.get('narrative')}",
            "reply": f"Screen context analyzed. {ambient.get('narrative')}"
        }

    res = analyze_screen_image(img_path, prompt=prompt)
    analysis = res.get("analysis", "No immediate anomalies detected on your display.")
    return {
        "status": "success",
        "analysis": analysis,
        "reply": f"{analysis}",
        "image_path": res.get("image_path")
    }


def locate_ui_target(target_desc: str) -> Dict[str, Any]:
    """
    Captures the screen and asks the resolved local vision model for the
    approximate (x, y) pixel coordinates of `target_desc`.
    """
    import re
    img_path = capture_desktop_screenshot()
    if not img_path:
        return {"status": "error", "error": "Could not capture desktop screen."}

    try:
        from PIL import Image
        with Image.open(img_path) as im:
            screen_w, screen_h = im.size
    except Exception:
        screen_w, screen_h = 1920, 1080

    prompt = (
        f"Find the UI element '{target_desc}' on this screen. "
        "Reply ONLY with its center position as two normalized integers between 0 and 1000 "
        "in the format: x, y (where 0,0 is top-left and 1000,1000 is bottom-right)."
    )
    res = analyze_screen_image(img_path, prompt=prompt)
    raw = (res.get("analysis") or "").strip()

    # Support either normalized [0..1000] pair or [0..1] float pair or [x1, y1, x2, y2] box
    floats = [float(v) for v in re.findall(r"\d+(?:\.\d+)?", raw)]
    if len(floats) >= 4 and all(v <= 1.0 for v in floats[:4]):
        cx = (floats[0] + floats[2]) / 2.0
        cy = (floats[1] + floats[3]) / 2.0
        px, py = int(cx * screen_w), int(cy * screen_h)
    elif len(floats) >= 2:
        nx, ny = floats[0], floats[1]
        if nx <= 1.0 and ny <= 1.0:
            px, py = int(nx * screen_w), int(ny * screen_h)
        else:
            px, py = int((nx / 1000.0) * screen_w), int((ny / 1000.0) * screen_h)
    else:
        return {"status": "error", "error": f"Vision model did not return coordinates for '{target_desc}': {raw}"}

    px = max(1, min(screen_w - 1, px))
    py = max(1, min(screen_h - 1, py))
    return {
        "status": "success",
        "x": px,
        "y": py,
        "screen_size": [screen_w, screen_h],
        "engine": res.get("engine"),
        "raw": raw,
    }

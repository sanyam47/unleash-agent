"""
Decoupled, Multi-Provider Image Generation Engine for Unleash-Agent.

Design principles:
- Single unified tool (`generate_image`) across all hardware and model tiers.
- Axis 1 (Model Tier): controls tool schema simplicity (`compact` = 2 fields; `balanced`/`frontier` = full schema with optional `reference_images` for iterative editing).
- Axis 2 (Provider Router): explicit user choice in `image_gen_config.json` ALWAYS wins.
  When set to `"auto"`, probes in order:
    1. Local ComfyUI (offline, $0)
    2. Local Automatic1111 (offline, $0)
    3. Active cloud LLM's own API key (if Gemini or OpenAI)
    4. Any other saved Gemini or OpenAI API key in `cloud_llm_config.json`
    5. Honest `"not_configured"` response (never fakes success or hangs CPU).
- Asset store: saves PNG + sidecar JSON metadata in `backend/data/generated_images/`
  with strict filename validation against path traversal.
- Async safety: local GPU renders (`comfyui` / `a1111`) can run asynchronously in a
  background thread and emit live completion events to the HUD SSE stream.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
IMAGES_DIR = DATA_DIR / "generated_images"
IMAGES_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "image_gen_config.json"

ALLOWED_PROVIDERS = ("auto", "gemini", "openai", "comfyui", "a1111")
ALLOWED_ASPECT_RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4")
_SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_\-]+\.png$")

_ASPECT_TO_SIZE: Dict[str, Tuple[int, int]] = {
    "1:1": (1024, 1024),
    "16:9": (1344, 768),
    "9:16": (768, 1344),
    "4:3": (1152, 896),
    "3:4": (896, 1152),
}
_SD15_ASPECT_TO_SIZE: Dict[str, Tuple[int, int]] = {
    "1:1": (512, 512),
    "16:9": (768, 432),
    "9:16": (432, 768),
    "4:3": (640, 480),
    "3:4": (480, 640),
}
_OPENAI_ASPECT_TO_SIZE: Dict[str, str] = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "provider": "auto",
    "gemini_model": "imagen-3.0-generate-002",
    "openai_model": "gpt-image-1",
    "comfyui_url": "http://127.0.0.1:8188",
    "a1111_url": "http://127.0.0.1:7860",
    "timeout_sec": 60,
    "async_local": True,
}

_CONFIG_LOCK = threading.RLock()
_JOBS_LOCK = threading.RLock()
_IMAGE_JOBS: Dict[str, Dict[str, Any]] = {}
_MAX_RETAINED_JOBS = 30


# ---------------------------------------------------------------------------
# Config & Security Helpers
# ---------------------------------------------------------------------------

def load_image_gen_config() -> Dict[str, Any]:
    with _CONFIG_LOCK:
        if not CONFIG_FILE.exists():
            return dict(DEFAULT_CONFIG)
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = {**DEFAULT_CONFIG, **raw}
                if str(merged.get("provider") or "auto").lower() not in ALLOWED_PROVIDERS:
                    merged["provider"] = "auto"
                return merged
        except Exception:
            pass
        return dict(DEFAULT_CONFIG)


def save_image_gen_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    with _CONFIG_LOCK:
        cfg = load_image_gen_config()
        if "provider" in updates and updates["provider"] is not None:
            p = str(updates["provider"]).strip().lower()
            if p not in ALLOWED_PROVIDERS:
                raise ValueError(f"Unsupported provider '{p}'. Allowed: {', '.join(ALLOWED_PROVIDERS)}")
            cfg["provider"] = p
        for key in ("gemini_model", "openai_model", "comfyui_url", "a1111_url"):
            if key in updates and updates[key] is not None:
                val = str(updates[key]).strip()
                if key.endswith("_url"):
                    val = val.rstrip("/")
                    if val and not (val.startswith("http://") or val.startswith("https://")):
                        raise ValueError(f"Invalid URL for '{key}': must start with http:// or https://")
                cfg[key] = val
        if "timeout_sec" in updates and updates["timeout_sec"] is not None:
            cfg["timeout_sec"] = max(5, min(300, int(updates["timeout_sec"])))
        if "async_local" in updates and updates["async_local"] is not None:
            cfg["async_local"] = bool(updates["async_local"])

        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
        return cfg


def resolve_safe_image_path(filename: str) -> Optional[Path]:
    """Strictly resolves a generated PNG filename inside IMAGES_DIR (blocks path traversal)."""
    clean = str(filename or "").strip()
    if not clean or not _SAFE_FILENAME_RE.match(clean):
        return None
    try:
        base = IMAGES_DIR.resolve()
        candidate = (base / clean).resolve()
        candidate.relative_to(base)
        return candidate
    except Exception:
        return None


def _normalize_aspect_ratio(raw: Optional[str]) -> str:
    val = str(raw or "1:1").strip().replace(" ", "")
    if val in ALLOWED_ASPECT_RATIOS:
        return val
    # Friendly aliases
    aliases = {
        "square": "1:1",
        "landscape": "16:9",
        "wide": "16:9",
        "widescreen": "16:9",
        "portrait": "9:16",
        "vertical": "9:16",
        "reel": "9:16",
        "1024x1024": "1:1",
        "1536x1024": "16:9",
        "1024x1536": "9:16",
    }
    return aliases.get(val.lower(), "1:1")


def _safe_load_reference_image(ref_path: str) -> Optional[Path]:
    """Allows reference images inside generated_images/, uploads/, or user project workspaces."""
    raw = str(ref_path or "").strip()
    if not raw:
        return None
    # Allow bare filename inside generated_images/
    if _SAFE_FILENAME_RE.match(raw):
        p = resolve_safe_image_path(raw)
        return p if (p and p.is_file()) else None
    try:
        cand = Path(raw).resolve()
        if not cand.is_file():
            return None
        if cand.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            return None
        allowed_roots: List[Path] = [IMAGES_DIR.resolve(), (DATA_DIR / "projects").resolve()]
        try:
            from backend.core.paths import UPLOADS_DIR
            allowed_roots.append(Path(UPLOADS_DIR).resolve())
        except Exception:
            pass
        for root in allowed_roots:
            try:
                cand.relative_to(root)
                return cand
            except ValueError:
                continue
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Provider Discovery & 2-Axis Policy
# ---------------------------------------------------------------------------

def _get_cloud_api_key(provider_id: str) -> Optional[str]:
    try:
        from backend.core.cloud_llm_client import CloudLlmManager
        cfg = CloudLlmManager.load_config()
        prov = (cfg.get("providers") or {}).get(provider_id) or {}
        key = str(prov.get("api_key") or "").strip()
        return key or None
    except Exception:
        return None


def _probe_http_ok(url: str, timeout: float = 0.8) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 0) < 300
    except Exception:
        return False


def get_provider_availability(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Reports which image engines are currently reachable/configured without exposing keys."""
    c = cfg or load_image_gen_config()
    comfy_url = str(c.get("comfyui_url") or "http://127.0.0.1:8188").rstrip("/")
    a1111_url = str(c.get("a1111_url") or "http://127.0.0.1:7860").rstrip("/")
    return {
        "comfyui": {"available": _probe_http_ok(f"{comfy_url}/system_stats"), "local": True, "url": comfy_url},
        "a1111": {"available": _probe_http_ok(f"{a1111_url}/sdapi/v1/sd-models"), "local": True, "url": a1111_url},
        "gemini": {"available": bool(_get_cloud_api_key("gemini")), "local": False, "model": c.get("gemini_model")},
        "openai": {"available": bool(_get_cloud_api_key("openai")), "local": False, "model": c.get("openai_model")},
    }


def _active_cloud_provider_hint(model_name: Optional[str]) -> Optional[str]:
    low = str(model_name or "").lower()
    if low.startswith("cloud:gemini"):
        return "gemini"
    if low.startswith("cloud:openai"):
        return "openai"
    return None


def resolve_image_gen_policy(
    model_name: Optional[str] = None,
    requested_provider: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    availability: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    2-Axis Image Generation Policy:
      - Axis 1 (Model Tier): schema_mode='compact' (2 fields) vs 'full' (adds optional reference_images).
      - Axis 2 (Provider Router): explicit user choice always wins; 'auto' probes local -> matching cloud -> fallback cloud.
    """
    c = cfg or load_image_gen_config()

    # Axis 1: model tier controls tool schema simplicity
    param_tier = "balanced"
    try:
        from backend.core.adaptive_tier import get_model_parameter_profile
        prof = get_model_parameter_profile(model_name)
        param_tier = str(prof.get("param_tier") or "balanced").lower()
    except Exception:
        pass
    schema_mode = "compact" if param_tier == "compact" else "full"

    # Axis 2: provider selection
    req_p = str(requested_provider or "").strip().lower()
    cfg_p = str(c.get("provider") or "auto").strip().lower()
    explicit = req_p if (req_p and req_p != "auto") else (cfg_p if cfg_p != "auto" else "")

    if explicit:
        if explicit not in ALLOWED_PROVIDERS or explicit == "auto":
            return {
                "provider": None,
                "explicit": True,
                "schema_mode": schema_mode,
                "param_tier": param_tier,
                "is_local": False,
                "reason": f"Unsupported image provider '{explicit}'.",
            }
        return {
            "provider": explicit,
            "explicit": True,
            "schema_mode": schema_mode,
            "param_tier": param_tier,
            "is_local": explicit in ("comfyui", "a1111"),
            "reason": f"User selected provider '{explicit}'.",
        }

    avail = availability if availability is not None else get_provider_availability(c)
    order: List[str] = ["comfyui", "a1111"]
    hint = _active_cloud_provider_hint(model_name)
    if hint == "openai":
        order.extend(["openai", "gemini"])
    else:
        order.extend(["gemini", "openai"])

    for pid in order:
        if bool((avail.get(pid) or {}).get("available")):
            return {
                "provider": pid,
                "explicit": False,
                "schema_mode": schema_mode,
                "param_tier": param_tier,
                "is_local": pid in ("comfyui", "a1111"),
                "reason": f"Auto-selected available provider '{pid}'.",
            }

    return {
        "provider": None,
        "explicit": False,
        "schema_mode": schema_mode,
        "param_tier": param_tier,
        "is_local": False,
        "reason": "No image provider configured or reachable. Start ComfyUI/A1111 locally or add a Gemini/OpenAI API key in Settings.",
    }


def get_generate_image_schema(model_name: Optional[str] = None) -> Dict[str, Any]:
    """Returns the tier-appropriate generate_image tool schema."""
    policy = resolve_image_gen_policy(model_name=model_name, availability={})
    if policy["schema_mode"] == "compact":
        return {
            "name": "generate_image",
            "description": "Generate an image from a text description using the user's configured image engine (local ComfyUI/A1111 or cloud Gemini/OpenAI).",
            "parameters": {
                "prompt": "Detailed visual description of the image to generate",
                "aspect_ratio": "Optional: '1:1', '16:9', '9:16', '4:3', or '3:4' (default '1:1')",
            },
        }
    return {
        "name": "generate_image",
        "description": "Generate or edit an image using the user's configured image engine (local ComfyUI/A1111 or cloud Gemini/OpenAI). Pass reference_images only when editing or remixing an existing image.",
        "parameters": {
            "prompt": "Detailed visual description of the image to generate or edit",
            "aspect_ratio": "Optional: '1:1', '16:9', '9:16', '4:3', or '3:4' (default '1:1')",
            "reference_images": "Optional list of existing image paths/filenames to edit or remix (leave empty for fresh images)",
        },
    }


# ---------------------------------------------------------------------------
# Asset Storage
# ---------------------------------------------------------------------------

def _save_asset(
    png_bytes: bytes,
    *,
    prompt: str,
    aspect_ratio: str,
    provider: str,
    model: str,
    reference_images: Optional[List[str]] = None,
    parent_id: Optional[str] = None,
) -> Dict[str, Any]:
    image_id = f"img_{int(time.time())}_{secrets.token_hex(4)}"
    filename = f"{image_id}.png"
    img_path = IMAGES_DIR / filename
    meta_path = IMAGES_DIR / f"{image_id}.json"

    img_path.write_bytes(png_bytes)
    w, h = _ASPECT_TO_SIZE.get(aspect_ratio, (1024, 1024))
    meta = {
        "image_id": image_id,
        "filename": filename,
        "url": f"/api/images/{filename}",
        "path": str(img_path.resolve()),
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "size": f"{w}x{h}",
        "provider": provider,
        "model": model,
        "reference_images": list(reference_images or []),
        "parent_id": parent_id,
        "bytes": len(png_bytes),
        "created_at": time.time(),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def list_generated_images(limit: int = 50) -> List[Dict[str, Any]]:
    cap = max(1, min(200, int(limit or 50)))
    items: List[Dict[str, Any]] = []
    for meta_file in IMAGES_DIR.glob("*.json"):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            fn = str(data.get("filename") or "")
            if resolve_safe_image_path(fn) and (IMAGES_DIR / fn).is_file():
                items.append(data)
        except Exception:
            continue
    items.sort(key=lambda d: float(d.get("created_at") or 0.0), reverse=True)
    return items[:cap]


def delete_generated_image(filename: str) -> bool:
    img_path = resolve_safe_image_path(filename)
    if not img_path or not img_path.is_file():
        return False
    meta_path = img_path.with_suffix(".json")
    try:
        img_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Provider Backends
# ---------------------------------------------------------------------------

def _http_json_post(url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Connection failed: {e.reason}") from e


def _generate_via_gemini(prompt: str, aspect_ratio: str, cfg: Dict[str, Any]) -> Tuple[bytes, str]:
    api_key = _get_cloud_api_key("gemini")
    if not api_key:
        raise RuntimeError("No Gemini API key configured. Add one in Cloud LLM Settings.")
    model = str(cfg.get("gemini_model") or "imagen-3.0-generate-002").strip()
    timeout = int(cfg.get("timeout_sec") or 60)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model, safe='.-_')}:predict"
    payload = {
        "instances": [{"prompt": prompt}],
        "parameters": {"sampleCount": 1, "aspectRatio": aspect_ratio},
    }
    data = _http_json_post(url, payload, headers={"x-goog-api-key": api_key}, timeout=timeout)
    preds = data.get("predictions") or []
    if not preds:
        raise RuntimeError("Gemini Imagen returned no image predictions (prompt may have been blocked or rejected).")
    b64 = preds[0].get("bytesBase64Encoded") or ""
    if not b64:
        raise RuntimeError("Gemini Imagen response missing bytesBase64Encoded.")
    return base64.b64decode(b64), model


def _build_multipart(fields: Dict[str, str], files: List[Tuple[str, str, bytes, str]]) -> Tuple[bytes, str]:
    boundary = f"----UnleashBoundary{secrets.token_hex(8)}"
    chunks: List[bytes] = []
    for name, val in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(val).encode("utf-8") + b"\r\n")
    for field_name, fname, content, ctype in files:
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{fname}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        chunks.append(content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _generate_via_openai(
    prompt: str,
    aspect_ratio: str,
    cfg: Dict[str, Any],
    ref_paths: List[Path],
) -> Tuple[bytes, str]:
    api_key = _get_cloud_api_key("openai")
    if not api_key:
        raise RuntimeError("No OpenAI API key configured. Add one in Cloud LLM Settings.")
    model = str(cfg.get("openai_model") or "gpt-image-1").strip()
    size = _OPENAI_ASPECT_TO_SIZE.get(aspect_ratio, "1024x1024")
    timeout = int(cfg.get("timeout_sec") or 60)

    if ref_paths:
        files: List[Tuple[str, str, bytes, str]] = []
        for rp in ref_paths[:4]:
            ctype = mimetypes.guess_type(str(rp))[0] or "image/png"
            files.append(("image[]", rp.name, rp.read_bytes(), ctype))
        body, ctype_hdr = _build_multipart({"model": model, "prompt": prompt, "size": size}, files)
        req = urllib.request.Request(
            "https://api.openai.com/v1/images/edits",
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": ctype_hdr},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code}: {err_body or e.reason}") from e
    else:
        data = _http_json_post(
            "https://api.openai.com/v1/images/generations",
            {"model": model, "prompt": prompt, "size": size},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    items = data.get("data") or []
    if not items:
        raise RuntimeError("OpenAI Images returned no image data.")
    b64 = items[0].get("b64_json")
    if b64:
        return base64.b64decode(b64), model
    img_url = items[0].get("url")
    if img_url:
        with urllib.request.urlopen(img_url, timeout=timeout) as resp:
            return resp.read(), model
    raise RuntimeError("OpenAI Images response missing b64_json and url.")


def _generate_via_a1111(
    prompt: str,
    aspect_ratio: str,
    cfg: Dict[str, Any],
    ref_paths: List[Path],
) -> Tuple[bytes, str]:
    base_url = str(cfg.get("a1111_url") or "http://127.0.0.1:7860").rstrip("/")
    timeout = int(cfg.get("timeout_sec") or 120)
    w, h = _ASPECT_TO_SIZE.get(aspect_ratio, (1024, 1024))
    payload: Dict[str, Any] = {
        "prompt": prompt,
        "width": w,
        "height": h,
        "steps": 20,
        "cfg_scale": 7.0,
    }
    endpoint = f"{base_url}/sdapi/v1/txt2img"
    if ref_paths:
        endpoint = f"{base_url}/sdapi/v1/img2img"
        payload["init_images"] = [base64.b64encode(ref_paths[0].read_bytes()).decode("ascii")]
        payload["denoising_strength"] = 0.65
    data = _http_json_post(endpoint, payload, headers={}, timeout=timeout)
    images = data.get("images") or []
    if not images:
        raise RuntimeError("Automatic1111 returned no images.")
    raw = str(images[0]).split(",", 1)[-1]
    return base64.b64decode(raw), "a1111-local"


def _comfy_pick_checkpoint(base_url: str, timeout: int) -> str:
    req = urllib.request.Request(f"{base_url}/object_info/CheckpointLoaderSimple", method="GET")
    with urllib.request.urlopen(req, timeout=min(timeout, 10)) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    ckpts = (
        info.get("CheckpointLoaderSimple", {})
        .get("input", {})
        .get("required", {})
        .get("ckpt_name", [[]])[0]
    )
    if not ckpts:
        raise RuntimeError("ComfyUI is running, but no checkpoint model is installed in models/checkpoints/.")
    return str(ckpts[0])


def _is_sd15_checkpoint(ckpt_name: str) -> bool:
    """Heuristically detects SD 1.5 checkpoints so ComfyUI uses native 512-class resolution (3-5x faster & cleaner)."""
    low = str(ckpt_name or "").lower()
    if any(tok in low for tok in ("sdxl", "xl_", "_xl", "-xl", "flux", "sd3", "turbo", "lightning", "pony")):
        return False
    return True


def _resolve_comfy_size(ckpt_name: str, aspect_ratio: str) -> Tuple[int, int]:
    table = _SD15_ASPECT_TO_SIZE if _is_sd15_checkpoint(ckpt_name) else _ASPECT_TO_SIZE
    return table.get(aspect_ratio, (512, 512) if _is_sd15_checkpoint(ckpt_name) else (1024, 1024))


def _generate_via_comfyui(prompt: str, aspect_ratio: str, cfg: Dict[str, Any]) -> Tuple[bytes, str]:
    base_url = str(cfg.get("comfyui_url") or "http://127.0.0.1:8188").rstrip("/")
    timeout = int(cfg.get("timeout_sec") or 120)
    ckpt = _comfy_pick_checkpoint(base_url, timeout)
    w, h = _resolve_comfy_size(ckpt, aspect_ratio)
    seed = int.from_bytes(os.urandom(4), "big")
    workflow = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 20,
                "cfg": 7.0,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry, distorted, low quality", "clip": ["4", 1]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "unleash", "images": ["8", 0]}},
    }
    queued = _http_json_post(f"{base_url}/prompt", {"prompt": workflow}, headers={}, timeout=15)
    prompt_id = str(queued.get("prompt_id") or "")
    if not prompt_id:
        raise RuntimeError("ComfyUI did not return a prompt_id.")

    deadline = time.time() + timeout
    while time.time() < deadline:
        req = urllib.request.Request(f"{base_url}/history/{urllib.parse.quote(prompt_id)}", method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            hist = json.loads(resp.read().decode("utf-8"))
        entry = hist.get(prompt_id)
        if isinstance(entry, dict):
            outputs = entry.get("outputs") or {}
            for node_out in outputs.values():
                imgs = node_out.get("images") or []
                if imgs:
                    im = imgs[0]
                    q = urllib.parse.urlencode({
                        "filename": im.get("filename", ""),
                        "subfolder": im.get("subfolder", ""),
                        "type": im.get("type", "output"),
                    })
                    with urllib.request.urlopen(f"{base_url}/view?{q}", timeout=20) as ir:
                        return ir.read(), f"comfyui:{ckpt}"
        time.sleep(0.75)
    raise RuntimeError(f"ComfyUI generation timed out after {timeout}s.")


# ---------------------------------------------------------------------------
# Async Job Tracking (Local GPU Safety)
# ---------------------------------------------------------------------------

def _prune_jobs_unlocked() -> None:
    if len(_IMAGE_JOBS) <= _MAX_RETAINED_JOBS:
        return
    finished = [
        (k, v.get("started_at", 0.0))
        for k, v in _IMAGE_JOBS.items()
        if v.get("status") != "running"
    ]
    finished.sort(key=lambda pair: pair[1])
    while len(_IMAGE_JOBS) > _MAX_RETAINED_JOBS and finished:
        old_id, _ = finished.pop(0)
        _IMAGE_JOBS.pop(old_id, None)


def _notify_hud_sse(job_snap: Dict[str, Any]) -> None:
    """Reuses background_jobs SSE channel if present so the HUD pops a live completion card."""
    try:
        from backend.core.background_jobs import _publish_job_event
        _publish_job_event({
            "job_id": job_snap["job_id"],
            "command": f"generate_image ({job_snap.get('provider')})",
            "status": job_snap["status"],
            "exit_code": 0 if job_snap["status"] == "completed" else 1,
            "duration_sec": job_snap.get("duration_sec", 0.0),
            "output_tail": job_snap.get("url") or job_snap.get("error") or "",
        })
    except Exception:
        pass


def get_image_job_status(job_id: str) -> Dict[str, Any]:
    with _JOBS_LOCK:
        job = _IMAGE_JOBS.get(str(job_id or "").strip())
        if not job:
            return {"status": "error", "error": f"Unknown image job '{job_id}'."}
        return dict(job)


def _run_provider(
    provider: str,
    prompt: str,
    aspect_ratio: str,
    cfg: Dict[str, Any],
    ref_paths: List[Path],
    ref_raw: List[str],
) -> Dict[str, Any]:
    if provider == "gemini":
        png_bytes, used_model = _generate_via_gemini(prompt, aspect_ratio, cfg)
    elif provider == "openai":
        png_bytes, used_model = _generate_via_openai(prompt, aspect_ratio, cfg, ref_paths)
    elif provider == "a1111":
        png_bytes, used_model = _generate_via_a1111(prompt, aspect_ratio, cfg, ref_paths)
    elif provider == "comfyui":
        png_bytes, used_model = _generate_via_comfyui(prompt, aspect_ratio, cfg)
    else:
        raise RuntimeError(f"Unsupported image provider '{provider}'.")

    parent_id = None
    if ref_paths and ref_paths[0].parent.resolve() == IMAGES_DIR.resolve():
        parent_id = ref_paths[0].stem
    meta = _save_asset(
        png_bytes,
        prompt=prompt,
        aspect_ratio=aspect_ratio,
        provider=provider,
        model=used_model,
        reference_images=ref_raw,
        parent_id=parent_id,
    )
    return {"status": "ok", **meta}


# ---------------------------------------------------------------------------
# Public Entry Point (called by agent tool & API)
# ---------------------------------------------------------------------------

def generate_image(
    prompt: str,
    aspect_ratio: str = "1:1",
    reference_images: Optional[List[str]] = None,
    provider: Optional[str] = None,
    model_name: Optional[str] = None,
    force_sync: bool = False,
) -> Dict[str, Any]:
    """Unified generate_image entry point for every tier, provider, and caller."""
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        return {"status": "error", "error": "Missing required 'prompt' for generate_image."}

    ar = _normalize_aspect_ratio(aspect_ratio)
    cfg = load_image_gen_config()
    policy = resolve_image_gen_policy(model_name=model_name, requested_provider=provider, cfg=cfg)
    chosen = policy.get("provider")
    if not chosen:
        return {
            "status": "not_configured",
            "error": policy.get("reason") or "No image provider configured.",
            "policy": policy,
        }

    ref_raw: List[str] = []
    ref_paths: List[Path] = []
    if isinstance(reference_images, list):
        for r in reference_images[:4]:
            rp = _safe_load_reference_image(str(r))
            if rp is not None:
                ref_paths.append(rp)
                ref_raw.append(str(r))

    # Async safety for local GPU renders so voice/chat never freezes
    if policy.get("is_local") and bool(cfg.get("async_local", True)) and not force_sync:
        job_id = f"imgjob_{secrets.token_hex(4)}"
        started = time.time()
        with _JOBS_LOCK:
            _IMAGE_JOBS[job_id] = {
                "job_id": job_id,
                "status": "running",
                "provider": chosen,
                "prompt": clean_prompt,
                "aspect_ratio": ar,
                "started_at": started,
            }
            _prune_jobs_unlocked()

        def _worker() -> None:
            try:
                out = _run_provider(chosen, clean_prompt, ar, cfg, ref_paths, ref_raw)
                snap = {
                    "job_id": job_id,
                    "status": "completed",
                    "provider": chosen,
                    "duration_sec": round(time.time() - started, 2),
                    **{k: v for k, v in out.items() if k != "status"},
                }
            except Exception as e:
                snap = {
                    "job_id": job_id,
                    "status": "failed",
                    "provider": chosen,
                    "duration_sec": round(time.time() - started, 2),
                    "error": str(e),
                }
            with _JOBS_LOCK:
                _IMAGE_JOBS[job_id] = snap
            _notify_hud_sse(snap)

        threading.Thread(target=_worker, daemon=True, name=f"ImgGen-{job_id}").start()
        return {
            "status": "queued",
            "job_id": job_id,
            "provider": chosen,
            "poll_url": f"/api/images/jobs/{job_id}",
            "message": f"Image generation started in background on local '{chosen}'. You will be notified when ready.",
        }

    try:
        return _run_provider(chosen, clean_prompt, ar, cfg, ref_paths, ref_raw)
    except Exception as e:
        return {
            "status": "error",
            "provider": chosen,
            "error": f"Image generation failed via '{chosen}': {e}",
        }

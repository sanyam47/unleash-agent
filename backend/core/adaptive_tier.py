"""
Adaptive Compute Tiering Engine for Unleash-Agent.
Dynamically scales agent intelligence, context window, milestone depth,
and browser evaluation based on active local GPU or Cloud GPU bridge (Kaggle/Colab/A100).
"""

import os
import re
import json
import time
import platform
import threading
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

_QUANT_GB_PER_B: Dict[str, float] = {
    "q2": 0.35,
    "q3": 0.48,
    "q4": 0.65,
    "q5": 0.78,
    "q6": 0.90,
    "q8": 1.12,
    "fp16": 2.08,
    "bf16": 2.08,
    "fp32": 4.12,
    "unknown": 0.70,
}

_QUANT_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?:^|[^a-z0-9])(f32|fp32)(?:$|[^a-z0-9])", re.IGNORECASE), "fp32"),
    (re.compile(r"(?:^|[^a-z0-9])(bf16)(?:$|[^a-z0-9])", re.IGNORECASE), "bf16"),
    (re.compile(r"(?:^|[^a-z0-9])(f16|fp16|half)(?:$|[^a-z0-9])", re.IGNORECASE), "fp16"),
    (re.compile(r"(?:^|[^a-z0-9])(q8[_a-z0-9]*|int8|fp8)(?:$|[^a-z0-9])", re.IGNORECASE), "q8"),
    (re.compile(r"(?:^|[^a-z0-9])(q6[_a-z0-9]*)(?:$|[^a-z0-9])", re.IGNORECASE), "q6"),
    (re.compile(r"(?:^|[^a-z0-9])(q5[_a-z0-9]*)(?:$|[^a-z0-9])", re.IGNORECASE), "q5"),
    (
        re.compile(
            r"(?:^|[^a-z0-9])(q4[_a-z0-9]*|iq4[_a-z0-9]*|int4|nf4|awq|gptq|exl2)(?:$|[^a-z0-9])",
            re.IGNORECASE,
        ),
        "q4",
    ),
    (re.compile(r"(?:^|[^a-z0-9])(q3[_a-z0-9]*|iq3[_a-z0-9]*)(?:$|[^a-z0-9])", re.IGNORECASE), "q3"),
    (re.compile(r"(?:^|[^a-z0-9])(q2[_a-z0-9]*|iq2[_a-z0-9]*)(?:$|[^a-z0-9])", re.IGNORECASE), "q2"),
)

_CLOUD_MODEL_HINTS: Tuple[str, ...] = (
    "gemini",
    "claude",
    "gpt-4",
    "gpt-5",
    "o1",
    "o3",
    "o4",
    "sonar-",
    "mistral-large",
    "mistral-medium",
    "command-r",
    "grok-",
    "qwen-max",
    "qwen-plus",
    "deepseek-r1",
    "deepseek-v3",
)

_GPU_CACHE_LOCK = threading.Lock()
_GPU_HEADROOM_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None
_DEFAULT_GPU_CACHE_TTL_S = 15.0


class ExecutionTier:
    CPU_SAFE = "cpu_safe"
    LITE_EDGE = "lite_edge"
    CLOUD_METERED = "cloud_metered"
    CLOUD_BALANCED = "cloud_balanced"
    FRONTIER_ULTRA = "frontier_ultra"


def clear_gpu_headroom_cache() -> None:
    """Clears the cached GPU headroom telemetry snapshot."""
    global _GPU_HEADROOM_CACHE
    with _GPU_CACHE_LOCK:
        _GPU_HEADROOM_CACHE = None


def infer_quantization(model_name: Optional[str], quantization_level: Optional[str] = None) -> str:
    """
    Normalizes quantization level from Ollama `details.quantization_level` or a model tag
    (e.g. `llama3:8b-q4_K_M`, `qwen3:8b-fp16`). Returns `q2`..`fp32` or `unknown`.
    """
    for candidate in (quantization_level, model_name):
        if not candidate:
            continue
        text = str(candidate).strip()
        for pat, norm in _QUANT_PATTERNS:
            if pat.search(text):
                return norm
    return "unknown"


def estimate_model_memory_gb(
    param_billions: float,
    quantization: str = "q4",
    context_window: int = 4096,
    is_moe: bool = False,
) -> Dict[str, float]:
    """
    Estimates local runtime VRAM/RAM footprint in GB:
      total_gb = weights_gb + kv_cache_gb + runtime_overhead_gb
    """
    params = max(0.1, float(param_billions))
    q_key = infer_quantization("", quantization) if quantization not in _QUANT_GB_PER_B else quantization
    gb_per_b = _QUANT_GB_PER_B.get(q_key, _QUANT_GB_PER_B["unknown"])
    weights_gb = params * gb_per_b
    kv_param_eff = (params * 0.55) if is_moe else params
    ctx = max(256, int(context_window))
    kv_cache_gb = 0.000018 * (kv_param_eff ** 0.7) * ctx
    runtime_overhead_gb = 0.25 if params < 2.0 else 0.60
    return {
        "weights_gb": round(weights_gb, 2),
        "kv_cache_gb": round(kv_cache_gb, 2),
        "runtime_overhead_gb": round(runtime_overhead_gb, 2),
        "total_gb": round(weights_gb + kv_cache_gb + runtime_overhead_gb, 2),
    }


def _classify_gpu_headroom_mb(
    gpu_name: str,
    total_mb: float,
    free_mb: float,
    used_mb: float,
    *,
    source: str,
    gpu_vendor: str,
    gpu_count: int = 1,
    is_unified_memory: bool = False,
    gpus: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if total_mb >= 22000 and free_mb >= 10000:
        ctx_rec = 32768
        clamped = False
        status_label = "High-VRAM (32K Context)"
        num_gpu = 1
    elif total_mb >= 11000 and free_mb >= 5000:
        ctx_rec = 16384
        clamped = False
        status_label = "Mid-VRAM (16K Context)"
        num_gpu = 1
    elif total_mb <= 6500:
        # 6GB Consumer GPU (e.g. RTX 3050): allow 6K when plenty of VRAM is free, else clamp to 4K
        if free_mb >= 4200:
            ctx_rec = 6144
            clamped = False
            status_label = "6GB VRAM (6K Coding Headroom)"
        else:
            ctx_rec = 4096
            clamped = True
            status_label = "6GB VRAM (4K Stable)"
        num_gpu = 1
    elif free_mb >= 2500:
        ctx_rec = 8192
        clamped = False
        status_label = "Optimal"
        num_gpu = 1
    else:
        ctx_rec = 4096
        clamped = True
        status_label = "VRAM Guard (4K Context)"
        num_gpu = 1

    short_gpu = gpu_name.replace("NVIDIA GeForce ", "").replace(" Laptop GPU", "")
    return {
        "has_gpu": True,
        "gpu_name": gpu_name,
        "short_gpu_name": short_gpu,
        "gpu_vendor": gpu_vendor,
        "gpu_count": gpu_count,
        "is_unified_memory": is_unified_memory,
        "gpus": gpus or [],
        "total_mb": round(total_mb, 1),
        "free_mb": round(free_mb, 1),
        "used_mb": round(used_mb, 1),
        "vram_gb": round(total_mb / 1024.0, 1),
        "vram_total_gb": round(total_mb / 1024.0, 1),
        "vram_free_gb": round(free_mb / 1024.0, 1),
        "vram_used_gb": round(used_mb / 1024.0, 1),
        "dynamic_context_window": ctx_rec,
        "context_clamped": clamped,
        "recommended_num_gpu": num_gpu,
        "headroom_status": status_label,
        "pill_display": f"{short_gpu} ({round(free_mb / 1024.0, 1)}GB Free)",
        "source": source,
    }


def _probe_amd_rocm_headroom() -> Optional[Dict[str, Any]]:
    try:
        proc = subprocess.run(
            ["rocm-smi", "--showmeminfo", "vram", "--showproductname", "--json"],
            capture_output=True,
            text=True,
            timeout=2.5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        start = proc.stdout.find("{")
        if start < 0:
            return None
        data = json.loads(proc.stdout[start:])
        if not isinstance(data, dict):
            return None
        gpus: List[Dict[str, Any]] = []
        total_mb = 0.0
        used_mb = 0.0
        for key, info in sorted(data.items()):
            if not isinstance(info, dict):
                continue
            tb = info.get("VRAM Total Memory (B)")
            ub = info.get("VRAM Total Used Memory (B)")
            if tb is None:
                continue
            try:
                t_val = float(tb)
                u_val = float(ub) if ub is not None else 0.0
            except (TypeError, ValueError):
                continue
            if t_val <= 0:
                continue
            t_mb = t_val / (1024.0 ** 2)
            u_mb = max(0.0, u_val) / (1024.0 ** 2)
            f_mb = max(0.0, t_mb - u_mb)
            name = (
                str(info.get("Card series") or info.get("Card Series") or info.get("Card Model") or "").strip()
                or f"AMD ROCm GPU ({key})"
            )
            gpus.append({
                "name": name,
                "vendor": "amd",
                "total_mb": round(t_mb, 1),
                "free_mb": round(f_mb, 1),
                "used_mb": round(u_mb, 1),
                "is_unified_memory": False,
            })
            total_mb += t_mb
            used_mb += u_mb
        if not gpus:
            return None
        free_mb = max(0.0, total_mb - used_mb)
        display_name = gpus[0]["name"] if len(gpus) == 1 else f"{len(gpus)}x {gpus[0]['name']}"
        return _classify_gpu_headroom_mb(
            display_name,
            total_mb,
            free_mb,
            used_mb,
            source="rocm-smi",
            gpu_vendor="amd",
            gpu_count=len(gpus),
            is_unified_memory=False,
            gpus=gpus,
        )
    except Exception:
        return None


def _probe_apple_silicon_headroom() -> Optional[Dict[str, Any]]:
    if platform.system() != "Darwin" or platform.machine().lower() not in ("arm64", "aarch64"):
        return None
    try:
        proc = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2.0)
        if proc.returncode != 0 or not proc.stdout.strip().isdigit():
            return None
        ram_total_gb = int(proc.stdout.strip()) / (1024.0 ** 3)
        if ram_total_gb <= 0:
            return None

        chip_name = "Apple Silicon"
        try:
            cp = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=2.0)
            if cp.returncode == 0 and cp.stdout.strip():
                chip_name = cp.stdout.strip()
        except Exception:
            pass

        wired_limit_gb: Optional[float] = None
        try:
            wp = subprocess.run(["sysctl", "-n", "iogpu.wired_limit_mb"], capture_output=True, text=True, timeout=2.0)
            if wp.returncode == 0 and wp.stdout.strip().isdigit():
                val_mb = int(wp.stdout.strip())
                if val_mb > 0:
                    wired_limit_gb = val_mb / 1024.0
        except Exception:
            pass

        ram_free_gb: Optional[float] = None
        try:
            vp = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2.0)
            if vp.returncode == 0 and vp.stdout:
                ps = 4096
                m_ps = re.search(r"page size of\s+(\d+)\s+bytes", vp.stdout)
                if m_ps:
                    ps = int(m_ps.group(1))
                free_pages = 0
                for lbl in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
                    m = re.search(rf"{lbl}:\s+(\d+)\.", vp.stdout)
                    if m:
                        free_pages += int(m.group(1))
                if free_pages > 0:
                    ram_free_gb = (free_pages * ps) / (1024.0 ** 3)
        except Exception:
            pass

        default_frac = 0.70 if ram_total_gb >= 16.0 else 0.60
        metal_budget_gb = min(wired_limit_gb, ram_total_gb * 0.85) if wired_limit_gb else (ram_total_gb * default_frac)
        total_mb = max(1024.0, metal_budget_gb * 1024.0)
        free_gb = max(0.0, min(metal_budget_gb, (ram_free_gb * 0.85) if ram_free_gb is not None else (metal_budget_gb * 0.80)))
        free_mb = free_gb * 1024.0
        used_mb = max(0.0, total_mb - free_mb)
        name = f"{chip_name} (Unified Memory)"
        return _classify_gpu_headroom_mb(
            name,
            total_mb,
            free_mb,
            used_mb,
            source="apple-silicon",
            gpu_vendor="apple",
            gpu_count=1,
            is_unified_memory=True,
            gpus=[{
                "name": name,
                "vendor": "apple",
                "total_mb": round(total_mb, 1),
                "free_mb": round(free_mb, 1),
                "used_mb": round(used_mb, 1),
                "is_unified_memory": True,
            }],
        )
    except Exception:
        return None


def get_realtime_gpu_headroom_mb(cache_ttl_s: float = 0.0, force_refresh: bool = False) -> Dict[str, Any]:
    """
    Returns real-time GPU memory metrics (total, free, used in MB) and dynamic context recommendation.
    Fallback chain: NVIDIA multi-GPU (nvidia-smi) -> AMD ROCm (rocm-smi) -> Apple Silicon unified memory -> CPU RAM.
    Pass `cache_ttl_s > 0` on hot loops to reuse recent telemetry without respawning subprocesses.
    """
    global _GPU_HEADROOM_CACHE
    now = time.monotonic()
    if cache_ttl_s > 0 and not force_refresh:
        with _GPU_CACHE_LOCK:
            if _GPU_HEADROOM_CACHE is not None and (now - _GPU_HEADROOM_CACHE[0]) < cache_ttl_s:
                return dict(_GPU_HEADROOM_CACHE[1])

    result: Optional[Dict[str, Any]] = None
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.free,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
        if proc.returncode == 0 and proc.stdout.strip():
            gpus: List[Dict[str, Any]] = []
            total_mb = 0.0
            free_mb = 0.0
            used_mb = 0.0
            for line in proc.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 4:
                    continue
                g_name = parts[0]
                t_mb = float(parts[1])
                f_mb = float(parts[2])
                u_mb = float(parts[3])
                gpus.append({
                    "name": g_name,
                    "vendor": "nvidia",
                    "total_mb": round(t_mb, 1),
                    "free_mb": round(f_mb, 1),
                    "used_mb": round(u_mb, 1),
                    "is_unified_memory": False,
                })
                total_mb += t_mb
                free_mb += f_mb
                used_mb += u_mb
            if gpus:
                display_name = gpus[0]["name"] if len(gpus) == 1 else f"{len(gpus)}x {gpus[0]['name']}"
                result = _classify_gpu_headroom_mb(
                    display_name,
                    total_mb,
                    free_mb,
                    used_mb,
                    source="nvidia-smi",
                    gpu_vendor="nvidia",
                    gpu_count=len(gpus),
                    is_unified_memory=False,
                    gpus=gpus,
                )
    except Exception:
        pass

    if result is None:
        result = _probe_amd_rocm_headroom()
    if result is None:
        result = _probe_apple_silicon_headroom()

    if result is not None:
        with _GPU_CACHE_LOCK:
            _GPU_HEADROOM_CACHE = (now, result)
        return dict(result)

    # Fallback to system RAM probe
    try:
        import psutil
        vmem = psutil.virtual_memory()
        ram_gb = round(vmem.total / (1024.0 ** 3), 1)
        free_ram_gb = round(vmem.available / (1024.0 ** 3), 1)
        result = {
            "has_gpu": False,
            "gpu_name": f"CPU / Integrated ({ram_gb}GB System RAM)",
            "short_gpu_name": "CPU",
            "gpu_vendor": "none",
            "gpu_count": 0,
            "is_unified_memory": False,
            "gpus": [],
            "total_mb": round(vmem.total / (1024.0 ** 2), 1),
            "free_mb": round(vmem.available / (1024.0 ** 2), 1),
            "used_mb": round((vmem.total - vmem.available) / (1024.0 ** 2), 1),
            "vram_gb": min(4.0, ram_gb / 4.0),
            "vram_total_gb": ram_gb,
            "vram_free_gb": free_ram_gb,
            "vram_used_gb": round((vmem.total - vmem.available) / (1024.0 ** 3), 1),
            "dynamic_context_window": 4096 if free_ram_gb >= 4.0 else 2048,
            "context_clamped": free_ram_gb < 4.0,
            "recommended_num_gpu": 0,
            "headroom_status": "CPU RAM Active",
            "pill_display": f"CPU RAM ({free_ram_gb}GB Free)",
            "source": "psutil"
        }
    except Exception:
        result = {
            "has_gpu": False,
            "gpu_name": "Standard Host CPU",
            "short_gpu_name": "CPU",
            "gpu_vendor": "none",
            "gpu_count": 0,
            "is_unified_memory": False,
            "gpus": [],
            "total_mb": 4096.0,
            "free_mb": 2048.0,
            "used_mb": 2048.0,
            "vram_gb": 4.0,
            "vram_total_gb": 4.0,
            "vram_free_gb": 2.0,
            "vram_used_gb": 2.0,
            "dynamic_context_window": 2048,
            "context_clamped": True,
            "recommended_num_gpu": 0,
            "headroom_status": "Fallback",
            "pill_display": "CPU Safe (2GB Free)",
            "source": "fallback"
        }
    with _GPU_CACHE_LOCK:
        _GPU_HEADROOM_CACHE = (now, result)
    return dict(result)


def probe_local_gpu_hardware() -> Dict[str, Any]:
    """
    Probes host machine for dedicated GPU name, total VRAM, and real-time free VRAM headroom in GB.
    Fast non-blocking check via nvidia-smi with WMI / system RAM fallback.
    """
    return get_realtime_gpu_headroom_mb()


def probe_active_compute_tier(model_name: Optional[str] = None, user_override: Optional[str] = None) -> Dict[str, Any]:
    """Probes hardware, model capabilities, and active Privacy/Frontier mode."""
    profile = _probe_active_compute_tier_impl(model_name=model_name, user_override=user_override)
    try:
        from backend.core.privacy_mode import get_privacy_status
        ps = get_privacy_status()
        profile["privacy_mode"] = ps.get("mode", "hybrid")
        profile["privacy_short"] = ps.get("short", "HYBRID")
        profile["privacy_label"] = ps.get("label", "Hybrid (Local + Web)")
    except Exception:
        profile["privacy_mode"] = "hybrid"
        profile["privacy_short"] = "HYBRID"
        profile["privacy_label"] = "Hybrid (Local + Web)"
    try:
        profile["param_profile"] = get_model_parameter_profile(model_name)
    except Exception:
        pass
    try:
        profile["dashboard_profile"] = resolve_dashboard_generation_mode(
            model_name=model_name,
            tier_profile=profile,
        )
    except Exception:
        profile["dashboard_profile"] = {"mode": "structured", "reason": "Default structured fallback"}
    try:
        profile["embedding_profile"] = resolve_embedding_runtime_profile()
    except Exception:
        profile["embedding_profile"] = {"backend": "pytorch", "reason": "Default full-precision fallback"}
    try:
        profile["subagent_policy"] = resolve_subagent_policy(model_name=model_name, tier_profile=profile)
    except Exception:
        profile["subagent_policy"] = {"can_spawn": False, "max_concurrent": 1, "max_depth": 1, "hw_tier": "edge_gpu", "model_tier": "compact"}
    return profile


def resolve_subagent_policy(
    model_name: Optional[str] = None,
    ollama_url: Optional[str] = None,
    tier_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Practical 2-Axis Subagent Guardrail Policy:
      - Axis 1 (Model Tier): controls intelligence rules (whether spawning is allowed & step cap).
      - Axis 2 (Hardware Tier): controls safe concurrency (1 sequential relay on CPU/edge GPU,
        3 on 20GB+ pro GPUs, 5 truly parallel on Cloud APIs).
    """
    prof = tier_profile or {}
    param_prof = prof.get("param_profile") or get_model_parameter_profile(model_name, ollama_url=ollama_url)
    model_tier = str(param_prof.get("param_tier") or "balanced").lower()
    is_cloud = bool(param_prof.get("is_cloud", False))

    if is_cloud:
        hw_tier = "cloud"
        max_concurrent = 5
    else:
        vram_gb = float(prof.get("vram_total_gb") or prof.get("vram_gb") or 0.0)
        has_gpu = bool(prof.get("has_gpu", False) or (prof.get("tier") == ExecutionTier.LITE_EDGE))
        if not has_gpu:
            try:
                gpu_info = get_realtime_gpu_headroom_mb()
                has_gpu = bool(gpu_info.get("has_gpu", False))
                vram_gb = max(vram_gb, float(gpu_info.get("vram_total_gb") or gpu_info.get("vram_gb") or 0.0))
            except Exception:
                pass
        if has_gpu and vram_gb >= 20.0:
            hw_tier = "pro_gpu"
            max_concurrent = 3
        elif has_gpu:
            hw_tier = "edge_gpu"
            max_concurrent = 1
        else:
            hw_tier = "cpu_low"
            max_concurrent = 1

    can_spawn = model_tier in ("balanced", "frontier")
    child_max_steps = 20 if model_tier == "frontier" else (12 if model_tier == "balanced" else 0)
    return {
        "can_spawn": can_spawn,
        "model_tier": model_tier,
        "hw_tier": hw_tier,
        "max_concurrent": max_concurrent,
        "max_depth": 1,
        "child_max_steps": child_max_steps,
        "reason": (
            f"model={model_tier}, hw={hw_tier} -> "
            + (f"up to {max_concurrent} concurrent subagent(s)" if can_spawn else "subagents disabled on compact tier")
        ),
    }


def resolve_embedding_runtime_profile(total_ram_gb: Optional[float] = None) -> Dict[str, Any]:
    """Selects lightweight ONNX INT8 embeddings on low-RAM hosts (<=8.5 GB) and full PyTorch otherwise."""
    import os

    override = str(os.environ.get("UNLEASH_EMBEDDING_BACKEND") or "").strip().lower()
    if total_ram_gb is None:
        try:
            import psutil
            total_ram_gb = round(psutil.virtual_memory().total / (1024.0 ** 3), 1)
        except Exception:
            total_ram_gb = 16.0

    has_ort = False
    try:
        import onnxruntime  # noqa: F401
        has_ort = True
    except Exception:
        has_ort = False

    if override == "pytorch":
        return {"backend": "pytorch", "total_ram_gb": total_ram_gb, "reason": "Forced via UNLEASH_EMBEDDING_BACKEND=pytorch"}
    if override == "onnx" and has_ort:
        return {"backend": "onnx_int8", "total_ram_gb": total_ram_gb, "reason": "Forced via UNLEASH_EMBEDDING_BACKEND=onnx"}
    if total_ram_gb <= 8.5 and has_ort:
        return {
            "backend": "onnx_int8",
            "total_ram_gb": total_ram_gb,
            "reason": f"Low-RAM host ({total_ram_gb} GB <= 8.5 GB); using lightweight ONNX INT8 runtime",
        }
    return {
        "backend": "pytorch",
        "total_ram_gb": total_ram_gb,
        "reason": f"Standard host ({total_ram_gb} GB RAM); using full-precision SentenceTransformer",
    }


def _probe_active_compute_tier_impl(model_name: Optional[str] = None, user_override: Optional[str] = None) -> Dict[str, Any]:
    """
    Dynamically determines the optimal compute tier:
      Tier 1: LITE_EDGE       (<12GB VRAM / Local RTX 3050 / 8B models)
      Tier 2: CLOUD_BALANCED  (12GB-32GB VRAM / Kaggle Dual T4 / Colab / 14B-32B models)
      Tier 3: FRONTIER_ULTRA  (>32GB VRAM / A100 / H100 / Multimodal Vision weights)
    """
    if user_override and user_override in (ExecutionTier.CPU_SAFE, ExecutionTier.LITE_EDGE, ExecutionTier.CLOUD_BALANCED, ExecutionTier.FRONTIER_ULTRA):
        override_tier = user_override
    else:
        override_tier = None

    # 1. Check Cloud GPU Bridge state first
    cloud_info = {}
    try:
        from backend.core.cloud_gpu_bridge import CloudGpuBridge
        config = CloudGpuBridge.load_config()
        active_provider = config.get("active_provider", "local")
        providers = config.get("providers", {})
        active_prov_data = providers.get(active_provider, {})
        cloud_info = {
            "provider": active_provider,
            "connected": active_prov_data.get("connected", False) or active_prov_data.get("status") == "online",
            "raw_vram": active_prov_data.get("vram", ""),
            "name": active_prov_data.get("name", "")
        }
    except Exception:
        active_provider = "local"

    # Determine base VRAM and hardware description
    gpu_name = "Local GPU"
    vram_gb = 6.0
    is_cloud_active = False
    local_hw: Dict[str, Any] = {}

    if active_provider == "kaggle" and cloud_info.get("connected"):
        is_cloud_active = True
        vram_gb = 30.0  # Dual T4
        gpu_name = "Kaggle Dual Tesla T4 (30GB VRAM)"
    elif active_provider == "colab" and cloud_info.get("connected"):
        is_cloud_active = True
        vram_gb = 16.0  # Tesla T4
        gpu_name = "Google Colab Tesla T4 (16GB VRAM)"
    elif active_provider == "purchased" and cloud_info.get("connected"):
        is_cloud_active = True
        vram_gb = 48.0
        gpu_name = "Dedicated Cloud GPU (A100 / RTX 4090)"
    else:
        local_hw = probe_local_gpu_hardware()
        vram_gb = local_hw.get("vram_gb", 6.0)
        gpu_name = local_hw.get("gpu_name", "Local GPU")

    # Check Model Multimodal / Param Capabilities & Cloud Metering
    m_lower = (model_name or "").lower()

    is_cloud = False
    cloud_provider = None
    clean_model = m_lower
    try:
        from backend.core.cloud_llm_client import is_cloud_model, parse_cloud_model_string
        if is_cloud_model(model_name or ""):
            is_cloud = True
            prov, sub_m = parse_cloud_model_string(model_name or "")
            cloud_provider = (prov or "").lower()
            clean_model = (sub_m or model_name or "").lower()
    except Exception:
        pass

    # Free / Rate-limited Cloud tier check
    is_metered_free_cloud = is_cloud and (
        cloud_provider == "groq" or
        ":free" in clean_model or
        clean_model.endswith(":free") or
        "/free" in clean_model or
        "-free" in clean_model
    )

    frontier_tokens = (
        "claude-3", "claude-3.5", "claude-3-5", "claude-4", "sonnet", "opus",
        "gpt-4", "gpt-4o", "gpt-5", "o1", "o3", "o4",
        "gemini-1.5-pro", "gemini-2.", "gemini-3", "deepseek-chat", "deepseek-reasoner",
        "deepseek-v3", "deepseek-r1", "llama-3.3-70b", "72b", "405b",
    )
    is_frontier_model = any(k in clean_model for k in frontier_tokens)
    is_frontier_cloud = is_cloud and not is_metered_free_cloud and is_frontier_model

    is_multimodal = any(k in m_lower for k in ["vision", "vl", "llava", "multimodal", "gpt-4", "gpt-5", "claude", "gemini"])
    is_large_weight = any(k in m_lower for k in ["30b", "32b", "34b", "70b", "72b", "120b", "405b", "mixtral"])

    # Determine Tier dynamically
    privacy_status = {"mode": "hybrid", "short": "HYBRID", "cloud_llm_allowed": True}
    try:
        from backend.core.privacy_mode import get_privacy_status
        privacy_status = get_privacy_status()
    except Exception:
        pass

    if privacy_status.get("mode") == "air_gapped":
        is_cloud = False
        is_frontier_cloud = False
        is_metered_free_cloud = False

    if override_tier:
        tier = override_tier
    elif is_metered_free_cloud:
        tier = ExecutionTier.CLOUD_METERED
    elif is_frontier_cloud or is_frontier_model or is_multimodal or vram_gb >= 32.0:
        tier = ExecutionTier.FRONTIER_ULTRA
    elif is_cloud_active or is_cloud or vram_gb >= 12.0 or is_large_weight:
        tier = ExecutionTier.CLOUD_BALANCED
    elif local_hw and (not local_hw.get("has_gpu", False) or vram_gb < 2.0):
        tier = ExecutionTier.CPU_SAFE
    else:
        tier = ExecutionTier.LITE_EDGE

    ocr_gpu_allowed = bool(
        (local_hw.get("has_gpu", False) and ((local_hw.get("total_mb", 0) > 7000 and local_hw.get("free_mb", 0) >= 2200) or local_hw.get("free_mb", 0) >= 3500))
        or (is_cloud_active and vram_gb >= 14.0)
    )

    # Generate Tier-specific Adaptive Profiles across Chat, Research, Coding, Memory & OCR
    if tier == ExecutionTier.CLOUD_METERED:
        prov_label = cloud_provider.upper() if cloud_provider else "Cloud"
        return {
            "tier": ExecutionTier.CLOUD_METERED,
            "tier_display": f"CLOUD METERED ({prov_label} Free / Rate-Limited)",
            "gpu_name": f"{prov_label} Free API",
            "vram_gb": vram_gb,
            "is_cloud": True,
            "max_milestones": 4,
            "max_steps": 8,
            "context_window": 8192,
            "toolset_mode": "lean",
            "system_prompt_mode": "lean",
            "self_repair_cap": 1,
            "rate_pace_seconds": 3.0,
            "dual_engine_markdown_fallback": True,
            "compress_diagnostics": True,
            "visual_mode": "dom_delta",
            "viewports": [
                {"name": "desktop", "width": 1280, "height": 800}
            ],
            "chat_profile": {
                "history_limit": 8,
                "num_predict_chat": 1024,
                "num_predict_action": 4096,
                "context_window": 8192,
            },
            "research_profile": {
                "mode": "paced_combined",
                "combine_extract_verify": True,
                "max_queries": 3,
                "max_sources_extract": 8,
                "excerpt_chars": 2400,
                "max_fetch_urls": 4,
                "max_doc_pages": 14,
                "rate_pace_seconds": 2.5,
            },
            "memory_profile": {
                "top_k": 7,
                "max_inject_chars": 2200,
                "max_hops": 3,
                "llm_triple_extraction": False,
            },
            "ocr_profile": {
                "use_gpu": ocr_gpu_allowed,
                "dpi": 150,
            },
            "description": "Cloud Metered mode: Lean toolset (<400 tokens), 3s rate pacing, combined research pass, surgical diagnostics."
        }
    elif tier == ExecutionTier.FRONTIER_ULTRA:
        eff_vram = max(vram_gb, 48.0) if (is_cloud or is_frontier_model) else vram_gb
        return {
            "tier": ExecutionTier.FRONTIER_ULTRA,
            "tier_display": "FRONTIER ULTRA (High-Reasoning / Cloud / Large VRAM)",
            "gpu_name": gpu_name if not is_cloud else f"Frontier API ({clean_model or 'Cloud'})",
            "vram_gb": eff_vram,
            "is_cloud": is_cloud or is_cloud_active,
            "max_milestones": 8,
            "max_steps": 36,
            "context_window": 65536,
            "toolset_mode": "full",
            "system_prompt_mode": "full",
            "self_repair_cap": 5,
            "rate_pace_seconds": 0.0,
            "dual_engine_markdown_fallback": False,
            "compress_diagnostics": False,
            "visual_mode": "multimodal_vision",
            "viewports": [
                {"name": "desktop", "width": 1440, "height": 900},
                {"name": "tablet", "width": 768, "height": 1024},
                {"name": "mobile", "width": 390, "height": 844}
            ],
            "chat_profile": {
                "history_limit": 24,
                "num_predict_chat": 4096,
                "num_predict_action": 8192,
                "context_window": 65536,
            },
            "research_profile": {
                "mode": "frontier_combined",
                "combine_extract_verify": True,
                "max_queries": 5,
                "max_sources_extract": 16,
                "excerpt_chars": 5500,
                "max_fetch_urls": 6,
                "max_doc_pages": 35,
                "rate_pace_seconds": 0.0,
            },
            "memory_profile": {
                "top_k": 10,
                "max_inject_chars": 3600,
                "max_hops": 4,
                "llm_triple_extraction": True,
            },
            "ocr_profile": {
                "use_gpu": ocr_gpu_allowed,
                "dpi": 180,
            },
            "description": "Frontier Ultra mode: Unlocks 65K context, combined deep research pass, LLM cognitive triple extraction, and multi-device testing."
        }
    elif tier == ExecutionTier.CLOUD_BALANCED:
        return {
            "tier": ExecutionTier.CLOUD_BALANCED,
            "tier_display": "CLOUD BALANCED (Mid-High GPU / 14B-32B)",
            "gpu_name": gpu_name,
            "vram_gb": vram_gb,
            "is_cloud": is_cloud_active or is_cloud,
            "max_milestones": 6,
            "max_steps": 24,
            "context_window": 32768,
            "toolset_mode": "full",
            "system_prompt_mode": "full",
            "self_repair_cap": 3,
            "rate_pace_seconds": 0.0,
            "dual_engine_markdown_fallback": True,
            "compress_diagnostics": False,
            "visual_mode": "responsive_matrix",
            "viewports": [
                {"name": "desktop", "width": 1280, "height": 800},
                {"name": "mobile", "width": 390, "height": 844}
            ],
            "chat_profile": {
                "history_limit": 14,
                "num_predict_chat": 1536,
                "num_predict_action": 4096,
                "context_window": 32768,
            },
            "research_profile": {
                "mode": "deep_4_step",
                "combine_extract_verify": False,
                "max_queries": 4,
                "max_sources_extract": 10,
                "excerpt_chars": 3200,
                "max_fetch_urls": 5,
                "max_doc_pages": 20,
                "rate_pace_seconds": 0.0,
            },
            "memory_profile": {
                "top_k": 8,
                "max_inject_chars": 2800,
                "max_hops": 3,
                "llm_triple_extraction": True,
            },
            "ocr_profile": {
                "use_gpu": ocr_gpu_allowed,
                "dpi": 180,
            },
            "description": "Balanced mode: Unlocks 32K context, 10-source research, mobile+desktop verification, and LLM triple extraction."
        }
    elif tier == ExecutionTier.CPU_SAFE:
        return {
            "tier": ExecutionTier.CPU_SAFE,
            "tier_display": "CPU SAFE (Zero-GPU Fallback)",
            "gpu_name": gpu_name or "CPU Only",
            "vram_gb": vram_gb,
            "is_cloud": False,
            "max_milestones": 3,
            "max_steps": 10,
            "context_window": 4096,
            "toolset_mode": "lean",
            "system_prompt_mode": "lean",
            "self_repair_cap": 1,
            "rate_pace_seconds": 0.0,
            "dual_engine_markdown_fallback": True,
            "compress_diagnostics": True,
            "visual_mode": "dom_delta",
            "viewports": [
                {"name": "desktop", "width": 1280, "height": 800}
            ],
            "chat_profile": {
                "history_limit": 4,
                "num_predict_chat": 256,
                "num_predict_action": 1024,
                "context_window": 4096,
            },
            "research_profile": {
                "mode": "4_step_lean",
                "combine_extract_verify": False,
                "max_queries": 2,
                "max_sources_extract": 4,
                "excerpt_chars": 1000,
                "max_fetch_urls": 2,
                "max_doc_pages": 6,
                "rate_pace_seconds": 0.0,
            },
            "memory_profile": {
                "top_k": 4,
                "max_inject_chars": 1200,
                "max_hops": 2,
                "llm_triple_extraction": False,
            },
            "ocr_profile": {
                "use_gpu": False,
                "dpi": 150,
            },
            "description": "Accessible mode: 3 focused milestones, 4K lightweight context, zero GPU requirements."
        }
    else:  # LITE_EDGE
        dynamic_ctx = local_hw.get("dynamic_context_window", 4096)
        return {
            "tier": ExecutionTier.LITE_EDGE,
            "tier_display": "LITE EDGE (Consumer 6GB GPU / Offline 8B)",
            "gpu_name": gpu_name,
            "vram_gb": vram_gb,
            "vram_free_gb": local_hw.get("vram_free_gb", vram_gb),
            "is_cloud": False,
            "max_milestones": 4,
            "max_steps": 14,
            "context_window": dynamic_ctx,
            "dynamic_context_window": dynamic_ctx,
            "context_clamped": local_hw.get("context_clamped", False),
            "headroom_status": local_hw.get("headroom_status", "Optimal"),
            "pill_display": local_hw.get("pill_display", gpu_name),
            "toolset_mode": "lean",
            "system_prompt_mode": "lean",
            "self_repair_cap": 2,
            "rate_pace_seconds": 0.0,
            "dual_engine_markdown_fallback": True,
            "compress_diagnostics": True,
            "visual_mode": "dom_delta",
            "viewports": [
                {"name": "desktop", "width": 1280, "height": 800}
            ],
            "chat_profile": {
                "history_limit": 6,
                "num_predict_chat": 512,
                "num_predict_action": 2048,
                "context_window": dynamic_ctx,
            },
            "research_profile": {
                "mode": "4_step_scaffolding",
                "combine_extract_verify": False,
                "max_queries": 3,
                "max_sources_extract": 6,
                "excerpt_chars": 1400,
                "max_fetch_urls": 3,
                "max_doc_pages": 10,
                "rate_pace_seconds": 0.0,
            },
        "memory_profile": {
                "top_k": 6,
                "max_inject_chars": 1800,
                "max_hops": 3,
                "llm_triple_extraction": False,
            },
            "ocr_profile": {
                "use_gpu": ocr_gpu_allowed,
                "dpi": 150,
            },
            "description": "Optimized offline mode: 4K-stable VRAM cache, structured 4-step 8B scaffolding, zero GPU lock."
        }


_PARAM_PROFILE_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_PARAM_CACHE_TTL = 600.0


def _parse_param_size_billions(raw: Optional[str]) -> Optional[float]:
    """Parses strings like '3.2B', '8B', '14.8B', '500M', 'qwen2.5:7b', 'mixtral:8x7b' into billions."""
    if not raw:
        return None
    low = str(raw).lower()
    moe = re.search(r"(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*b\b", low)
    if moe:
        return round(float(moe.group(1)) * float(moe.group(2)), 3)
    # Require >=2 digits for 'm' suffix so context tags like '1m'/'2m' are not mistaken for param size.
    m = re.search(r"(?<![a-z0-9.])(?:(\d+(?:\.\d+)?)\s*(b)|(\d{2,4}(?:\.\d+)?)\s*(m))\b", low)
    if not m:
        return None
    if m.group(1) is not None:
        return float(m.group(1))
    return round(float(m.group(3)) / 1000.0, 3)


def _query_ollama_model_info(model_name: str, ollama_url: Optional[str] = None) -> Dict[str, Optional[Any]]:
    """Inspects Ollama /api/show for details.parameter_size, quantization_level AND trained max context_length."""
    out: Dict[str, Optional[Any]] = {"param_billions": None, "quantization_level": None, "trained_max_ctx": None}
    if not model_name:
        return out
    try:
        import urllib.request
        base = ollama_url
        if not base:
            try:
                from backend.core.paths import get_ollama_base_url
                base = get_ollama_base_url()
            except Exception:
                base = "http://127.0.0.1:11434"
        req = urllib.request.Request(
            f"{base.rstrip('/')}/api/show",
            data=json.dumps({"name": model_name}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            info = json.loads(resp.read().decode("utf-8"))

        details = info.get("details") or {}
        parsed = _parse_param_size_billions(details.get("parameter_size"))
        if parsed is None:
            parsed = _parse_param_size_billions(details.get("family"))
        out["param_billions"] = parsed
        quant = details.get("quantization_level")
        if quant:
            out["quantization_level"] = str(quant)

        # Inspect model_info.<arch>.context_length for trained window
        model_info = info.get("model_info") or {}
        for k, v in model_info.items():
            if str(k).endswith(".context_length") and isinstance(v, (int, float)) and v > 0:
                out["trained_max_ctx"] = int(v)
                break

        # Fallback: inspect Modelfile parameters line if explicit num_ctx is pinned there
        if out["trained_max_ctx"] is None:
            params_txt = str(info.get("parameters") or "")
            m_ctx = re.search(r"\bnum_ctx\s+(\d+)", params_txt)
            if m_ctx:
                out["trained_max_ctx"] = int(m_ctx.group(1))
    except Exception:
        pass
    return out


def get_model_parameter_profile(model_name: Optional[str], ollama_url: Optional[str] = None) -> Dict[str, Any]:
    """
    Parameter-Adaptive Model Profiler:
    Classifies any local or cloud model into COMPACT (<=6B), BALANCED (7B-29B), or
    FRONTIER (>=30B / Cloud) and dynamically enables or drops scaffolding features so
    every model operates at its maximum output ceiling.
    """
    import time
    raw_name = (model_name or "").strip()
    cache_key = raw_name.lower() or "__default__"
    now = time.monotonic()
    cached = _PARAM_PROFILE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _PARAM_CACHE_TTL:
        return cached[1]

    param_b: Optional[float] = None
    trained_max_ctx: Optional[int] = None
    is_cloud = False
    try:
        from backend.core.cloud_llm_client import is_cloud_model
        is_cloud = bool(is_cloud_model(raw_name))
    except Exception:
        is_cloud = False

    low = raw_name.lower()
    extra_hints_raw = os.environ.get("UNLEASH_EXTRA_CLOUD_HINTS") or ""
    extra_hints = tuple(h.strip().lower() for h in extra_hints_raw.split(",") if h.strip())
    cloud_hints = _CLOUD_MODEL_HINTS + extra_hints
    quant_level: Optional[str] = None
    is_moe = bool(re.search(r"(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*b\b", low))
    if is_cloud or any(tok in low for tok in cloud_hints):
        is_cloud = True
        param_b = _parse_param_size_billions(raw_name) or 70.0
    else:
        ollama_meta = _query_ollama_model_info(raw_name, ollama_url=ollama_url)
        param_b = _parse_param_size_billions(raw_name)
        if param_b is None:
            param_b = ollama_meta.get("param_billions")
        quant_level = ollama_meta.get("quantization_level")
        trained_max_ctx = ollama_meta.get("trained_max_ctx")
    quantization = infer_quantization(raw_name, quant_level)

    # Determine capability tier cleanly from parameter count (unknown custom local defaults to balanced)
    if is_cloud or (param_b is not None and param_b >= 30.0):
        param_tier = "frontier"
        tier_label = f"FRONTIER ({param_b:.0f}B+ / Cloud)" if param_b else "FRONTIER (Cloud)"
        scaffolding = {
            "inject_few_shot_examples": False,
            "inject_dynamic_app_grounding": False,
            "inject_search_url_hint": False,
            "include_ambient_narrative": True,
            "json_repair_and_retry": False,
            "tool_validation_retries": 2,
            "llm_narrate_tool_outcome": True,
            "executive_temperature": 0.15,
            "executive_num_predict": 320,
            "agent_temperature": 0.35,
        }
    elif param_b is not None and param_b < 6.5:
        param_tier = "compact"
        tier_label = f"COMPACT ({param_b:g}B)"
        scaffolding = {
            "inject_few_shot_examples": True,
            "inject_dynamic_app_grounding": True,
            "inject_search_url_hint": True,
            "include_ambient_narrative": False,
            "json_repair_and_retry": True,
            "tool_validation_retries": 0,
            "llm_narrate_tool_outcome": True,
            "executive_temperature": 0.05,
            "executive_num_predict": 160,
            "agent_temperature": 0.2,
        }
    else:
        param_tier = "balanced"
        tier_label = f"BALANCED ({param_b:g}B)" if param_b else "BALANCED (Local)"
        scaffolding = {
            "inject_few_shot_examples": False,
            "inject_dynamic_app_grounding": True,
            "inject_search_url_hint": True,
            "include_ambient_narrative": True,
            "json_repair_and_retry": True,
            "tool_validation_retries": 1,
            "llm_narrate_tool_outcome": True,
            "executive_temperature": 0.1,
            "executive_num_predict": 220,
            "agent_temperature": 0.3,
        }

    profile = {
        "model": raw_name,
        "param_billions": param_b,
        "quantization": quantization,
        "is_moe": is_moe,
        "trained_max_ctx": trained_max_ctx,
        "param_tier": param_tier,
        "param_label": tier_label,
        "is_cloud": is_cloud,
        "scaffolding": scaffolding,
    }
    _PARAM_PROFILE_CACHE[cache_key] = (now, profile)
    return profile


def resolve_dashboard_generation_mode(
    model_name: Optional[str] = None,
    ollama_url: Optional[str] = None,
    tier_profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Decides whether a model gets full freeform HTML/CSS/JS dashboard freedom ('freeform_html')
    or stays on the safe schema-driven dark Obsidian template ('structured').
    """
    env_flag = (os.environ.get("UNLEASH_FREEFORM_DASHBOARD") or "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return {"mode": "freeform_html", "reason": "Forced via UNLEASH_FREEFORM_DASHBOARD"}
    if env_flag in ("0", "false", "no"):
        return {"mode": "structured", "reason": "Forced structured via UNLEASH_FREEFORM_DASHBOARD=0"}

    prof = tier_profile or {}
    param_prof = prof.get("param_profile") or get_model_parameter_profile(model_name, ollama_url=ollama_url)
    param_b = param_prof.get("param_billions")
    param_tier = str(param_prof.get("param_tier") or "balanced").lower()
    is_cloud_model_flag = bool(param_prof.get("is_cloud"))
    low_m = (model_name or "").strip().lower()

    privacy_mode = str(prof.get("privacy_mode") or "").lower()
    if not privacy_mode:
        try:
            from backend.core.privacy_mode import get_privacy_mode
            privacy_mode = get_privacy_mode()
        except Exception:
            privacy_mode = "hybrid"

    exec_tier = str(prof.get("tier") or "")
    if not exec_tier and (
        (is_cloud_model_flag and any(tok in low_m for tok in (":free", "/free", "-free")))
        or low_m.startswith("cloud:groq:")
    ):
        exec_tier = ExecutionTier.CLOUD_METERED

    # Guard against tiny compact/vision/embedding weights regardless of GPU VRAM
    if any(tok in low_m for tok in ("qlora", "moondream", "embed")):
        return {"mode": "structured", "param_tier": param_tier, "param_billions": param_b, "reason": "Compact/specialized model uses structured template"}

    if privacy_mode == "air_gapped" and is_cloud_model_flag:
        return {"mode": "structured", "param_tier": param_tier, "param_billions": param_b, "reason": "Air-gapped mode blocks cloud models"}

    if exec_tier == ExecutionTier.CLOUD_METERED:
        return {"mode": "structured", "param_tier": param_tier, "param_billions": param_b, "reason": "Metered free cloud uses token-lean structured template"}

    if is_cloud_model_flag and param_tier == "frontier":
        return {"mode": "freeform_html", "param_tier": param_tier, "param_billions": param_b, "reason": "Capable cloud frontier model granted freeform HTML/CSS/JS freedom"}

    if param_b is not None and float(param_b) >= 14.0:
        return {"mode": "freeform_html", "param_tier": param_tier, "param_billions": param_b, "reason": f"Local {param_b:g}B model >= 14B granted freeform HTML freedom"}

    return {"mode": "structured", "param_tier": param_tier, "param_billions": param_b, "reason": "Compact/edge model (<=8B or unknown) stays on structured template"}


def resolve_ollama_num_ctx(
    model_name: Optional[str],
    requested_ctx: int = 4096,
    ollama_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Computes explicit Ollama `num_ctx` bounded cleanly by BOTH GPU VRAM headroom and the model's
    trained max context from `/api/show`, preventing silent Ollama default truncation or VRAM spillover.
    """
    headroom = get_realtime_gpu_headroom_mb()
    hw_limit = int(headroom.get("dynamic_context_window", 4096) or 4096)
    free_gb = float(headroom.get("vram_free_gb", 8.0) or 8.0)
    if not headroom.get("context_clamped") and hw_limit > 6144 and free_gb < 6.5:
        hw_limit = min(hw_limit, 6144 if free_gb >= 4.1 else 4096)
    elif not headroom.get("context_clamped") and free_gb < 4.1:
        hw_limit = min(hw_limit, 4096)

    param_prof = get_model_parameter_profile(model_name, ollama_url=ollama_url)
    trained_max = param_prof.get("trained_max_ctx")

    allocated = min(max(1024, int(requested_ctx)), hw_limit)
    if trained_max is not None and trained_max > 0:
        allocated = min(allocated, int(trained_max))

    param_b = param_prof.get("param_billions")
    quant = str(param_prof.get("quantization") or infer_quantization(model_name))
    is_moe = bool(param_prof.get("is_moe", False))
    est_vram_gb = 0.0
    kv_cache_gb = 0.0
    offload_required = False
    memory_clamped = False
    if param_b is not None and not param_prof.get("is_cloud"):
        mem = estimate_model_memory_gb(float(param_b), quant, allocated, is_moe=is_moe)
        est_vram_gb = mem["total_gb"]
        kv_cache_gb = mem["kv_cache_gb"]
        if est_vram_gb > free_gb:
            offload_required = True
            # High-precision weights (fp16/bf16/fp32) that overflow free VRAM clamp context conservatively
            if quant in ("fp16", "bf16", "fp32") and allocated > 2048:
                allocated = 2048
                memory_clamped = True

    return {
        "model": model_name or "",
        "requested_ctx": int(requested_ctx),
        "allocated_ctx": int(allocated),
        "hw_limit": int(hw_limit),
        "trained_max_ctx": trained_max,
        "vram_clamped": bool(int(allocated) < int(requested_ctx) and int(hw_limit) < int(requested_ctx)),
        "quantization": quant,
        "estimated_vram_gb": est_vram_gb,
        "kv_cache_gb": kv_cache_gb,
        "offload_required": offload_required,
        "memory_clamped": memory_clamped,
        "headroom": headroom,
    }


_CAPABILITIES_CACHE: Optional[tuple[float, Dict[str, Any]]] = None
_CAPABILITIES_TTL = 60.0


def get_runtime_capabilities(force_refresh: bool = False) -> Dict[str, Any]:
    """
    Probes host OS, shell, GPU headroom, local VLM, Playwright browser, and GUI automation availability.
    Returns a compact dictionary + a 1-line `env_header` string safe for prompt injection across Windows/macOS/Linux.
    """
    import platform
    import sys
    import time
    import importlib.util

    global _CAPABILITIES_CACHE
    now = time.monotonic()
    if not force_refresh and _CAPABILITIES_CACHE and (now - _CAPABILITIES_CACHE[0]) < _CAPABILITIES_TTL:
        return dict(_CAPABILITIES_CACHE[1])

    sys_name = platform.system() or "Unknown"
    os_label = f"{sys_name} {platform.release()}".strip()
    shell_name = "PowerShell" if sys_name == "Windows" else os.path.basename(os.environ.get("SHELL", "/bin/bash"))
    win32_gui = (sys_name == "Windows")
    hw = get_realtime_gpu_headroom_mb(cache_ttl_s=_DEFAULT_GPU_CACHE_TTL_S)
    gpu_summary = hw.get("pill_display") or hw.get("gpu_name", "CPU")
    playwright_ok = importlib.util.find_spec("playwright") is not None

    vlm_model: Optional[str] = None
    try:
        from backend.core.visual_inspector import _resolve_vision_model
        from backend.core.paths import get_ollama_base_url
        vlm_model = _resolve_vision_model(get_ollama_base_url())
    except Exception:
        vlm_model = None

    gui_tag = "Win32 UIA/Clipboard" if win32_gui else "Headless/Non-Win32 (use terminal & Playwright)"
    vlm_tag = vlm_model or "none (ambient fallback)"
    pw_tag = "Playwright" if playwright_ok else "unavailable"
    env_header = (
        f"[ENV: OS={os_label} | Shell={shell_name} | Python={sys.version_info.major}.{sys.version_info.minor} "
        f"| Compute={gpu_summary} | GUI={gui_tag} | Browser={pw_tag} | LocalVLM={vlm_tag}]"
    )
    caps = {
        "os": sys_name,
        "os_label": os_label,
        "shell": shell_name,
        "win32_gui": win32_gui,
        "playwright_ok": playwright_ok,
        "vlm_model": vlm_model,
        "gpu_summary": gpu_summary,
        "env_header": env_header,
    }
    _CAPABILITIES_CACHE = (now, caps)
    return dict(caps)

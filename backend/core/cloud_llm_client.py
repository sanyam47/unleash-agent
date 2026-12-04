"""
Cloud LLM Provider Client (Bring Your Own Key - BYOK).
Enables Unleash-Agent to run on top of frontier cloud models:
- OpenRouter (Claude 3.5 Sonnet, DeepSeek-R1, GPT-4o, Llama 3.3 70B)
- OpenAI Direct (GPT-4o, o1, o3-mini)
- Anthropic Direct (Claude 3.5 Sonnet, Claude 3.5 Haiku)
- DeepSeek Direct (DeepSeek-V3, DeepSeek-Reasoner)
- Groq (Ultra-fast Llama 3.3 70B, DeepSeek-R1 Distill)
- Custom OpenAI-Compatible Base URL (vLLM, Together AI, LM Studio)

All API keys are encrypted at rest with AES-256-GCM via CredentialVault.
100% backward compatible: offline local Ollama remains the default.
"""

import os
import re
import json
import time
import hashlib
import urllib.request
import urllib.error
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import httpx

from backend.core.credential_vault import store_secret, get_secret, has_secret, delete_secret

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "cloud_llm_config.json"

CLOUD_PROVIDERS: Dict[str, Dict[str, Any]] = {
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "display_title": "OpenRouter (DeepSeek-R1 Free, Llama 3.3 Free, Claude 3.5)",
        "base_url": "https://openrouter.ai/api/v1/chat/completions",
        "default_model": "deepseek/deepseek-r1:free",
        "popular_models": [
            {"id": "deepseek/deepseek-r1:free", "name": "DeepSeek R1 (100% Free Reasoning)"},
            {"id": "meta-llama/llama-3.3-70b-instruct:free", "name": "Llama 3.3 70B Instruct (100% Free)"},
            {"id": "qwen/qwen-2.5-coder-32b-instruct:free", "name": "Qwen 2.5 Coder 32B (100% Free Coding)"},
            {"id": "google/gemini-2.0-flash-exp:free", "name": "Gemini 2.0 Flash (100% Free, 1M Context)"},
            {"id": "anthropic/claude-3.5-sonnet", "name": "Claude 3.5 Sonnet (Paid / Credits)"},
            {"id": "openai/gpt-4o", "name": "GPT-4o (Paid / Credits)"}
        ],
        "auth_type": "bearer",
        "doc_url": "https://openrouter.ai/keys"
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "display_title": "OpenAI Direct (GPT-4o, o1, o3-mini)",
        "base_url": "https://api.openai.com/v1/chat/completions",
        "default_model": "gpt-4o",
        "popular_models": [
            {"id": "gpt-4o", "name": "GPT-4o (Multimodal Omni)"},
            {"id": "gpt-4o-mini", "name": "GPT-4o Mini (High Speed)"},
            {"id": "o3-mini", "name": "o3-mini (High-Tier Reasoning)"},
            {"id": "o1", "name": "o1 (Deep Reasoning)"}
        ],
        "auth_type": "bearer",
        "doc_url": "https://platform.openai.com/api-keys"
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "display_title": "Anthropic Direct (Claude 3.5 Sonnet & Haiku)",
        "base_url": "https://api.anthropic.com/v1/messages",
        "default_model": "claude-3-5-sonnet-20241022",
        "popular_models": [
            {"id": "claude-3-5-sonnet-20241022", "name": "Claude 3.5 Sonnet (Best Coding LLM)"},
            {"id": "claude-3-5-haiku-20241022", "name": "Claude 3.5 Haiku (Lightning Fast)"}
        ],
        "auth_type": "anthropic",
        "doc_url": "https://console.anthropic.com/settings/keys"
    },
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "display_title": "DeepSeek Direct (DeepSeek-V3 & Reasoner R1)",
        "base_url": "https://api.deepseek.com/v1/chat/completions",
        "default_model": "deepseek-chat",
        "popular_models": [
            {"id": "deepseek-chat", "name": "DeepSeek-V3 (Chat & Coding)"},
            {"id": "deepseek-reasoner", "name": "DeepSeek-R1 (CoT Reasoning)"}
        ],
        "auth_type": "bearer",
        "doc_url": "https://platform.deepseek.com/api_keys"
    },
    "groq": {
        "id": "groq",
        "name": "Groq",
        "display_title": "Groq Cloud (LPU Ultra-Fast 300+ tok/s)",
        "base_url": "https://api.groq.com/openai/v1/chat/completions",
        "default_model": "llama-3.3-70b-versatile",
        "popular_models": [
            {"id": "llama-3.3-70b-versatile", "name": "Llama 3.3 70B (Versatile & High Limit)"},
            {"id": "qwen/qwen3.8-27b", "name": "Qwen 2.5 Coder 27B (Ultra-Fast Coding)"},
            {"id": "openai/gpt-oss-120b", "name": "GPT-OSS 120B (Flagship Reasoning)"},
            {"id": "openai/gpt-oss-20b", "name": "GPT-OSS 20B (High Speed)"}
        ],
        "auth_type": "bearer",
        "doc_url": "https://console.groq.com/keys"
    },
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini Direct",
        "display_title": "Google Gemini Direct (AI Studio — Gemini 2.5 Pro & Flash)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/models",
        "default_model": "gemini-2.5-pro",
        "popular_models": [
            {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro (Frontier Reasoning & Coding)"},
            {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash (Fast Multimodal Agent)"},
            {"id": "gemini-2.5-flash-lite", "name": "Gemini 2.5 Flash-Lite (Ultra-Low Latency)"}
        ],
        "auth_type": "gemini",
        "doc_url": "https://aistudio.google.com/apikey"
    },
    "custom": {
        "id": "custom",
        "name": "Custom OpenAI-Compatible",
        "display_title": "Custom Base URL (vLLM, LM Studio, Together, LocalAI)",
        "base_url": "http://localhost:8000/v1/chat/completions",
        "default_model": "default",
        "popular_models": [
            {"id": "default", "name": "Default Model Endpoint"}
        ],
        "auth_type": "bearer",
        "doc_url": ""
    }
}



# ---------------------------------------------------------------------------
# High-Performance Auth Status Cache & Dynamic Verification (Frontier Standard)
# ---------------------------------------------------------------------------
_AUTH_STATUS_CACHE: Dict[str, Dict[str, Any]] = {}
AUTH_CACHE_TTL_SEC = 900  # 15 minutes TTL for validated keys

def _get_key_hash(key: str) -> str:
    return hashlib.sha256((key or "").strip().encode("utf-8")).hexdigest()[:16]

def check_cached_auth(provider_id: str, api_key: str) -> Optional[Tuple[bool, str]]:
    """Returns (is_valid, message) if cached and unexpired, else None."""
    k_hash = _get_key_hash(api_key)
    entry = _AUTH_STATUS_CACHE.get(f"{provider_id}:{k_hash}")
    if entry and (time.time() - entry["timestamp"] < AUTH_CACHE_TTL_SEC):
        return entry["valid"], entry["message"]
    return None

def set_cached_auth(provider_id: str, api_key: str, valid: bool, message: str) -> None:
    """Stores key health verdict in memory."""
    k_hash = _get_key_hash(api_key)
    _AUTH_STATUS_CACHE[f"{provider_id}:{k_hash}"] = {
        "valid": valid,
        "message": message,
        "timestamp": time.time()
    }

def fast_preflight_auth_check(provider_id: str, api_key: str, custom_url: Optional[str] = None) -> Tuple[bool, str]:
    """
    Sub-second credential verification probe.
    Returns (True, message) if valid, or (False, error_detail) if definitively rejected.
    Fails OPEN (returns True) on transient network issues so offline/flaky connections never get blocked.
    """
    if not api_key or not api_key.strip():
        return False, "API key is empty."

    try:
        from backend.core.privacy_mode import is_air_gapped
        if is_air_gapped():
            return False, "Blocked: Air-Gapped offline privacy mode is active."
    except Exception:
        pass

    cached = check_cached_auth(provider_id, api_key)
    if cached is not None:
        return cached

    pid = provider_id.lower().strip()
    headers = {"User-Agent": "Mozilla/5.0 UnleashAgent/1.0"}

    # Probe configuration per provider
    probe_url = None
    if pid == "openrouter":
        probe_url = "https://openrouter.ai/api/v1/auth/key"
        headers["Authorization"] = f"Bearer {api_key.strip()}"
        headers["HTTP-Referer"] = "https://github.com/sanyam47/unleash-agent"
        headers["X-Title"] = "Unleash-Agent"
    elif pid == "openai":
        probe_url = "https://api.openai.com/v1/models"
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    elif pid == "groq":
        probe_url = "https://api.groq.com/openai/v1/models"
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    elif pid == "anthropic":
        probe_url = "https://api.anthropic.com/v1/models"
        headers["x-api-key"] = api_key.strip()
        headers["anthropic-version"] = "2023-06-01"
    elif pid == "deepseek":
        probe_url = "https://api.deepseek.com/models"
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    elif pid == "gemini":
        probe_url = "https://generativelanguage.googleapis.com/v1beta/models"
        headers["x-goog-api-key"] = api_key.strip()

    if not probe_url:
        # Custom or unsupported direct probe -> assume valid (fail-open)
        return True, "Dynamic verification bypassed for custom endpoint."

    try:
        # Strict 3.5s timeout for pre-flight probe
        probe_timeout = httpx.Timeout(connect=2.5, read=3.5, write=2.5, pool=2.5)
        with httpx.Client(timeout=probe_timeout, follow_redirects=True) as client:
            resp = client.get(probe_url, headers=headers)
            
            if resp.status_code == 200:
                set_cached_auth(pid, api_key, True, "Authentication verified.")
                return True, "Authentication verified."
            elif resp.status_code in (401, 403):
                err_text = ""
                try:
                    err_json = resp.json()
                    err_text = err_json.get("error", {}).get("message") or resp.text
                except Exception:
                    err_text = resp.text
                clean_err = f"API Key Invalid or Expired (HTTP {resp.status_code}): {err_text[:120]}"
                set_cached_auth(pid, api_key, False, clean_err)
                return False, clean_err
            elif resp.status_code == 402:
                err_text = "Insufficient credits / balance exhausted (HTTP 402)."
                set_cached_auth(pid, api_key, False, err_text)
                return False, err_text
            else:
                # 429, 500, etc. -> Fail OPEN so we don't block legitimate executions prematurely
                return True, f"Probe returned HTTP {resp.status_code} (fail-open granted)."
    except Exception as e:
        # Transient connection/DNS glitch -> Fail OPEN
        print(f"[CloudLLM Pre-Flight]: Auth probe notice for {pid}: {e}. Proceeding via fail-open.")
        return True, "Fail-open on probe network variance."


class CloudLlmManager:
    """Manages cloud LLM provider credentials, model routing, and unified inference."""

    @classmethod
    def load_config(cls) -> Dict[str, Any]:
        default_cfg = {
            "active_provider": None,
            "active_model": None,
            "providers": {}
        }
        if not CONFIG_FILE.exists():
            return default_cfg
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {**default_cfg, **data}
        except Exception:
            return default_cfg

    @classmethod
    def save_config(cls, cfg: Dict[str, Any]):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception as e:
            print(f"[CloudLlmManager] Error saving config: {e}")

    @classmethod
    def get_status(cls) -> Dict[str, Any]:
        """Returns public provider statuses without leaking decrypted keys."""
        cfg = cls.load_config()
        active_prov = cfg.get("active_provider")
        active_mod = cfg.get("active_model")

        statuses = []
        for pid, meta in CLOUD_PROVIDERS.items():
            has_key = has_secret(f"cloud_llm_{pid}")
            prov_cfg = cfg.get("providers", {}).get(pid, {})
            key_val = get_secret(f"cloud_llm_{pid}") or ""
            masked_key = (key_val[:6] + "••••" + key_val[-4:]) if len(key_val) >= 10 else ("••••" if has_key else "")

            statuses.append({
                "id": pid,
                "name": meta["name"],
                "display_title": meta["display_title"],
                "configured": has_key,
                "masked_key": masked_key,
                "active": (pid == active_prov),
                "model": prov_cfg.get("model", meta["default_model"]),
                "custom_url": prov_cfg.get("custom_url", meta["base_url"]),
                "popular_models": meta["popular_models"],
                "doc_url": meta["doc_url"]
            })

        return {
            "active_provider": active_prov,
            "active_model": active_mod,
            "providers": statuses
        }

    @classmethod
    def save_key(cls, provider: str, api_key: str, model: Optional[str] = None, custom_url: Optional[str] = None, set_active: bool = True) -> Dict[str, Any]:
        """Encrypts key into CredentialVault and updates provider config."""
        pid = provider.lower().strip()
        if pid not in CLOUD_PROVIDERS:
            raise ValueError(f"Unknown provider '{provider}'. Choose from: {list(CLOUD_PROVIDERS.keys())}")

        clean_key = str(api_key or "").strip()
        if clean_key == "KEEP_EXISTING":
            if not has_secret(f"cloud_llm_{pid}"):
                raise ValueError("No existing key found to keep.")
        else:
            if not clean_key and pid != "custom":
                raise ValueError("API Key cannot be empty.")
            # Save encrypted key in AES-256 vault
            store_secret(f"cloud_llm_{pid}", clean_key)

        cfg = cls.load_config()
        if "providers" not in cfg:
            cfg["providers"] = {}

        selected_model = (model or CLOUD_PROVIDERS[pid]["default_model"]).strip()
        cfg["providers"][pid] = {
            "configured": True,
            "model": selected_model,
            "custom_url": custom_url or CLOUD_PROVIDERS[pid]["base_url"],
            "last_updated": time.time()
        }

        if set_active:
            cfg["active_provider"] = pid
            cfg["active_model"] = f"cloud:{pid}:{selected_model}"

        cls.save_config(cfg)

        return {
            "status": "success",
            "provider": pid,
            "model": selected_model,
            "active_model": cfg.get("active_model"),
            "message": f"Successfully encrypted API key for {CLOUD_PROVIDERS[pid]['name']} in AES-256 vault."
        }

    @classmethod
    def remove_key(cls, provider: str) -> Dict[str, Any]:
        """Deletes encrypted key and resets active provider."""
        pid = provider.lower().strip()
        delete_secret(f"cloud_llm_{pid}")

        cfg = cls.load_config()
        if "providers" in cfg and pid in cfg["providers"]:
            del cfg["providers"][pid]

        if cfg.get("active_provider") == pid:
            cfg["active_provider"] = None
            cfg["active_model"] = None

        cls.save_config(cfg)
        return {"status": "success", "provider": pid, "message": f"Removed credentials for {pid}."}

    @classmethod
    def test_connection(cls, provider: str, api_key: Optional[str] = None, model: Optional[str] = None, custom_url: Optional[str] = None) -> Dict[str, Any]:
        """Sends a 1-token test prompt to verify authentication and connectivity."""
        try:
            from backend.core.privacy_mode import is_air_gapped
            if is_air_gapped():
                return {"status": "error", "message": "Blocked: Air-Gapped offline privacy mode is active."}
        except Exception:
            pass

        pid = provider.lower().strip()
        if pid not in CLOUD_PROVIDERS:
            return {"status": "error", "message": f"Unknown provider '{provider}'"}

        key_to_use = (api_key or get_secret(f"cloud_llm_{pid}") or "").strip()
        if not key_to_use and pid != "custom":
            return {"status": "error", "message": f"No API key provided or found in vault for '{pid}'."}

        meta = CLOUD_PROVIDERS[pid]
        target_model = model or meta["default_model"]
        target_url = custom_url or meta["base_url"]

        start_t = time.perf_counter()
        try:
            if meta["auth_type"] == "anthropic":
                # Anthropic Messages API
                payload = {
                    "model": target_model,
                    "max_tokens": 5,
                    "messages": [{"role": "user", "content": "Respond with 'OK'."}]
                }
                headers = {
                    "x-api-key": key_to_use,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json"
                }
            elif meta["auth_type"] == "gemini":
                target_url = f"{target_url.rstrip('/')}/{target_model}:generateContent"
                payload = {
                    "contents": [{"role": "user", "parts": [{"text": "Respond with 'OK'."}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8},
                }
                headers = {
                    "x-goog-api-key": key_to_use,
                    "content-type": "application/json"
                }
            else:
                # Standard OpenAI-Compatible API
                payload = {
                    "model": target_model,
                    "max_tokens": 5,
                    "messages": [{"role": "user", "content": "Respond with 'OK'."}],
                    "temperature": 0.1
                }
                headers = {
                    "Authorization": f"Bearer {key_to_use}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) UnleashAgent/1.0"
                }
                if pid == "openrouter":
                    headers["HTTP-Referer"] = "https://github.com/sanyam47/unleash-agent"
                    headers["X-Title"] = "Unleash-Agent"

            # Granular frontier timeout: 5s connect, 15s read
            test_timeout = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)
            with httpx.Client(timeout=test_timeout, follow_redirects=True) as client:
                resp = client.post(target_url, json=payload, headers=headers)
                if resp.status_code >= 400:
                    resp.raise_for_status()
                res_body = resp.json()

            dur_ms = round((time.perf_counter() - start_t) * 1000, 1)

            # Record success in auth cache
            set_cached_auth(pid, key_to_use, True, "Authentication verified.")

            # Extract greeting
            reply_text = ""
            if "choices" in res_body and res_body["choices"]:
                msg = res_body["choices"][0].get("message", {})
                reply_text = msg.get("content") or msg.get("reasoning") or ""
            elif "content" in res_body and isinstance(res_body["content"], list):
                reply_text = res_body["content"][0].get("text", "")
            elif "candidates" in res_body and res_body["candidates"]:
                parts = ((res_body["candidates"][0] or {}).get("content") or {}).get("parts") or []
                reply_text = "".join(str(p.get("text", "")) for p in parts if "text" in p)

            return {
                "status": "success",
                "provider": pid,
                "model": target_model,
                "latency_ms": dur_ms,
                "reply": str(reply_text or "").strip(),
                "message": f"Connection verified in {dur_ms}ms! Authentication successful."
            }

        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            err_msg = e.response.text
            try:
                err_json = e.response.json()
                err_detail = err_json.get("error", {}).get("message") or err_msg
            except Exception:
                err_detail = err_msg

            if code in (401, 403):
                set_cached_auth(pid, key_to_use, False, f"Invalid API Key (HTTP {code})")
                msg = f"Authentication Failed (HTTP {code}): Invalid or Expired API Key."
            elif code == 402:
                set_cached_auth(pid, key_to_use, False, "Insufficient Credits")
                msg = "Insufficient Credits / Account Balance Exhausted (HTTP 402)."
            elif code == 429:
                msg = "Rate Limit or Insufficient Quota (HTTP 429): Check your account balance."
            elif code == 404:
                msg = f"Model Not Found (HTTP 404): Model '{target_model}' may not be supported by your key."
            else:
                msg = f"API Error (HTTP {code}): {err_detail[:120]}"

            return {"status": "error", "http_code": code, "message": msg}

        except Exception as e:
            return {"status": "error", "message": f"Connection Error: {str(e)}"}

    @classmethod
    def get_configured_models(cls) -> List[Dict[str, Any]]:
        """Returns list of all configured cloud models for display in the model dropdown."""
        cfg = cls.load_config()
        configured = []
        for pid, pdata in cfg.get("providers", {}).items():
            if not has_secret(f"cloud_llm_{pid}") and pid != "custom":
                continue
            meta = CLOUD_PROVIDERS.get(pid, {})
            model_id = pdata.get("model", meta.get("default_model", "default"))
            configured.append({
                "id": f"cloud:{pid}:{model_id}",
                "name": f"Cloud: {meta.get('name', pid)} ({model_id})",
                "provider": pid,
                "model": model_id,
                "is_cloud": True,
                "parameter_size": "Frontier Cloud",
                "size_gb": 0.0,
                "quantization": "API"
            })
        return configured


def is_cloud_model(model_name: str) -> bool:
    """Detects whether a model identifier represents a cloud provider endpoint."""
    if not model_name:
        return False
    m = model_name.lower().strip()
    if m.startswith("cloud:"):
        return True
    # Known cloud model patterns if passed directly
    if any(m.startswith(prefix) for prefix in ("claude-3", "gpt-4", "o1", "o3", "deepseek-chat", "deepseek-reasoner", "anthropic/", "deepseek/")):
        return True
    return False


def parse_cloud_model_string(model_name: str) -> Tuple[str, str]:
    """
    Parses a cloud model string into (provider_id, actual_model_name).
    Supports:
      'cloud:groq:llama-3.3-70b-versatile' -> ('groq', 'llama-3.3-70b-versatile')
      'Cloud: Groq (llama-3.3-70b-versatile)' -> ('groq', 'llama-3.3-70b-versatile')
      'cloud:openrouter:cohere/north-mini-code:free' -> ('openrouter', 'cohere/north-mini-code:free')
    """
    clean_model = (model_name or "").strip()
    lower_model = clean_model.lower()
    
    provider_id = "openrouter"
    actual_model = clean_model

    if "(" in clean_model and ")" in clean_model:
        inner = re.search(r'\((.*?)\)', clean_model)
        if inner:
            actual_model = inner.group(1).strip()
        if "groq" in lower_model:
            provider_id = "groq"
        elif "anthropic" in lower_model or "claude" in lower_model:
            provider_id = "anthropic" if has_secret("cloud_llm_anthropic") else "openrouter"
        elif "openai" in lower_model or "gpt" in lower_model:
            provider_id = "openai" if has_secret("cloud_llm_openai") else "openrouter"
        elif "deepseek" in lower_model:
            provider_id = "deepseek" if has_secret("cloud_llm_deepseek") else "openrouter"
        elif "openrouter" in lower_model:
            provider_id = "openrouter"
    elif lower_model.startswith("cloud:"):
        parts = clean_model.split(":", 2)
        if len(parts) >= 3:
            provider_id = parts[1].strip().lower()
            actual_model = parts[2].strip()
        elif len(parts) == 2:
            provider_id = parts[1].strip().lower()
            actual_model = CLOUD_PROVIDERS.get(provider_id, {}).get("default_model", "gpt-4o")
    else:
        if "groq" in lower_model:
            provider_id = "groq"
        elif "claude" in lower_model:
            provider_id = "anthropic" if has_secret("cloud_llm_anthropic") else "openrouter"
        elif "gpt" in lower_model or lower_model.startswith("o1") or lower_model.startswith("o3"):
            provider_id = "openai" if has_secret("cloud_llm_openai") else "openrouter"
        elif "deepseek" in lower_model:
            provider_id = "deepseek" if has_secret("cloud_llm_deepseek") else "openrouter"

    return provider_id, actual_model


def _parse_tool_arguments(raw_args: Any) -> Dict[str, Any]:
    """Parses OpenAI/Anthropic/Ollama tool arguments into a dict safely."""
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        txt = raw_args.strip()
        if not txt:
            return {}
        try:
            loaded = json.loads(txt)
            if isinstance(loaded, dict):
                return loaded
        except Exception:
            pass
    return {}


def _to_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes internal tool_calls / tool messages into strict OpenAI Chat Completions format."""
    out: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant" and msg.get("tool_calls"):
            oa_tcs = []
            for idx, tc in enumerate(msg["tool_calls"]):
                if "function" in tc:
                    oa_tcs.append(tc)
                else:
                    tc_id = str(tc.get("id") or f"call_{idx}_{int(time.time() * 1000) % 100000}")
                    args_obj = tc.get("arguments") or {}
                    args_str = json.dumps(args_obj) if isinstance(args_obj, dict) else str(args_obj)
                    oa_tcs.append({
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": str(tc.get("name") or ""), "arguments": args_str},
                    })
            out.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": oa_tcs,
            })
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": str(msg.get("tool_call_id") or "call_0"),
                "content": str(msg.get("content") or ""),
            })
        else:
            out.append({"role": role, "content": msg.get("content", "")})
    return out


def _to_anthropic_payload(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Any, List[Dict[str, Any]], Optional[List[Dict[str, Any]]]]:
    """Converts internal messages + OpenAI tool defs into Anthropic Messages API shape with prompt-cache breakpoints."""
    system_parts: List[str] = []
    anth_msgs: List[Dict[str, Any]] = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            if content:
                system_parts.append(str(content))
            continue

        if role == "assistant" and msg.get("tool_calls"):
            blocks: List[Dict[str, Any]] = []
            if str(content or "").strip():
                blocks.append({"type": "text", "text": str(content)})
            for idx, tc in enumerate(msg["tool_calls"]):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_id = str(tc.get("id") or f"toolu_{idx}")
                tc_name = str(tc.get("name") or fn.get("name") or "")
                tc_args = _parse_tool_arguments(tc.get("arguments") if "arguments" in tc else fn.get("arguments"))
                blocks.append({
                    "type": "tool_use",
                    "id": tc_id,
                    "name": tc_name,
                    "input": tc_args,
                })
            anth_msgs.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            tr_block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or "toolu_0"),
                "content": str(content or ""),
            }
            if anth_msgs and anth_msgs[-1].get("role") == "user" and isinstance(anth_msgs[-1].get("content"), list):
                anth_msgs[-1]["content"].append(tr_block)
            else:
                anth_msgs.append({"role": "user", "content": [tr_block]})
        else:
            if anth_msgs and anth_msgs[-1].get("role") == role and isinstance(anth_msgs[-1].get("content"), str):
                anth_msgs[-1]["content"] = f"{anth_msgs[-1]['content']}\n\n{content}".strip()
            else:
                anth_msgs.append({"role": role, "content": str(content or "")})

    if not anth_msgs:
        anth_msgs = [{"role": "user", "content": "Proceed."}]

    # Mark stable conversation prefix breakpoint (-3) with ephemeral cache_control on multi-turn agent loops
    if len(anth_msgs) >= 4:
        bp_msg = anth_msgs[-3]
        bp_content = bp_msg.get("content")
        if isinstance(bp_content, str) and bp_content.strip():
            bp_msg["content"] = [{"type": "text", "text": bp_content, "cache_control": {"type": "ephemeral"}}]
        elif isinstance(bp_content, list) and bp_content and isinstance(bp_content[-1], dict):
            bp_content[-1]["cache_control"] = {"type": "ephemeral"}

    anth_tools = None
    if tools:
        anth_tools = []
        for t in tools:
            fn = t.get("function") if t.get("type") == "function" else t
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            anth_tools.append({
                "name": str(fn["name"]),
                "description": str(fn.get("description") or ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            })
        if anth_tools:
            anth_tools[-1]["cache_control"] = {"type": "ephemeral"}

    sys_joined = "\n\n".join(system_parts).strip()
    sys_payload: Any = (
        [{"type": "text", "text": sys_joined, "cache_control": {"type": "ephemeral"}}]
        if (sys_joined and (len(sys_joined) >= 1024 or anth_tools))
        else sys_joined
    )
    return sys_payload, anth_msgs, anth_tools


def _sanitize_gemini_schema(schema: Any) -> Any:
    """Recursively strips unsupported keys so OpenAI JSON schemas validate under Gemini REST."""
    if isinstance(schema, list):
        return [_sanitize_gemini_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned: Dict[str, Any] = {}
    for k, v in schema.items():
        if k in ("$schema", "additionalProperties", "default"):
            continue
        cleaned[k] = _sanitize_gemini_schema(v)
    return cleaned


def _to_gemini_payload(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    temperature: float = 0.35,
    max_tokens: int = 8192,
) -> Dict[str, Any]:
    """Converts internal messages + OpenAI tool defs into Google Gemini v1beta generateContent payload."""
    system_parts: List[str] = []
    contents: List[Dict[str, Any]] = []
    id_to_name: Dict[str, str] = {}

    for msg in messages:
        role = msg.get("role", "user")
        content = str(msg.get("content") or "")
        if role == "system":
            if content.strip():
                system_parts.append(content.strip())
            continue

        if role == "assistant":
            parts: List[Dict[str, Any]] = []
            if content.strip():
                parts.append({"text": content})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_id = str(tc.get("id") or f"gem_{idx}")
                tc_name = str(tc.get("name") or fn.get("name") or "")
                if tc_name:
                    id_to_name[tc_id] = tc_name
                    tc_args = _parse_tool_arguments(tc.get("arguments") if "arguments" in tc else fn.get("arguments"))
                    fc_part: Dict[str, Any] = {"functionCall": {"name": tc_name, "args": tc_args}}
                    sig = tc.get("thought_signature") or tc.get("thoughtSignature")
                    if sig:
                        fc_part["thoughtSignature"] = sig
                    parts.append(fc_part)
            if not parts:
                parts.append({"text": ""})
            contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            fn_name = str(msg.get("name") or id_to_name.get(tc_id) or "tool")
            fr_part = {"functionResponse": {"name": fn_name, "response": {"output": content}}}
            if contents and contents[-1].get("role") == "user" and any("functionResponse" in p for p in contents[-1].get("parts", [])):
                contents[-1]["parts"].append(fr_part)
            else:
                contents.append({"role": "user", "parts": [fr_part]})
        else:
            if contents and contents[-1].get("role") == "user" and all("text" in p for p in contents[-1].get("parts", [])):
                contents[-1]["parts"].append({"text": content})
            else:
                contents.append({"role": "user", "parts": [{"text": content or "Proceed."}]})

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Proceed."}]}]

    payload: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        },
    }
    if system_parts:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    if tools:
        decls = []
        for t in tools:
            fn = t.get("function") if t.get("type") == "function" else t
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            params = _sanitize_gemini_schema(fn.get("parameters") or {"type": "object", "properties": {}})
            decl: Dict[str, Any] = {
                "name": str(fn["name"]),
                "description": str(fn.get("description") or ""),
            }
            if isinstance(params, dict) and params.get("properties"):
                decl["parameters"] = params
            decls.append(decl)
        if decls:
            payload["tools"] = [{"functionDeclarations": decls}]
    return payload


def _extract_normalized_response(res_data: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]], int]:
    """Extracts unified (content, normalized_tool_calls, output_tokens) across OpenAI, Anthropic & Gemini responses."""
    content = ""
    token_count = 0
    tool_calls: List[Dict[str, Any]] = []

    if "choices" in res_data and res_data["choices"]:
        choice = res_data["choices"][0]
        msg = choice.get("message", {})
        raw_content = msg.get("content")
        if raw_content is None:
            raw_content = msg.get("reasoning") or msg.get("reasoning_content") or choice.get("text", "")
        content = str(raw_content or "")
        token_count = int(res_data.get("usage", {}).get("completion_tokens", 0) or 0)
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or tc.get("name") or "").strip()
            if not name:
                continue
            raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments")
            tool_calls.append({
                "id": str(tc.get("id") or f"call_{idx}"),
                "name": name,
                "arguments": _parse_tool_arguments(raw_args),
            })
    elif "content" in res_data and isinstance(res_data["content"], list):
        text_parts: List[str] = []
        for block in res_data["content"]:
            b_type = block.get("type")
            if b_type == "text":
                text_parts.append(str(block.get("text", "")))
            elif b_type == "tool_use" and block.get("name"):
                tool_calls.append({
                    "id": str(block.get("id") or f"toolu_{len(tool_calls)}"),
                    "name": str(block["name"]),
                    "arguments": _parse_tool_arguments(block.get("input")),
                })
        content = "".join(text_parts)
        token_count = int(res_data.get("usage", {}).get("output_tokens", 0) or 0)
    elif "candidates" in res_data and res_data["candidates"]:
        cand = res_data["candidates"][0] or {}
        parts = (cand.get("content") or {}).get("parts") or []
        text_parts = []
        for idx, part in enumerate(parts):
            if "text" in part and part["text"]:
                text_parts.append(str(part["text"]))
            elif "functionCall" in part and isinstance(part["functionCall"], dict):
                fc = part["functionCall"]
                fc_name = str(fc.get("name") or "").strip()
                if fc_name:
                    tc_obj: Dict[str, Any] = {
                        "id": f"gem_{idx}_{fc_name}",
                        "name": fc_name,
                        "arguments": _parse_tool_arguments(fc.get("args")),
                    }
                    sig = part.get("thoughtSignature") or part.get("thought_signature")
                    if sig:
                        tc_obj["thought_signature"] = sig
                    tool_calls.append(tc_obj)
        content = "".join(text_parts)
        token_count = int((res_data.get("usageMetadata") or {}).get("candidatesTokenCount", 0) or 0)

    return content, tool_calls, token_count


def _extract_usage_metrics(res_data: Dict[str, Any]) -> Dict[str, int]:
    """Extracts prompt_tokens & cached_tokens across OpenAI, Anthropic & Gemini responses."""
    usage = res_data.get("usage") if isinstance(res_data.get("usage"), dict) else {}
    gemini_meta = res_data.get("usageMetadata") if isinstance(res_data.get("usageMetadata"), dict) else {}
    prompt_tokens = int(
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or gemini_meta.get("promptTokenCount")
        or 0
    )
    oa_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached_tokens = int(
        oa_details.get("cached_tokens")
        or usage.get("cache_read_input_tokens")
        or gemini_meta.get("cachedContentTokenCount")
        or 0
    )
    cache_creation_tokens = int(usage.get("cache_creation_input_tokens") or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": cache_creation_tokens,
    }


def _stream_cloud_sse_response(
    client: Any,
    target_url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    auth_type: str,
    on_token: Any,
) -> Dict[str, Any]:
    """
    Streams SSE chunks across OpenAI-compatible, Anthropic Messages & Gemini REST APIs,
    emitting text deltas live via `on_token(delta)` while assembling native `tool_calls`
    deltas and prompt-cache usage metrics.
    """
    stream_payload = dict(payload)
    if auth_type != "gemini":
        stream_payload["stream"] = True

    streamed_parts: List[str] = []
    streamed_tokens = 0
    prompt_tokens = 0
    cached_tokens = 0
    cache_creation_tokens = 0
    oa_tc_buf: Dict[int, Dict[str, Any]] = {}
    anth_tc_buf: Dict[int, Dict[str, Any]] = {}
    gemini_calls: List[Dict[str, Any]] = []

    with client.stream("POST", target_url, json=stream_payload, headers=headers) as resp:
        if resp.status_code >= 400:
            resp.read()
            resp.raise_for_status()

        for raw_line in resp.iter_lines():
            line = (raw_line or "").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                chunk = json.loads(data_str)
            except Exception:
                continue

            # Usage accounting across chunk formats
            if isinstance(chunk.get("usage"), dict):
                u = chunk["usage"]
                if u.get("completion_tokens") or u.get("output_tokens"):
                    streamed_tokens = int(u.get("completion_tokens") or u.get("output_tokens") or streamed_tokens)
                u_met = _extract_usage_metrics({"usage": u})
                prompt_tokens = u_met["prompt_tokens"] or prompt_tokens
                cached_tokens = u_met["cached_tokens"] or cached_tokens
                cache_creation_tokens = u_met["cache_creation_tokens"] or cache_creation_tokens

            if chunk.get("type") == "message_start" and isinstance(chunk.get("message"), dict):
                m_met = _extract_usage_metrics({"usage": chunk["message"].get("usage") or {}})
                prompt_tokens = m_met["prompt_tokens"] or prompt_tokens
                cached_tokens = m_met["cached_tokens"] or cached_tokens
                cache_creation_tokens = m_met["cache_creation_tokens"] or cache_creation_tokens

            if isinstance(chunk.get("usageMetadata"), dict):
                gm = chunk["usageMetadata"]
                if gm.get("candidatesTokenCount"):
                    streamed_tokens = int(gm["candidatesTokenCount"])
                g_met = _extract_usage_metrics({"usageMetadata": gm})
                prompt_tokens = g_met["prompt_tokens"] or prompt_tokens
                cached_tokens = g_met["cached_tokens"] or cached_tokens

            delta = ""
            # 1. OpenAI-compatible SSE chunk (content + delta.tool_calls[])
            if "choices" in chunk and chunk["choices"]:
                c_delta = chunk["choices"][0].get("delta") or {}
                raw_txt = c_delta.get("content")
                if raw_txt is None:
                    raw_txt = c_delta.get("reasoning") or c_delta.get("reasoning_content")
                if raw_txt:
                    delta = str(raw_txt)
                for tc_delta in c_delta.get("tool_calls") or []:
                    idx = int(tc_delta.get("index", 0) or 0)
                    slot = oa_tc_buf.setdefault(idx, {"id": "", "name": "", "arg_chunks": []})
                    if tc_delta.get("id"):
                        slot["id"] = str(tc_delta["id"])
                    fn_d = tc_delta.get("function") if isinstance(tc_delta.get("function"), dict) else {}
                    if fn_d.get("name"):
                        slot["name"] += str(fn_d["name"])
                    if fn_d.get("arguments") is not None:
                        slot["arg_chunks"].append(str(fn_d["arguments"]))
            # 2. Anthropic SSE events (content_block_start + text_delta / input_json_delta)
            elif chunk.get("type") == "content_block_start":
                cb = chunk.get("content_block") or {}
                if cb.get("type") == "tool_use" and cb.get("name"):
                    idx = int(chunk.get("index", len(anth_tc_buf)) or 0)
                    anth_tc_buf[idx] = {
                        "id": str(cb.get("id") or f"toolu_{idx}"),
                        "name": str(cb["name"]),
                        "input_obj": cb.get("input") if isinstance(cb.get("input"), dict) and cb.get("input") else None,
                        "arg_chunks": [],
                    }
            elif chunk.get("type") == "content_block_delta":
                d_obj = chunk.get("delta") or {}
                d_type = d_obj.get("type")
                if d_type == "input_json_delta":
                    idx = int(chunk.get("index", 0) or 0)
                    slot = anth_tc_buf.setdefault(idx, {"id": f"toolu_{idx}", "name": "", "input_obj": None, "arg_chunks": []})
                    if d_obj.get("partial_json"):
                        slot["arg_chunks"].append(str(d_obj["partial_json"]))
                else:
                    delta = str(d_obj.get("text") or "")
            # 3. Gemini SSE chunk (parts[].text + parts[].functionCall)
            elif "candidates" in chunk and chunk["candidates"]:
                parts = ((chunk["candidates"][0] or {}).get("content") or {}).get("parts") or []
                txt_bits: List[str] = []
                for p in parts:
                    if "text" in p and p["text"]:
                        txt_bits.append(str(p["text"]))
                    elif "functionCall" in p and isinstance(p["functionCall"], dict):
                        fc = p["functionCall"]
                        fc_name = str(fc.get("name") or "").strip()
                        if fc_name:
                            tc_obj_s: Dict[str, Any] = {
                                "id": f"gem_{len(gemini_calls)}_{fc_name}",
                                "name": fc_name,
                                "arguments": _parse_tool_arguments(fc.get("args")),
                            }
                            sig = p.get("thoughtSignature") or p.get("thought_signature")
                            if sig:
                                tc_obj_s["thought_signature"] = sig
                            gemini_calls.append(tc_obj_s)
                delta = "".join(txt_bits)

            if delta:
                streamed_parts.append(delta)
                streamed_tokens += max(1, len(delta) // 4)
                try:
                    on_token(delta)
                except Exception:
                    pass

    tool_calls: List[Dict[str, Any]] = []
    if oa_tc_buf:
        for idx in sorted(oa_tc_buf.keys()):
            slot = oa_tc_buf[idx]
            if slot.get("name"):
                tool_calls.append({
                    "id": slot["id"] or f"call_{idx}",
                    "name": slot["name"].strip(),
                    "arguments": _parse_tool_arguments("".join(slot["arg_chunks"])),
                })
    elif anth_tc_buf:
        for idx in sorted(anth_tc_buf.keys()):
            slot = anth_tc_buf[idx]
            if slot.get("name"):
                raw_json = "".join(slot["arg_chunks"]).strip()
                args_dict = _parse_tool_arguments(raw_json) if raw_json else (slot.get("input_obj") or {})
                tool_calls.append({
                    "id": slot["id"] or f"toolu_{idx}",
                    "name": slot["name"].strip(),
                    "arguments": args_dict,
                })
    elif gemini_calls:
        tool_calls = gemini_calls

    return {
        "content": "".join(streamed_parts),
        "tool_calls": tool_calls,
        "native_tools_unsupported": False,
        "eval_count": streamed_tokens,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": cache_creation_tokens,
    }


_THREAD_STREAM_STATE = __import__("threading").local()


def set_thread_token_callback(cb: Optional[Any]) -> Optional[Any]:
    """Sets a thread-local streaming token callback and returns the previous callback."""
    prev = getattr(_THREAD_STREAM_STATE, "on_token", None)
    _THREAD_STREAM_STATE.on_token = cb
    return prev


def get_thread_token_callback() -> Optional[Any]:
    """Returns the active thread-local streaming token callback if any."""
    return getattr(_THREAD_STREAM_STATE, "on_token", None)


def call_cloud_llm_chat(
    model: str,
    messages: List[Dict[str, Any]],
    temperature: float = 0.35,
    max_tokens: int = 4096,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Any] = None,
    on_token: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Executes a chat completion against the configured Cloud LLM API.
    Supports native structured `tools` / `tool_calls` across OpenAI-compatible
    endpoints (OpenAI, OpenRouter, DeepSeek, Groq) and Anthropic Messages API,
    with automatic transient retries and zero-crash fallback if tools are unsupported.
    """
    try:
        from backend.core.privacy_mode import is_air_gapped
        if is_air_gapped():
            raise PermissionError("Cloud LLM API calls are disabled while Air-Gapped Local Privacy Mode is active.")
    except PermissionError:
        raise
    except Exception:
        pass

    provider_id, actual_model = parse_cloud_model_string(model)

    cfg = CloudLlmManager.load_config()
    prov_cfg = cfg.get("providers", {}).get(provider_id, {})
    meta = CLOUD_PROVIDERS.get(provider_id, CLOUD_PROVIDERS["openrouter"])

    target_url = prov_cfg.get("custom_url") or meta["base_url"]
    api_key = get_secret(f"cloud_llm_{provider_id}") or ""

    if not api_key and provider_id != "custom":
        raise ValueError(
            f"No API key configured for Cloud Provider '{provider_id}'. "
            f"Please save your API key in the UI under Connect Cloud LLM."
        )

    if on_token is None:
        on_token = get_thread_token_callback()

    start_t = time.perf_counter()

    if meta["auth_type"] == "anthropic":
        system_content, anthropic_messages, anth_tools = _to_anthropic_payload(messages, tools=tools)
        payload: Dict[str, Any] = {
            "model": actual_model,
            "max_tokens": max_tokens,
            "messages": anthropic_messages,
            "temperature": temperature
        }
        if system_content:
            payload["system"] = system_content
        if anth_tools:
            payload["tools"] = anth_tools

        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) UnleashAgent/1.0"
        }
    elif meta["auth_type"] == "gemini":
        payload = _to_gemini_payload(messages, tools=tools, temperature=temperature, max_tokens=max_tokens)
        action_verb = "streamGenerateContent" if callable(on_token) else "generateContent"
        target_url = f"{target_url.rstrip('/')}/{actual_model}:{action_verb}"
        if action_verb == "streamGenerateContent":
            target_url += "?alt=sse"
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) UnleashAgent/1.0"
        }
    else:
        payload = {
            "model": actual_model,
            "messages": _to_openai_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        if callable(on_token) and provider_id in ("openai", "openrouter"):
            payload["stream_options"] = {"include_usage": True}
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) UnleashAgent/1.0"
        }
        if provider_id == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/sanyam47/unleash-agent"
            headers["X-Title"] = "Unleash-Agent"

    if provider_id != "custom":
        is_valid, auth_msg = fast_preflight_auth_check(provider_id, api_key, target_url)
        if not is_valid:
            print(f"[CloudLLM Pre-Flight Rejection]: Provider '{provider_id}' rejected auth: {auth_msg}")
            raise RuntimeError(f"Cloud LLM Authentication Failed: {auth_msg}. Please update key in Settings or switch to Ollama.")

    cloud_timeout = httpx.Timeout(
        connect=10.0,
        read=180.0,
        write=15.0,
        pool=10.0
    )

    max_retries = 3
    backoff = 2.0
    res_data = None
    last_err = None
    native_tools_unsupported = False

    for attempt in range(max_retries):
        try:
            with httpx.Client(timeout=cloud_timeout, follow_redirects=True) as client:
                if callable(on_token):
                    stream_res = _stream_cloud_sse_response(
                        client,
                        target_url,
                        payload,
                        headers,
                        meta["auth_type"],
                        on_token,
                    )
                    stream_res["native_tools_unsupported"] = native_tools_unsupported
                    stream_res["duration_sec"] = time.perf_counter() - start_t
                    set_cached_auth(provider_id, api_key, True, "Authentication verified.")
                    return stream_res

                response = client.post(target_url, json=payload, headers=headers)
                if response.status_code >= 400:
                    response.raise_for_status()
                res_data = response.json()
                set_cached_auth(provider_id, api_key, True, "Authentication verified.")
                break

        except httpx.HTTPStatusError as e:
            last_err = e
            code = e.response.status_code
            err_body = e.response.text
            try:
                err_detail = e.response.json().get("error", {}).get("message", err_body)
            except Exception:
                err_detail = err_body

            if code in (401, 403):
                set_cached_auth(provider_id, api_key, False, f"HTTP {code}: {err_detail[:80]}")
                raise RuntimeError(f"Cloud LLM API error (HTTP {code}): {err_detail[:200]}") from e
            elif code == 402:
                set_cached_auth(provider_id, api_key, False, "HTTP 402: Insufficient credits")
                raise RuntimeError("Cloud LLM API error (HTTP 402): Insufficient credits or quota exhausted.") from e
            elif code in (400, 422) and "stream_options" in payload and "stream_options" in err_detail.lower():
                payload.pop("stream_options", None)
                continue
            elif code in (400, 422) and "tools" in payload and any(tok in err_detail.lower() for tok in ("tool", "function", "unsupported", "schema")):
                print(f"[CloudLLM] Model '{actual_model}' rejected native tools (HTTP {code}); retrying without tools fallback.")
                payload.pop("tools", None)
                payload.pop("tool_choice", None)
                native_tools_unsupported = True
                continue
            elif code in (429, 502, 503, 504) and attempt < max_retries - 1:
                wait_s = backoff
                if code == 429:
                    ra = e.response.headers.get("retry-after")
                    if ra:
                        try:
                            wait_s = max(wait_s, float(ra))
                        except ValueError:
                            pass
                    m_wait = re.search(r"(?:try again|retry)\s+in\s+(\d+(?:\.\d+)?)\s*(ms|s)", err_detail or "", re.IGNORECASE)
                    if m_wait:
                        val = float(m_wait.group(1))
                        if m_wait.group(2).lower() == "ms":
                            val /= 1000.0
                        wait_s = max(wait_s, val + 0.5)
                    wait_s = min(wait_s, 25.0)
                print(f"[CloudLLM] Transient HTTP {code} (attempt {attempt+1}/{max_retries}). Backing off for {wait_s:.1f}s...")
                time.sleep(wait_s)
                backoff *= 2.0
                continue

            raise RuntimeError(f"Cloud LLM API error (HTTP {code}): {err_detail[:200]}") from e

        except (httpx.ConnectError, httpx.RemoteProtocolError) as e:
            last_err = e
            if attempt < max_retries - 1:
                print(f"[CloudLLM] Transient network error (attempt {attempt+1}/{max_retries}): {e}. Retrying in {backoff:.1f}s...")
                time.sleep(backoff)
                backoff *= 2.0
                continue
            raise RuntimeError(f"Cloud LLM network failure after {max_retries} attempts: {e}") from e

        except httpx.ConnectTimeout as e:
            last_err = e
            print(f"[CloudLLM Connect Timeout]: Failed to connect to {target_url} within 10s.")
            raise RuntimeError("Cloud LLM Connection Timeout (10s): Remote server is unreachable or gateway stalled.") from e

        except httpx.ReadTimeout as e:
            last_err = e
            print(f"[CloudLLM Read Timeout]: Remote server failed to generate response within 180s.")
            raise RuntimeError("Cloud LLM Read Timeout (180s): Generation exceeded limit.") from e

        except Exception as e:
            last_err = e
            raise e

    if res_data is None:
        raise RuntimeError(f"Cloud LLM request failed after {max_retries} retries: {last_err}")

    dur = time.perf_counter() - start_t
    content, tool_calls, token_count = _extract_normalized_response(res_data)
    usage_met = _extract_usage_metrics(res_data)

    return {
        "content": content,
        "tool_calls": tool_calls,
        "native_tools_unsupported": native_tools_unsupported,
        "eval_count": token_count,
        "prompt_tokens": usage_met["prompt_tokens"],
        "cached_tokens": usage_met["cached_tokens"],
        "cache_creation_tokens": usage_met["cache_creation_tokens"],
        "duration_sec": dur,
    }

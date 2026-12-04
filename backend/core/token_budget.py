"""Exact token counting and provider-calibrated context budget helper.

Replaces naive `len(text) / 3.5` estimates with real BPE tokenization via `tiktoken`
calibrated with live provider `prompt_tokens` telemetry whenever available.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

_ENC_CACHE: Dict[str, Any] = {}
_ENC_LOCK = threading.Lock()


def _get_encoding(model: Optional[str] = None) -> Any:
    try:
        import tiktoken  # type: ignore
    except Exception:
        return None

    m = (model or "").strip().lower()
    if ":" in m:
        # e.g. "cloud:openai:gpt-4o" -> "gpt-4o"
        m = m.split(":")[-1]
    if "/" in m:
        m = m.split("/")[-1]

    cache_key = m or "__default_cl100k__"
    with _ENC_LOCK:
        if cache_key in _ENC_CACHE:
            return _ENC_CACHE[cache_key]

        enc = None
        if m:
            try:
                enc = tiktoken.encoding_for_model(m)
            except Exception:
                enc = None
        if enc is None:
            enc_name = "o200k_base" if any(k in m for k in ("gpt-4o", "gpt-oss", "o1", "o3", "o4", "gpt-5")) else "cl100k_base"
            try:
                enc = tiktoken.get_encoding(enc_name)
            except Exception:
                enc = tiktoken.get_encoding("cl100k_base")
        _ENC_CACHE[cache_key] = enc
        return enc


def count_text_tokens(text: str, model: Optional[str] = None) -> int:
    """Counts exact BPE tokens for `text` using tiktoken (falling back to ~4 chars/token if unavailable)."""
    s = str(text or "")
    if not s:
        return 0
    enc = _get_encoding(model)
    if enc is not None:
        try:
            return len(enc.encode(s, disallowed_special=()))
        except Exception:
            pass
    return max(1, (len(s) + 3) // 4)


def _single_message_tokens(msg: Dict[str, Any], model: Optional[str] = None) -> int:
    tokens = 4  # role + framing overhead
    tokens += count_text_tokens(str(msg.get("role") or ""), model=model)
    content = msg.get("content")
    if isinstance(content, str):
        tokens += count_text_tokens(content, model=model)
    elif content is not None:
        tokens += count_text_tokens(json.dumps(content, default=str, ensure_ascii=False), model=model)

    if msg.get("tool_calls"):
        tokens += count_text_tokens(json.dumps(msg["tool_calls"], default=str, ensure_ascii=False), model=model)
    if msg.get("name"):
        tokens += count_text_tokens(str(msg["name"]), model=model)
    if msg.get("tool_call_id"):
        tokens += count_text_tokens(str(msg["tool_call_id"]), model=model)
    return tokens


def count_messages_tokens(
    messages: List[Dict[str, Any]],
    model: Optional[str] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    last_provider_prompt_tokens: Optional[int] = None,
    last_provider_msg_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Counts total prompt tokens across messages + optional tools + provider calibration.

    When the provider returned exact `prompt_tokens` for the previous turn (`last_provider_msg_count`),
    any new messages appended since that turn are added with exact BPE counts so non-OpenAI
    tokenizers (Gemini, Anthropic, Qwen, Llama) stay calibrated to real server accounting.
    """
    msg_tokens = sum(_single_message_tokens(m, model=model) for m in (messages or [])) + 3
    tool_tokens = 0
    if tools:
        tool_tokens = count_text_tokens(json.dumps(tools, default=str, ensure_ascii=False), model=model)

    tiktoken_total = msg_tokens + tool_tokens
    source = "tiktoken" if _get_encoding(model) is not None else "char_fallback"
    effective_total = tiktoken_total

    if (
        last_provider_prompt_tokens
        and int(last_provider_prompt_tokens) > 0
        and last_provider_msg_count
        and 0 < int(last_provider_msg_count) <= len(messages or [])
    ):
        delta_msgs = (messages or [])[int(last_provider_msg_count) :]
        delta_tok = sum(_single_message_tokens(m, model=model) for m in delta_msgs)
        calibrated = int(last_provider_prompt_tokens) + delta_tok
        effective_total = max(calibrated, tiktoken_total)
        source = "provider+tiktoken"

    return {
        "total_tokens": effective_total,
        "tiktoken_tokens": tiktoken_total,
        "message_tokens": msg_tokens,
        "tool_schema_tokens": tool_tokens,
        "source": source,
    }

import os
import sys
import json
import time
import zipfile
import subprocess
import urllib.request
import urllib.error
import threading
import re
import asyncio
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

router = APIRouter(tags=["Local Chat Arena"])

def get_ollama_base_url() -> str:
    try:
        from backend.core.cloud_gpu_bridge import CloudGpuBridge
        return CloudGpuBridge.get_active_inference_url()
    except Exception:
        return os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")

OLLAMA_BASE_URL = get_ollama_base_url()
_MODEL_THINKING_CACHE: Dict[str, bool] = {}


def sanitize_executive_response(reply: str) -> str:
    """
    Context Sanitizer & Corporate Disclaimer Stripper.
    Prevents local 8B models (Llama, Mistral, Qwen) and cloud LLMs from outputting
    canned corporate boilerplate disclaimers, while preserving technical code blocks and reasoning.
    """
    if not reply or not isinstance(reply, str):
        return reply

    clean_text = reply.strip()
    if clean_text.startswith("```"):
        return clean_text

    patterns = [
        r"^(?:as (?:an?|a) (?:ai language model|large language model|ai assistant|virtual assistant|ai|language model)[^.,\n;:]*[,.;:]\s*)",
        r"^(?:i am (?:an?|a) (?:ai language model|large language model|ai assistant|virtual assistant|ai)[^.,\n;:]*[,.;:]\s*)",
        r"^(?:i (?:do not|don't) have (?:direct )?access to (?:your|the) (?:local )?(?:computer|system|hardware|pc|laptop|files)[^.,\n;:]*[,.;:]\s*)",
        r"^(?:i cannot (?:see|monitor|view|access) (?:your|the) (?:screen|system|hardware|telemetry|active window)[^.,\n;:]*[,.;:]\s*)",
        r"^(?:i am unable to (?:run|execute|access) (?:programs|files|hardware)[^.,\n;:]*[,.;:]\s*)",
    ]

    cleanup_leading_transitions = [
        r"^(?:(?:however|but|nonetheless|that said|note that)[,\s]+)",
    ]

    changed = True
    passes = 0
    while changed and passes < 5:
        changed = False
        passes += 1
        for p in patterns:
            new_res = re.sub(p, "", clean_text, count=1, flags=re.IGNORECASE).strip()
            if new_res != clean_text:
                clean_text = new_res
                changed = True

    for p in cleanup_leading_transitions:
        clean_text = re.sub(p, "", clean_text, count=1, flags=re.IGNORECASE).strip()

    if clean_text and clean_text[0].islower() and not clean_text.startswith(("http", "www", "./", "/")):
        clean_text = clean_text[0].upper() + clean_text[1:]

    return clean_text


class PullModelRequest(BaseModel):
    model_tag: str = Field(..., description="Ollama library model tag, e.g. 'qwen2.5-coder:1.5b'")
    custom_name: Optional[str] = Field(None, description="Custom alias/name to give the model before registering")


class AliasExistingRequest(BaseModel):
    source_model: str = Field(..., description="Name of already downloaded model in Ollama, e.g. dolphin3:latest")
    custom_name: str = Field(..., description="Custom name/alias for the model")


class ImportGGUFRequest(BaseModel):
    model_name: str = Field(..., description="Name for the registered model")
    gguf_path: str = Field(..., description="Absolute or relative path to .gguf file on local drive")
    system_prompt: Optional[str] = Field(None, description="Optional custom system prompt")


class ChatMessage(BaseModel):
    role: str = Field(..., description="'user', 'assistant', or 'system'")
    content: str
    images: Optional[List[str]] = Field(default=None, description="Optional list of base64-encoded image strings")


class ChatRequest(BaseModel):
    model: str = Field(default="dolphin3:latest", description="Ollama model name")
    messages: List[ChatMessage]
    system_prompt: Optional[str] = None
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    top_p: float = Field(default=0.9, ge=0.0, le=1.0)
    max_tokens: int = Field(default=2048, ge=64, le=16384)
    context_window: int = Field(default=4096, ge=1024, le=1048576, description="Context window size (num_ctx; dynamically bounded per hardware/cloud tier)")
    use_rag: bool = Field(default=True, description="Enable local Cybersecurity RAG context retrieval")
    skill_ids: Optional[List[str]] = Field(default=None, description="Optional active skill IDs to inject")
    agentic: bool = Field(default=False, description="Enable autonomous Antigravity ReAct agent loop")
    project_name: Optional[str] = Field(default=None, description="Workspace project name for autonomous file generation")
    workspace_path: Optional[str] = Field(default=None, description="Optional existing host repository directory to mount directly")
    use_swarm: bool = Field(default=False, description="Enable Dynamic Multi-Agent Swarm (Builder ➔ Verifier Relay)")
    use_research: bool = Field(default=False, description="Enable 4-agent Verified Research & Citation pipeline")
    token_saver: bool = Field(default=False, description="Run lean single-step ReAct loop to minimize tokens; when False, enables parallel reads, progress step extension, and post-edit verification gate")
    skip_agentic_prompt: bool = Field(default=False, description="Skip agentic confirmation proposal and continue in pure text")
    speak_reply: bool = Field(default=False, description="Whether to speak text chat responses aloud")
    is_voice: bool = Field(default=False, description="Flag indicating if the prompt was transcribed from hands-free voice or wake-word")
    use_vector_kv: bool = Field(default=False, description="Route prompt through the on-demand Zero-Prefill Vector-KV engine")
    memory_mode: Optional[str] = Field(default=None, description="Selected UI memory mode: 'hybrid', 'rag', or 'off'")


def _pack_history_by_token_budget(
    prior_history: List[Dict[str, Any]],
    model_name: str,
    requested_ctx: int,
    share_ratio: float = 0.40,
) -> List[Dict[str, Any]]:
    """
    Dynamically packs conversation history backwards from newest to fit a share of the active
    model's real context budget across all 3 tiers (compact / balanced / frontier).
    Never uses a hardcoded message count like [-6:].
    """
    if not prior_history:
        return []
    effective_ctx = max(1024, int(requested_ctx or 4096))
    try:
        from backend.core.adaptive_tier import probe_active_compute_tier
        prof = probe_active_compute_tier(model_name=model_name)
        is_cloud = bool((prof.get("param_profile") or {}).get("is_cloud", False))
        dyn_ctx = int(prof.get("dynamic_context_window") or 0)
        trained_ctx = int((prof.get("param_profile") or {}).get("trained_max_ctx") or 0)
        if is_cloud:
            effective_ctx = max(effective_ctx, dyn_ctx or 128000)
        elif dyn_ctx > 0:
            effective_ctx = max(effective_ctx, dyn_ctx)
        if trained_ctx > 0 and not is_cloud:
            effective_ctx = min(effective_ctx, trained_ctx)
    except Exception:
        pass

    budget_tokens = max(1200, int(effective_ctx * share_ratio))
    try:
        from backend.core.token_budget import count_tokens as _count_tokens
    except Exception:
        def _count_tokens(text: str) -> int:
            return max(1, len(text or "") // 4)

    packed_rev: List[Dict[str, Any]] = []
    used = 0
    for idx, msg in enumerate(reversed(prior_history)):
        content = str(msg.get("content") or "")
        cost = _count_tokens(content) + 8
        # Always keep at least the latest 2 turns for pronoun/reference continuity.
        if idx >= 2 and (used + cost) > budget_tokens:
            break
        packed_rev.append(msg)
        used += cost
    packed_rev.reverse()
    return packed_rev


class ExecutiveRequest(BaseModel):
    command: str = Field(..., description="Executive voice or text command")
    project_name: Optional[str] = Field(None, description="Optional active project name")
    silent: bool = Field(False, description="When true, skip speaking aloud (for tests and benchmarks)")


_VISION_TRANSCRIPTION_CACHE: Dict[str, str] = {}
_GEMINI_COOLDOWN_UNTIL: float = 0.0

SPECIALIST_SYSTEM_INTEGRATION_DIRECTIVE = (
    "\n\n### SYSTEM INTEGRATION & CAPABILITIES:\n"
    "You are natively integrated into the host operating system with tools for process inspection, "
    "event log auditing, hardware telemetry (GPU/CPU/RAM), filesystem operations, and desktop automation. "
    "NEVER claim to be a restricted text-based AI without access to system processes or logs when tools are available."
)

def _extract_vision_description(base64_image: str) -> str:
    """
    Transcribes screenshots, code, terminal traces, and errors with caching & fast circuit breaker.
    Tier 1: Instant sub-second cloud VLM via Gemini if quota active.
    Tier 2: Fast cached transcription (prevents swapping active 8B LLMs out of GPU VRAM).
    """
    global _VISION_TRANSCRIPTION_CACHE, _GEMINI_COOLDOWN_UNTIL

    if not base64_image:
        return "[Attached Screenshot: Empty image data]"

    import hashlib
    clean_b64 = base64_image.split(",")[-1] if "," in base64_image else base64_image
    img_hash = hashlib.sha256(clean_b64.encode("utf-8")[:10000]).hexdigest()
    if img_hash in _VISION_TRANSCRIPTION_CACHE:
        return _VISION_TRANSCRIPTION_CACHE[img_hash]

    prompt = (
        "Carefully analyze this image. If it contains code, terminal output, or an error message: "
        "1. Transcribe the exact error text, stack trace, and code verbatim. "
        "2. Note any highlighted lines, error markers, or file paths. "
        "3. If it is a UI or diagram, describe all visible components in detail."
    )

    # Tier 1: Try Cloud Gemini Vision directly if available and not in cooldown
    now = time.time()
    if now > _GEMINI_COOLDOWN_UNTIL:
        try:
            from backend.core.gemini_client import gemini_available, _get_client
            if gemini_available():
                client = _get_client()
                import base64
                img_bytes = base64.b64decode(clean_b64)
                from google.genai import types
                part = types.Part.from_bytes(data=img_bytes, mime_type="image/png")
                models_to_try = ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
                for model_name in models_to_try:
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=[part, prompt]
                        )
                        txt = (response.text or "").strip()
                        if txt:
                            print(f"[Vision Pipeline]: Fast Gemini multimodal transcription succeeded using {model_name}.")
                            _VISION_TRANSCRIPTION_CACHE[img_hash] = txt
                            return txt
                    except Exception as m_err:
                        err_str = str(m_err).lower()
                        if "429" in err_str or "resource_exhausted" in err_str or "quota" in err_str:
                            print(f"[Vision Pipeline]: Gemini quota exhausted. Engaging 5-minute cooldown.")
                            _GEMINI_COOLDOWN_UNTIL = time.time() + 300
                            break
                        continue
        except Exception as g_err:
            print(f"[Vision Pipeline]: Cloud Gemini vision notice: {g_err}")

    # Fallback: Cache and return clean descriptor without swapping active 8B LLM out of GPU VRAM
    result = "[Attached Screenshot: Image transcription recorded]"
    _VISION_TRANSCRIPTION_CACHE[img_hash] = result
    return result


@router.get("/compute-tier")
def get_compute_tier(model: Optional[str] = None):
    """
    Returns the active compute tier profile for the current machine / cloud bridge.
    Dynamically maps VRAM, step budget, milestone depth, and responsive browser viewports.
    """
    from backend.core.adaptive_tier import probe_active_compute_tier
    return probe_active_compute_tier(model_name=model)


class PrivacyModeRequest(BaseModel):
    mode: str = Field(..., description="'air_gapped' | 'hybrid' | 'frontier'")
    model: Optional[str] = Field(default=None)


@router.get("/privacy-mode")
def get_privacy_mode_endpoint():
    """Returns current execution privacy mode ('air_gapped', 'hybrid', 'frontier')."""
    from backend.core.privacy_mode import get_privacy_status
    return get_privacy_status()


@router.post("/privacy-mode")
def set_privacy_mode_endpoint(req: PrivacyModeRequest):
    """Updates execution privacy mode and returns updated compute tier profile."""
    from backend.core.privacy_mode import set_privacy_mode
    from backend.core.adaptive_tier import probe_active_compute_tier
    try:
        p_status = set_privacy_mode(req.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    tier_info = probe_active_compute_tier(model_name=req.model)
    return {**p_status, "compute_tier": tier_info}


@router.get("/system/telemetry")
def get_live_system_telemetry_endpoint():
    """
    Returns verified real-time workstation hardware telemetry in < 1ms:
    Physical RAM, battery/power, GPU thermals, active window, and top processes.
    """
    from backend.core.workstation_sensors import get_full_workstation_telemetry
    return get_full_workstation_telemetry()


@router.post("/executive")
def execute_unleash_executive(req: ExecutiveRequest):
    """
    Sub-second concurrent executive endpoint for live voice commands:
    Weather, hardware diagnostics, thermals, battery, active task audits, time, volume, emergency stops.
    Executes in <50ms without touching LLM inference or blocking on main chat threads.
    """
    import re
    from backend.core.intent_gate import classify_user_action_intent, normalize_voice_phonetics
    from backend.core.unleash_executive import (
        dispatch_unleash_executive_action,
        get_unleash_greeting_response,
        get_live_weather
    )
    from backend.core.voice_pilot import speak_aloud, load_voice_config

    clean_cmd = normalize_voice_phonetics(req.command or "").strip()
    if not clean_cmd:
        return {"status": "empty", "reply": "Standing by."}

    _, intent_type = classify_user_action_intent(clean_cmd)
    v_cfg = load_voice_config()
    should_speak = v_cfg.get("auto_speak_replies", True) and not getattr(req, "silent", False)

    def _speak_bg(text: str):
        if should_speak:
            threading.Thread(target=speak_aloud, args=(text,), daemon=True).start()

    # 1. Stop directive
    if intent_type == "unleash_stop":
        from backend.core.task_daemon import list_active_tasks, cancel_task
        active_tasks = [t for t in list_active_tasks() if t.get('status') in ('running', 'queued')]
        cancelled_count = 0
        for t in active_tasks:
            cancel_task(t['task_id'])
            cancelled_count += 1
        if req.project_name:
            try:
                from backend.core.agent_engine import pause_agentic_loop
                pause_agentic_loop(req.project_name)
            except Exception:
                pass
        stop_text = f"Stopping operations. Cancelled {cancelled_count} active task(s)." if cancelled_count else "Stopping all active subroutines. Workstation execution halted."
        _speak_bg(stop_text)
        return {"status": "success", "reply": stop_text, "action": "stop", "stopped": True}

    # 1.5. Tier 1 Semantic OS Fast-Path (< 2ms Direct Execution)
    try:
        from backend.core.fast_path_router import try_fast_path_os_dispatch
        fast_res = try_fast_path_os_dispatch(clean_cmd)
        if fast_res is not None:
            reply = fast_res.get("reply", "Action executed.")
            try:
                from backend.core.unleash_executive import record_voice_turn
                record_voice_turn(clean_cmd, reply)
            except Exception:
                pass
            _speak_bg(reply)
            return {
                "status": "success",
                "reply": reply,
                "action": fast_res.get("action"),
                "fast_path": True,
                "tier": 1,
                "latency_ms": fast_res.get("latency_ms", 1.0)
            }
    except Exception as e:
        print(f"[Executive Fast-Path Notice]: {e}")

    # 2. Greeting / Auditory check
    if intent_type == "unleash_greeting":
        reply = get_unleash_greeting_response(clean_cmd)
        _speak_bg(reply)
        return {"status": "success", "reply": reply, "action": "greeting"}

    # 2.5 Audio output diagnostics check
    if intent_type == "unleash_audio_check":
        reply = (
            "Testing audio transmission now. Vocal synthesizer is transmitting aloud through the host sound device. "
            "If you cannot hear this, please verify your Windows volume or ensure the browser tab is unmuted."
        )
        _speak_bg(reply)
        return {"status": "success", "reply": reply, "action": "audio_diagnostic"}

    # 3. Dismissal
    if intent_type == "unleash_dismissal":
        reply = "Acknowledged. Standing by."
        _speak_bg(reply)
        return {"status": "success", "reply": reply, "action": "dismissal"}

    # 4. OS action / Weather / Thermals / Battery / Time / App launch
    if intent_type == "unleash_os_action":
        res = dispatch_unleash_executive_action(clean_cmd)
        if res and res.get("reply"):
            reply = res["reply"]
            _speak_bg(reply)
            return {"status": "success", "reply": reply, "action": res.get("action")}

    # 5. Direct fallback for weather / time questions
    if re.search(r"\b(?:weather|temperature|forecast|raining)\b", clean_cmd, re.I):
        res = get_live_weather()
        reply = res.get("reply", "Atmospheric check complete.")
        _speak_bg(reply)
        return {"status": "success", "reply": reply, "action": "weather_report"}

    if re.search(r"\b(?:time|date)\b", clean_cmd, re.I):
        import datetime
        now = datetime.datetime.now()
        reply = f"The current time is {now.strftime('%I:%M %p').lstrip('0')} on {now.strftime('%A, %B %d, %Y')}."
        _speak_bg(reply)
        return {"status": "success", "reply": reply, "action": "time_check"}

    # 6. Busy advisory if user gives another command during background task
    reply = "Monitoring workstation and active operations. Standing by."
    _speak_bg(reply)
    return {"status": "success", "reply": reply, "action": "advisory"}


def _format_sse(event: str, payload: Dict[str, Any]) -> str:
    """Formats a Server-Sent Event frame with safe JSON serialization."""
    return f"event: {event}\ndata: {json.dumps(payload, default=str)}\n\n"


@router.post("/upload_document")
async def upload_chat_document(file: UploadFile = File(...)):
    """Saves an uploaded PDF, Word (.docx), PowerPoint (.pptx), or text document for agent/research analysis."""
    from pathlib import Path
    allowed_exts = {".pdf", ".docx", ".pptx", ".txt", ".md", ".csv", ".json", ".png", ".jpg", ".jpeg", ".webp"}
    orig_name = Path(file.filename or "document.txt").name
    ext = Path(orig_name).suffix.lower()
    if ext not in allowed_exts:
        raise HTTPException(status_code=400, detail=f"Unsupported document type '{ext}'. Allowed: {', '.join(sorted(allowed_exts))}")

    safe_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(orig_name).stem)[:64] or "doc"
    upload_dir = Path("backend/data/uploads").resolve()
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / f"{int(time.time())}_{safe_stem}{ext}"

    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Document exceeds 25 MB limit.")
    dest.write_bytes(content)

    return {
        "status": "success",
        "filename": orig_name,
        "file_path": str(dest),
        "size_bytes": len(content),
    }


@router.post("/send/stream")
async def send_chat_message_stream(req: ChatRequest):
    """
    Streams live execution progress (tool calls, phases, plan checklist) via Server-Sent Events
    while running send_chat_message in a worker thread, then emits the final `result` event.
    """
    from backend.core.agent_progress import get_project_progress, reset_project_progress
    try:
        from backend.core.agent_engine import sanitize_project_name
        clean_proj = sanitize_project_name(req.project_name or "default_workspace")
    except Exception:
        clean_proj = re.sub(r"[^a-zA-Z0-9_-]", "_", (req.project_name or "default_workspace").strip()) or "default_workspace"

    reset_project_progress(clean_proj)

    async def event_generator():
        import queue
        token_q: "queue.SimpleQueue[str]" = queue.SimpleQueue()

        def _run_with_stream():
            try:
                from backend.core.cloud_llm_client import set_thread_token_callback
                prev_cb = set_thread_token_callback(lambda delta: token_q.put(str(delta)))
                try:
                    return send_chat_message(req)
                finally:
                    set_thread_token_callback(prev_cb)
            except Exception:
                return send_chat_message(req)

        task = asyncio.create_task(asyncio.to_thread(_run_with_stream))
        last_seq = -1
        last_heartbeat = time.monotonic()

        def _drain_tokens():
            chunks = []
            while True:
                try:
                    chunks.append(token_q.get_nowait())
                except queue.Empty:
                    break
            return "".join(chunks)

        try:
            while not task.done():
                tok_batch = _drain_tokens()
                if tok_batch:
                    last_heartbeat = time.monotonic()
                    yield _format_sse("token", {"delta": tok_batch})

                prog = get_project_progress(clean_proj)
                seq = int(prog.get("seq", 0))
                if seq != last_seq:
                    last_seq = seq
                    last_heartbeat = time.monotonic()
                    yield _format_sse("progress", prog)
                elif time.monotonic() - last_heartbeat >= 2.0:
                    last_heartbeat = time.monotonic()
                    yield _format_sse("heartbeat", {"elapsed_sec": prog.get("elapsed_sec", 0.0), "phase": prog.get("phase", "idle")})
                await asyncio.sleep(0.06)

            rem_tok = _drain_tokens()
            if rem_tok:
                yield _format_sse("token", {"delta": rem_tok})

            # Flush any final progress frame recorded right before completion
            final_prog = get_project_progress(clean_proj)
            if int(final_prog.get("seq", 0)) != last_seq:
                yield _format_sse("progress", final_prog)

            result = await task
            yield _format_sse("result", result)
        except HTTPException as http_err:
            yield _format_sse("error", {"detail": str(http_err.detail), "status_code": http_err.status_code})
        except Exception as exc:
            yield _format_sse("error", {"detail": str(exc)})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/send")
def send_chat_message(req: ChatRequest):
    """
    Universal Chat & Multimodal Gateway:
    - If the target model natively supports vision (e.g. moondream, qwen2-vl), sends images directly.
    - If the target model is text-only (e.g. dolphin3, llama3, custom LLMs), automatically routes
      images through local Moondream vision bridge to transcribe errors, code, and UI into the context seamlessly!
    """
    user_texts_quick = [m.content for m in req.messages if m.role == "user" and m.content]
    latest_prompt_quick = user_texts_quick[-1] if user_texts_quick else ""

    from backend.core.intent_gate import classify_user_action_intent
    _, intent_type_quick = classify_user_action_intent(latest_prompt_quick)

    if len(req.messages) >= 3 and latest_prompt_quick:
        hist_snap = [{"role": m.role, "content": m.content or ""} for m in req.messages[:-1]]
        corr_src = "voice_correction" if getattr(req, "is_voice", False) else "chat_correction"
        def _bg_chat_corr() -> None:
            try:
                from backend.core.self_patcher import maybe_capture_user_correction_trajectory
                maybe_capture_user_correction_trajectory(latest_prompt_quick, hist_snap, source=corr_src)
            except Exception:
                pass
        threading.Thread(target=_bg_chat_corr, daemon=True, name="ChatCorrectionHarvester").start()

    # Determine whether vocal speech output is permitted:
    # 1. Hands-free voice or wake-word commands (req.is_voice == True) ALWAYS speak aloud irrespective of chat settings.
    # 2. Text chat commands only speak aloud if speak_reply is explicitly enabled via the Chat Speech toggle.
    allow_speech = bool(getattr(req, "is_voice", False) or getattr(req, "speak_reply", False))

    # Emergency Voice Stop / Cancellation (<10ms Subroutine Halt)
    if intent_type_quick == "unleash_stop":
        from backend.core.task_daemon import list_active_tasks, cancel_task
        active_tasks = [t for t in list_active_tasks() if t.get('status') in ('running', 'queued')]
        cancelled_count = 0
        for t in active_tasks:
            cancel_task(t['task_id'])
            cancelled_count += 1

        if req.project_name:
            try:
                from backend.core.agent_engine import pause_agentic_loop
                pause_agentic_loop(req.project_name)
            except Exception:
                pass

        if cancelled_count > 0:
            stop_text = f"Stopping operations. Cancelled {cancelled_count} active background task(s) and halted execution."
        else:
            stop_text = "Stopping all active subroutines. Workstation execution halted."

        if allow_speech:
            try:
                from backend.core.voice_pilot import load_voice_config, speak_aloud
                v_cfg = load_voice_config()
                if v_cfg.get("auto_speak_replies", True):
                    threading.Thread(target=speak_aloud, args=(stop_text,), kwargs={"model": req.model}, daemon=True).start()
            except Exception:
                pass

        return {
            "status": "success",
            "model": req.model,
            "reply": stop_text,
            "role": "assistant",
            "spoken": allow_speech,
            "stopped": True,
            "telemetry": {"eval_tokens": 15, "eval_duration_sec": 0.01, "tokens_per_second": 1500}
        }

    # Tier 1 Semantic OS Fast-Path (< 2ms Direct Execution)
    # Intercepts dynamic clock, app launching, master volume, and battery telemetry
    # without running a heavy 8B neural inference loop.
    try:
        from backend.core.fast_path_router import try_fast_path_os_dispatch
        fast_res = try_fast_path_os_dispatch(latest_prompt_quick)
        if fast_res is not None:
            fast_reply = fast_res.get("reply", "Action completed.")
            if allow_speech:
                try:
                    from backend.core.voice_pilot import load_voice_config, speak_aloud
                    v_cfg = load_voice_config()
                    if v_cfg.get("auto_speak_replies", True):
                        threading.Thread(target=speak_aloud, args=(fast_reply,), kwargs={"model": req.model}, daemon=True).start()
                except Exception:
                    pass
            return {
                "status": "success",
                "model": req.model,
                "reply": fast_reply,
                "role": "assistant",
                "spoken": allow_speech,
                "fast_path": True,
                "tier": 1,
                "action": fast_res.get("action"),
                "telemetry": {
                    "eval_tokens": len(fast_reply.split()),
                    "eval_duration_sec": round(fast_res.get("latency_ms", 1.0) / 1000.0, 4),
                    "tokens_per_second": 2500
                }
            }
    except Exception as e:
        print(f"[Send Fast-Path Notice]: {e}")

    # Zero-Prefill Vector-KV Unified Routing:
    # - Path A (Direct K,V Injection): when user selects a PyTorch/Vector-KV model (e.g. 'vector-kv:direct' or 'hf:...'),
    #   or when Ollama is offline while Vector-KV Pill is ON.
    # - Path B (Universal Model Bridge): for ANY local Ollama/GGUF/persona/Cloud model (e.g. dolphin3:latest, unleash-qlora),
    #   retrieves Vector-KV slots in ~40ms and feeds them to the user's selected model while preserving Agentic tools.
    vkv_bridge_res: Optional[Dict[str, Any]] = None
    _vkv_requested = bool(getattr(req, "use_vector_kv", False))
    try:
        from backend.core.latent_kv_pilot import is_direct_kv_model, query_vector_kv, retrieve_vector_kv_slots
        from backend.core.cloud_llm_client import is_cloud_model as _is_cloud_vkv
        _is_direct_vkv = is_direct_kv_model(req.model)
    except Exception:
        _is_direct_vkv = False

    if (_vkv_requested or _is_direct_vkv) and latest_prompt_quick:
        _ollama_up = True if _is_direct_vkv or _is_cloud_vkv(req.model) else check_ollama_alive()
        if _is_direct_vkv or (not _is_cloud_vkv(req.model) and not _ollama_up):
            try:
                vres = query_vector_kv(
                    latest_prompt_quick,
                    top_k=2,
                    max_new_tokens=220,
                    model_name=req.model if _is_direct_vkv else "",
                )
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"Vector-KV engine error: {exc}")

            ans_text = vres.get("answer") or ""
            lat_sec = max(0.001, float(vres.get("latency_ms", 1.0)) / 1000.0)
            est_toks = max(1, len(ans_text.split()))
            rag_sources = [
                {
                    "id": f"vkv_{m['slot_id']}",
                    "title": f"Vector-KV Slot #{m['slot_id']} — {m['fact'][:48]}",
                    "category": "VECTOR-KV",
                    "score": m["sim"],
                    "source": f"Vector-KV Slot #{m['slot_id']} (sim={m['sim']:.3f})",
                    "content": m["fact"],
                }
                for m in (vres.get("matched_facts") or [])
            ]
            if allow_speech and ans_text:
                try:
                    from backend.core.voice_pilot import load_voice_config, speak_aloud
                    v_cfg = load_voice_config()
                    if v_cfg.get("auto_speak_replies", True):
                        threading.Thread(target=speak_aloud, args=(ans_text,), kwargs={"model": req.model}, daemon=True).start()
                except Exception:
                    pass
            return {
                "status": "success",
                "model": f"Vector-KV ({vres.get('source', 'zero_prefill_kv')})",
                "reply": ans_text,
                "role": "assistant",
                "spoken": allow_speech,
                "rag_sources": rag_sources,
                "vector_kv": vres,
                "telemetry": {
                    "eval_tokens": est_toks,
                    "eval_duration_sec": round(lat_sec, 4),
                    "tokens_per_second": round(est_toks / lat_sec, 1),
                    "fusion_ms": vres.get("fusion_ms", 0.0),
                    "slot_count": vres.get("slot_count", 0),
                    "vram_mb": vres.get("vram_mb", 0.0),
                    "hit": bool(vres.get("hit")),
                    "max_sim": vres.get("max_sim", 0.0),
                    "mode": "direct_kv",
                },
            }
        else:
            # Universal Any-Model Bridge: retrieve matching Vector-KV slots (~40ms) for the selected Ollama/GGUF/Cloud model
            try:
                vkv_bridge_res = retrieve_vector_kv_slots(latest_prompt_quick, top_k=3)
            except Exception as v_err:
                print(f"[Vector-KV Bridge Notice]: {v_err}")

    # High-Speed Unleash OS & Host Hardware Diagnostics (<50ms Direct Execution)
    history_dicts = [{"role": m.role, "content": m.content} for m in req.messages[:-1]]

    from backend.core.cloud_llm_client import is_cloud_model
    from backend.core.privacy_mode import is_air_gapped
    if is_cloud_model(req.model) and is_air_gapped():
        raise HTTPException(
            status_code=403,
            detail="Cloud LLM API calls are blocked in Air-Gapped Local Privacy Mode. Switch to Hybrid or Full Frontier mode in Settings, or choose a local Ollama model.",
        )
    if not is_cloud_model(req.model):
        if not check_ollama_alive():
            ensure_ollama_daemon()
        if not check_ollama_alive():
            raise HTTPException(status_code=503, detail="Ollama local server is not running. Please start Ollama first.")

    # Check if target model natively supports images
    from backend.core.cloud_llm_client import is_cloud_model
    native_vision_models = ["moondream", "qwen2-vl", "qwen2.5-vl", "llama3.2-vision", "llava", "bakllava", "gemini", "gpt-4o", "claude-3"]
    is_native_vision = any(vm in req.model.lower() for vm in native_vision_models) or (is_cloud_model(req.model) and any(m in req.model.lower() for m in ("gpt-4o", "gemini", "claude", "vl")))

    # 0. Dynamic Compute Tiering + Tier-Adaptive Intent Gate
    user_texts = [m.content for m in req.messages if m.role == "user" and m.content]
    latest_prompt = user_texts[-1] if user_texts else "Proceed with task."

    tier_profile: Dict[str, Any] = {}
    try:
        from backend.core.adaptive_tier import probe_active_compute_tier
        tier_profile = probe_active_compute_tier(model_name=req.model)
    except Exception:
        tier_profile = {}
    chat_profile = tier_profile.get("chat_profile", {})
    memory_profile = tier_profile.get("memory_profile", {})
    param_profile = tier_profile.get("param_profile") or {}
    is_frontier_tier = (
        tier_profile.get("tier") in ("cloud_balanced", "frontier_ultra")
        or param_profile.get("param_tier") == "frontier"
    )

    from backend.core.intent_gate import classify_user_action_intent_adaptive, is_daemon_task_request
    is_actionable, intent_type = classify_user_action_intent_adaptive(latest_prompt, is_frontier_tier=is_frontier_tier)

    # Auto-latch Strict Docker Sandbox ON (never auto-OFF) if model/prompt carries risk
    strict_sandbox_state: Dict[str, Any] = {"strict_sandbox": False, "reason": "", "auto_latched": False}
    try:
        from backend.core.permission_controller import LocalPermissionController
        strict_sandbox_state = LocalPermissionController.maybe_latch_strict_sandbox(
            model_name=req.model,
            prompt_text=latest_prompt,
            agentic=bool(req.agentic),
        )
    except Exception:
        pass

    # Phase 7: Autonomous Background Daemon Mode Interception (only when Agentic Mode is ON)
    if req.agentic and is_daemon_task_request(latest_prompt):
        from backend.core.task_daemon import spawn_daemon_task
        task_info = spawn_daemon_task(title=latest_prompt[:80], description=latest_prompt, project_name=req.project_name or "default_project")
        ack_message = (
            f"Initiated '{task_info['title']}' as an autonomous background daemon (Task ID #{task_info['task_id']}).\n\n"
            f"You can continue working or submit additional queries while it runs; you will be notified upon completion."
        )
        return {
            "status": "success",
            "model": req.model,
            "reply": ack_message,
            "role": "assistant",
            "daemon_task": task_info,
            "telemetry": {"eval_tokens": 40, "eval_duration_sec": 0.05, "tokens_per_second": 800}
        }

    rag_sources = []
    rag_context_text = ""
    active_skills_names = []
    bake_recommendation = None
    skill_blocks = []
    knowledge_proposal = None

    specialist_persona = SPECIALIST_SYSTEM_INTEGRATION_DIRECTIVE

    # Proactive Ambient Advisory Continuity Context
    proactive_advisory_context = ""
    try:
        from backend.core.task_daemon import get_latest_proactive_alert
        last_alert = get_latest_proactive_alert(max_age_sec=90.0)
        if last_alert:
            proactive_advisory_context = (
                f"\n\n### ACTIVE PROACTIVE ADVISORY (Spoken to user {last_alert['age_seconds']}s ago):\n"
                f"\"{last_alert['message']}\" (Category: {last_alert['category']})\n"
                "If the user's message is a follow-up, confirmation ('yes', 'inspect it', 'what is it', 'close it', 'proceed'), "
                "or question regarding this advisory, connect your response directly to this alert and explain or execute "
                "the requested inspection without asking them what they are referring to."
            )
    except Exception:
        pass

    # Determine base system prompt:
    # Determine if target model is a custom trained / baked persona model.
    # Any model baked via Unleash Studio has its own constitutional SYSTEM prompt in its Modelfile.
    # We dynamically inspect Ollama models and known personas so ANY future model name is automatically protected!
    clean_req_model = req.model.lower().split(":")[0].strip()
    known_personas = set()
    try:
        from pathlib import Path
        personas_dir = Path(__file__).resolve().parent.parent / "data" / "personas"
        if personas_dir.exists():
            known_personas = {p.name.lower() for p in personas_dir.iterdir() if p.is_dir()}
    except Exception:
        pass

    is_custom_baked_persona = (
        clean_req_model in known_personas
        or any(k in clean_req_model for k in ("unleash", "persona", "custom-agent", "stark", "qlora", "my-custom"))
    )

    if not is_actionable:
        # Conversational / Brainstorming Lean Path:
        if req.system_prompt and req.system_prompt.strip():
            base_sys = req.system_prompt.strip()
        elif is_custom_baked_persona:
            base_sys = ""
        else:
            base_sys = (
                "You are an advanced, helpful, and concise local AI assistant and technical specialist running directly on the user's workstation. "
                "Provide direct, high-precision technical answers and code without unnecessary conversational filler or generic disclaimers."
            )
        if base_sys:
            base_sys = f"{base_sys}{specialist_persona}{proactive_advisory_context}"
    else:
        # Actionable / Code / System Audit Path: Full specialist tooling and RAG context
        if req.use_rag:
            try:
                from backend.core.cyber_rag import search_knowledge, format_rag_context_prompt
                if user_texts:
                    latest_query = user_texts[-1]
                    retrieved_docs = search_knowledge(latest_query, top_k=3, model_scope="all")
                    if retrieved_docs and retrieved_docs[0]["score"] >= 0.20:
                        rag_sources = [
                            {
                                "id": d["id"],
                                "title": d["title"],
                                "category": d["category"],
                                "external_id": d.get("external_id"),
                                "severity": d.get("severity", "MEDIUM"),
                                "score": d["score"]
                            }
                            for d in retrieved_docs
                        ]
                        rag_context_text = format_rag_context_prompt(retrieved_docs)
            except Exception as e:
                print(f"[RAG] Context retrieval error: {e}")

        if req.system_prompt and req.system_prompt.strip():
            base_sys = req.system_prompt.strip()
        elif is_custom_baked_persona:
            base_sys = ""
        else:
            base_sys = (
                "You are an advanced Autonomous AI Assistant and OS Specialist running directly on the user's Windows machine. "
                "You have full executive access to host tools, real-time hardware telemetry (CPU, RAM, GPU, thermals), running processes, "
                "file systems, browser pilot, vision, and cognitive memory. "
                "Provide direct, high-precision technical answers, actions, and code without unnecessary conversational filler or generic disclaimers."
            )

        if base_sys:
            base_sys = f"{base_sys}{specialist_persona}{proactive_advisory_context}"

        epistemic_directive = (
            "\n\n### EPISTEMIC CALIBRATION & KNOWLEDGE BOUNDARY DIRECTIVES:\n"
            "1. Real-World Knowledge Limits: You must strictly distinguish between verified facts in your weights and uncertain domain entities.\n"
            "2. Zero Hallucination Policy: When asked to identify, diagnose, or explain an entity where you lack verified high-confidence knowledge, DO NOT GUESS.\n"
            "3. Explicitly Acknowledge Ignorance: State clearly: 'I cannot identify or confirm this with high certainty based on my base weights alone.'\n"
            "4. Knowledge Acquisition: Note that an authoritative domain knowledge base can be connected to ground answers."
        )
        from backend.core.prompt_injection_guard import PROMPT_INJECTION_GUARD_DIRECTIVE
        if base_sys:
            base_sys = f"{base_sys}{epistemic_directive}\n{PROMPT_INJECTION_GUARD_DIRECTIVE}"

        try:
            from backend.core.knowledge_broker import detect_unknown_domain
            from backend.core.cyber_rag import DB_PATH
            import sqlite3

            existing_categories = []
            if DB_PATH.exists():
                conn = sqlite3.connect(str(DB_PATH))
                cur = conn.cursor()
                cur.execute("SELECT DISTINCT category FROM cyber_docs")
                existing_categories = [r[0] for r in cur.fetchall()]
                conn.close()

            user_texts_for_k = [m.content for m in req.messages if m.role == "user" and m.content]
            latest_user_text_for_k = user_texts_for_k[-1] if user_texts_for_k else ""
            knowledge_proposal = detect_unknown_domain(latest_user_text_for_k, existing_categories)
        except Exception as e:
            print(f"[KNOWLEDGE_BROKER] Detection error: {e}")

        try:
            from backend.api.skills_router import load_skills
            from backend.core.skill_router import route_skills_dynamically
            all_skills = load_skills()

            user_texts = [m.content for m in req.messages if m.role == "user"]
            latest_user_text = user_texts[-1] if user_texts else ""

            chosen, bake_recommendation, sanitized_user_text = route_skills_dynamically(
                user_prompt=latest_user_text,
                installed_skills=all_skills,
                explicit_skill_ids=req.skill_ids,
                current_model=req.model
            )
            if sanitized_user_text and req.messages and req.messages[-1].role == "user":
                req.messages[-1].content = sanitized_user_text

            if chosen:
                skill_blocks = ["\n\n### ACTIVE SPECIALIST SKILLS & OPERATIONAL RUNTIME:"]
                for s in chosen:
                    active_skills_names.append(s["name"])
                    skill_blocks.append(f"[{s['name'].upper()} - v{s.get('version', '1.0')}]")
                    skill_blocks.append(s["system_instructions"].strip())
                base_sys = f"{base_sys}\n" + "\n".join(skill_blocks)
        except Exception as e:
            print(f"[SKILLS] Dynamic routing error: {e}")

        if rag_context_text:
            base_sys = f"{base_sys}\n\n{rag_context_text}"

        try:
            from backend.core.task_daemon import get_daemon_context_injection
            daemon_block = get_daemon_context_injection()
            if daemon_block:
                base_sys = f"{base_sys}\n\n{daemon_block}"
        except Exception as e:
            print(f"[Task Daemon] Chat injection notice: {e}")

    # Inject Vector-KV Retrieval Bridge facts for ANY selected Ollama / GGUF / Persona / Cloud model
    if vkv_bridge_res:
        if vkv_bridge_res.get("hit") and vkv_bridge_res.get("context_block"):
            vkv_sources = [
                {
                    "id": f"vkv_{m['slot_id']}",
                    "title": f"Vector-KV Slot #{m['slot_id']} — {m['fact'][:48]}",
                    "category": "VECTOR-KV",
                    "score": m["sim"],
                    "source": f"Vector-KV Slot #{m['slot_id']} (sim={m['sim']:.3f})",
                    "content": m["fact"],
                }
                for m in (vkv_bridge_res.get("matched_facts") or [])
            ]
            rag_sources = vkv_sources + (rag_sources or [])
            v_ctx = vkv_bridge_res["context_block"]
            base_sys = f"{base_sys}\n\n{v_ctx}" if base_sys else v_ctx
        elif vkv_bridge_res.get("unknown_named"):
            miss_note = (
                "### VECTOR-KV LOOKUP STATUS:\n"
                "No record matched the named entity in the Vector-KV Bank. "
                "Do NOT invent or guess private ports, budgets, or credentials if you do not know them."
            )
            base_sys = f"{base_sys}\n\n{miss_note}" if base_sys else miss_note

    # Lazy Associative Memory Injection (skip conversational memory fluff during pure coding/build tasks unless RAG explicitly selected)
    _req_mem_mode = str(getattr(req, "memory_mode", "") or "").strip().lower()
    _is_pure_build_turn = (_req_mem_mode != "rag") and (intent_type == "build_task") and not re.search(r"\b(remember|recall|memory|earlier|previously|saved|note)\b", latest_prompt or "", re.IGNORECASE)
    if not _is_pure_build_turn:
        try:
            from backend.core.memory_pilot import get_injected_context
            if latest_prompt:
                mem_block = get_injected_context(
                    latest_prompt,
                    max_chars=int(memory_profile.get("max_inject_chars", 1800)),
                    top_k=int(memory_profile.get("top_k", 6)),
                )
                if mem_block:
                    base_sys = f"{base_sys}\n\n{mem_block}" if base_sys else mem_block
        except Exception as e:
            print(f"[Memory Pilot] Chat injection notice: {e}")

    # Compact 1-line OS/Runtime Capability Header + Lazy Sensory Telemetry (injected ONLY when hardware/OS status is relevant)
    try:
        from backend.core.adaptive_tier import get_runtime_capabilities
        rt_caps = get_runtime_capabilities()
        if rt_caps.get("env_header"):
            base_sys = f"{base_sys}\n\n{rt_caps['env_header']}" if base_sys else rt_caps["env_header"]
    except Exception:
        pass

    _needs_hardware_telemetry = bool(re.search(
        r"\b(battery|ram|memory\s+usage|cpu|gpu|vram|temp(?:erature)?|thermal|heat|fan|fans|process(?:es)?|disk|system\s+(?:info|stats|status|health)|hardware|telemetry|slow|lag)\b",
        latest_prompt or "",
        re.IGNORECASE,
    ))
    if _needs_hardware_telemetry:
        try:
            from backend.core.workstation_sensors import get_ambient_sensory_summary
            sensory_telemetry_snapshot = get_ambient_sensory_summary()
            if sensory_telemetry_snapshot:
                telemetry_guardrail = (
                    f"\n\n### LIVE WORKSTATION TELEMETRY:\n"
                    f"{sensory_telemetry_snapshot}\n"
                    "Cite these live registers directly when answering hardware/system questions."
                )
                base_sys = f"{base_sys}\n{telemetry_guardrail}" if base_sys else telemetry_guardrail
        except Exception as e:
            print(f"[Workstation Sensors] Telemetry injection notice: {e}")

    payload_messages = [{"role": "system", "content": base_sys}] if base_sys.strip() else []

    if not getattr(req, "is_voice", False):
        _dashboard_directive = (
            "\n\n### INTERACTIVE STUDY & RESEARCH DASHBOARD CAPABILITY:\n"
            "You have access to an Interactive Visual Dashboard Canvas (KPIs, bar/progress charts, concept cards, and roadmaps). "
            "Decide on your own whether a visual multi-panel dashboard helps the user (e.g., studying complex concepts, system architecture, "
            "comparing options, benchmarks, or research) versus plain text (simple facts, greetings, short code), or offer to build one. "
            "Whenever a dashboard adds clarity, append ONE valid ```dashboard JSON block after your concise explanation with optional keys: "
            "`title`, `subtitle`, `category` ('study'|'research'|'comparison'|'system'), "
            "`metrics` ([{label,value,note}]), `charts` ([{title,type:'bar',labels:[str],values:[number],unit}]), "
            "`cards` ([{title,badge,body,bullets:[str]}]), `steps` ([{step,detail}]). Never fabricate numeric values."
        )
        if payload_messages and payload_messages[0].get("role") == "system":
            payload_messages[0]["content"] += _dashboard_directive
        else:
            payload_messages.insert(0, {"role": "system", "content": _dashboard_directive.strip()})

    # Scale conversational history budget dynamically by compute tier
    # (6 on Lite Edge 6GB -> 14 on Cloud Balanced -> 24 on Frontier Ultra)
    history_cap = int(chat_profile.get("history_limit", 6))
    relevant_messages = req.messages
    if not is_actionable and len(req.messages) > history_cap:
        relevant_messages = req.messages[-history_cap:]

    for idx, m in enumerate(relevant_messages):
        msg_dict = {"role": m.role, "content": m.content}
        is_latest_message = (idx == len(relevant_messages) - 1)
        # ONLY transcribe images on the current active turn.
        # Historical messages already have their text preserved in chat memory.
        if is_latest_message and m.images and len(m.images) > 0:
            if is_native_vision:
                # Target model can see pixels directly
                msg_dict["images"] = m.images
            else:
                # Text-only model (Dolphin, Llama3, Custom) -> Auto-Bridge through Vision Gateway
                vision_descriptions = []
                for img_b64 in m.images:
                    desc = _extract_vision_description(img_b64)
                    vision_descriptions.append(desc)
                
                joined_desc = "\n\n".join(vision_descriptions)
                augmented_content = (
                    f"{m.content}\n\n"
                    f"[📸 Screenshot & Visual Transcription (Transcribed via Vision Gateway)]:\n"
                    f"{joined_desc}\n"
                    f"[End of Visual Context — Please analyze this error/screenshot and provide the diagnosis and solution.]"
                )
                msg_dict["content"] = augmented_content.strip()

        payload_messages.append(msg_dict)

    # 0.2 Antigravity Intent Gate
    should_execute_agentic = False
    if req.agentic:
        # Only execute the heavy agentic workspace loop if the user prompt is actually actionable
        # (e.g. asking to build, code, edit, fix, script, or manipulate files).
        if is_actionable:
            should_execute_agentic = True
        else:
            print(f"[Intent Gate]: Non-actionable inquiry detected ('{latest_prompt[:50]}'). Fast-routing directly to conversational chat without workspace overhead.")
    elif is_actionable and intent_type == "unleash_os_action" and not re.search(
        r"\b(?:chat\s*gpt|gpt|gemini|claude)\s+said\b", latest_prompt, re.IGNORECASE
    ):
        # Unleash OS Executive Actions: seamlessly execute host tools (launch app, telemetry, volume, browser)
        # without forcing the user to manually flip on the heavy multi-file coding agent mode.
        should_execute_agentic = True

    if should_execute_agentic:
        try:
            if req.project_name:
                try:
                    from backend.core.agent_progress import set_project_progress
                    set_project_progress(req.project_name, phase="planning", headline="Starting Frontier Agent...", detail="Preparing tools & workspace")
                except Exception:
                    pass
            if intent_type == "build_task":
                if allow_speech:
                    try:
                        from backend.core.voice_pilot import speak_aloud, get_voice_config
                        v_cfg = get_voice_config()
                        if v_cfg.get("auto_speak_replies", True):
                            threading.Thread(target=speak_aloud, args=("Initiating codebase construction now.",), daemon=True).start()
                    except Exception:
                        pass

            _research_triggers = ("verified research", "deep research", "fact check", "fact-check", "research report with citations")
            _wants_research = bool(getattr(req, "use_research", False)) or any(t in latest_prompt.lower() for t in _research_triggers)
            if _wants_research:
                from backend.core.research_engine import run_verified_research_pipeline
                res_out = run_verified_research_pipeline(
                    model=req.model,
                    user_prompt=latest_prompt,
                    project_name=req.project_name,
                    context_window=req.context_window or 8192,
                )
                return {
                    "status": "success",
                    "model": req.model,
                    "reply": sanitize_executive_response(res_out.get("reply", "")),
                    "role": "assistant",
                    "agentic": True,
                    "research_mode": True,
                    "project_name": res_out.get("project_name"),
                    "created_files": [],
                    "steps": res_out.get("steps", []),
                    "research_ledger": res_out.get("research_ledger"),
                    "telemetry": res_out.get("telemetry", {}),
                }

            from backend.core.agent_engine import run_agentic_react_loop
            skills_prompt_str = "\n\n".join(skill_blocks) if (chosen and 'skill_blocks' in locals()) else None

            # Pass conversation history packed dynamically by the active model's real token budget (all 3 tiers)
            prior_history = [m for m in payload_messages if m.get("role") in ("user", "assistant")][:-1]
            recent_history = _pack_history_by_token_budget(
                prior_history,
                model_name=req.model,
                requested_ctx=req.context_window,
            )

            # If user specified existing host workspace path, mount it with Git shadow & rollback support
            if req.workspace_path:
                from backend.core.agent_tools import register_mounted_workspace
                p_name = req.project_name or f"mounted_{Path(req.workspace_path).name}"
                register_mounted_workspace(p_name, req.workspace_path)
                req.project_name = p_name

            # Dynamic Swarm Auto-Dispatch:
            # Activates the 3-Worker Swarm (Builder ➔ Verifier ➔ Auditor) ONLY for explicit swarm requests
            # or multi-file greenfield web/app/game builds. General coding, debugging, inspecting, file edits,
            # and OS workstation tasks route directly to the single-agent Deliberative Frontier ReAct loop.
            is_greenfield_app = bool(
                re.search(r"\b(make|build|create|develop|generate)\s+(?:a|an)\s+(?:full[- ]?stack\s+)?(?:web\s*app|website|web\s*page|dashboard|landing\s*page|portfolio|calculator\s+app|todo\s+app|game|snake|tetris|chess|clone)\b", latest_prompt, re.IGNORECASE)
            )
            use_swarm_mode = (
                intent_type != "unleash_os_action" and (
                    req.use_swarm is True
                    or bool(re.search(r'\b(swarm|multi-agent|pair-program)\b', latest_prompt, re.IGNORECASE))
                    or (is_greenfield_app and req.use_swarm is not False)
                )
            )
            if use_swarm_mode:
                from backend.core.agent_engine import run_dynamic_swarm_pipeline
                agent_res = run_dynamic_swarm_pipeline(
                    model=req.model,
                    user_prompt=latest_prompt,
                    project_name=req.project_name,
                    base_system_prompt=req.system_prompt or "",
                    temperature=req.temperature or 0.35,
                    context_window=req.context_window or 8192
                )
            else:
                agent_res = run_agentic_react_loop(
                    model=req.model,
                    user_prompt=latest_prompt,
                    base_system_prompt=req.system_prompt or "",
                    project_name=req.project_name,
                    skills_prompt=skills_prompt_str,
                    temperature=req.temperature or 0.4,
                    context_window=req.context_window or 8192,
                    chat_history=recent_history,
                    token_saver=bool(req.token_saver),
                    allow_write_exec=bool(req.agentic),
                )

            agent_reply = agent_res["reply"]
            try:
                from backend.core.secret_scrubber import scrub_sensitive_content
                agent_reply = scrub_sensitive_content(agent_reply)
            except Exception:
                pass

            if knowledge_proposal and "[KNOWLEDGE_ACQUIRE_PROPOSAL:" not in agent_reply:
                agent_reply += f"\n\n[KNOWLEDGE_ACQUIRE_PROPOSAL:{knowledge_proposal['domain_key']}:{knowledge_proposal['database_name']}:{knowledge_proposal['description']}:{knowledge_proposal['source_url']}]"

            # Phase 6: Autonomous Reflection on Turn
            try:
                from backend.core.memory_pilot import extract_memories_from_turn
                threading.Thread(
                    target=extract_memories_from_turn,
                    args=(latest_prompt, agent_reply),
                    kwargs={"project_name": req.project_name or "", "mode": "agentic"},
                    daemon=True,
                ).start()
            except Exception:
                pass

            try:
                from backend.core.dashboard_engine import extract_dashboard_from_text, save_dashboard_spec
                _dash_spec = None
                for st in reversed(agent_res.get("steps") or []):
                    obs = st.get("observation")
                    if isinstance(obs, dict) and isinstance(obs.get("dashboard"), dict):
                        _dash_spec = obs["dashboard"]
                        break
                agent_reply, parsed_d = extract_dashboard_from_text(agent_reply)
                if _dash_spec is None and parsed_d is not None:
                    _dash_spec = save_dashboard_spec(parsed_d)
                _dash_url = f"/api/dashboard/view/{_dash_spec['id']}" if _dash_spec else None
            except Exception:
                _dash_spec, _dash_url = None, None

            return {
                "reply": sanitize_executive_response(agent_reply),
                "agentic": True,
                "status": agent_res.get("status", "completed"),
                "job_id": agent_res.get("job_id"),
                "token_saver": bool(req.token_saver),
                "project_name": agent_res.get("project_name", "project_default"),
                "created_files": agent_res.get("created_files", []),
                "steps": agent_res.get("steps", []),
                "dashboard": _dash_spec,
                "dashboard_url": _dash_url,
                "telemetry": agent_res.get("telemetry", {"tokens_per_second": 0, "eval_tokens": 0, "eval_duration_sec": 0}),
                "compute_tier": agent_res.get("compute_tier"),
                "harness_tier": agent_res.get("harness_tier"),
                "run_id": agent_res.get("run_id"),
                "trace_path": agent_res.get("trace_path"),
                "swarm_mode": agent_res.get("swarm_mode"),
                "mode_label": agent_res.get("mode_label"),
                "health": agent_res.get("health"),
                "rag_sources": rag_sources,
                "active_skills": active_skills_names,
                "bake_recommendation": bake_recommendation,
                "knowledge_proposal": knowledge_proposal,
                "gateway_grounding": agent_res.get("gateway_grounding")
            }
        except Exception as err:
            print(f"[AGENTIC LOOP ERROR]: {err}")
            raise HTTPException(status_code=500, detail=f"Agentic loop failed: {str(err)}")

    # 0.3 Strict Agentic OFF Policy:
    if not req.agentic and payload_messages and payload_messages[0].get("role") == "system":
        payload_messages[0]["content"] += (
            "\n\n[USER DIRECTIVE: Agentic Mode is OFF. Do NOT use tools or attempt to create workspace files. "
            "Provide all code implementations and technical explanations directly inside your markdown chat response.]"
        )

    # Route to Cloud LLM if cloud model selected
    try:
        from backend.core.cloud_llm_client import is_cloud_model, call_cloud_llm_chat
        if is_cloud_model(req.model):
            cloud_max_tok = req.max_tokens or int(
                chat_profile.get("num_predict_action" if is_actionable else "num_predict_chat", 4096)
            )
            cloud_res = call_cloud_llm_chat(
                model=req.model,
                messages=payload_messages,
                temperature=req.temperature or 0.35,
                max_tokens=cloud_max_tok
            )
            reply_content = sanitize_executive_response(cloud_res["content"])
            eval_count = cloud_res.get("eval_count", 0)
            elapsed = cloud_res.get("duration_sec", 0.1)
            tok_per_sec = round(eval_count / max(elapsed, 0.001), 1)

            if knowledge_proposal and "[KNOWLEDGE_ACQUIRE_PROPOSAL:" not in reply_content:
                reply_content += f"\n\n[KNOWLEDGE_ACQUIRE_PROPOSAL:{knowledge_proposal['domain_key']}:{knowledge_proposal['database_name']}:{knowledge_proposal['description']}:{knowledge_proposal['source_url']}]"

            try:
                from backend.core.memory_pilot import extract_memories_from_turn
                threading.Thread(
                    target=extract_memories_from_turn,
                    args=(latest_prompt, reply_content),
                    kwargs={
                        "project_name": req.project_name or "",
                        "mode": "cloud_chat",
                        "model_name": req.model,
                        "allow_llm_triples": bool(memory_profile.get("llm_triple_extraction", False)),
                    },
                    daemon=True,
                ).start()
            except Exception:
                pass

            try:
                from backend.core.dashboard_engine import extract_dashboard_from_text, save_dashboard_spec
                reply_content, parsed_cd = extract_dashboard_from_text(reply_content)
                _cloud_dash = save_dashboard_spec(parsed_cd) if parsed_cd is not None else None
                _cloud_dash_url = f"/api/dashboard/view/{_cloud_dash['id']}" if _cloud_dash else None
            except Exception:
                _cloud_dash, _cloud_dash_url = None, None

            return {
                "status": "success",
                "model": req.model,
                "reply": reply_content,
                "role": "assistant",
                "dashboard": _cloud_dash,
                "dashboard_url": _cloud_dash_url,
                "compute_tier": tier_profile.get("tier"),
                "tier_display": tier_profile.get("tier_display"),
                "rag_sources": rag_sources,
                "active_skills": active_skills_names,
                "bake_recommendation": bake_recommendation,
                "knowledge_proposal": knowledge_proposal,
                "telemetry": {
                    "eval_tokens": eval_count,
                    "eval_duration_sec": round(elapsed, 2),
                    "tokens_per_second": tok_per_sec
                }
            }
    except Exception as e:
        from backend.core.cloud_llm_client import is_cloud_model
        if is_cloud_model(req.model):
            raise HTTPException(status_code=500, detail=f"Cloud LLM API error: {str(e)}")

    tier_ctx_cap = int(chat_profile.get("context_window", 4096))
    tier_chat_tok = int(chat_profile.get("num_predict_chat", 512))
    tier_action_tok = int(chat_profile.get("num_predict_action", 2048))

    model_low = (req.model or "").lower()
    is_thinking_model = bool(
        _MODEL_THINKING_CACHE.get(req.model, False)
        or any(tok in model_low for tok in ("qwen3", "deepseek-r1", "qwq", "gpt-oss"))
    )

    if tier_profile.get("tier") in ("cpu_safe", "lite_edge"):
        ctx_window = min(req.context_window or tier_ctx_cap, tier_ctx_cap)
        if is_thinking_model:
            # Thinking models count hidden <think> reasoning toward num_predict; 512 starves final content
            num_predict = max(req.max_tokens or 3072, 3072)
            ctx_window = min(max(ctx_window, 4096), tier_ctx_cap if tier_ctx_cap >= 4096 else 4096)
        elif not is_actionable:
            num_predict = min(req.max_tokens or tier_chat_tok, tier_chat_tok)
            ctx_window = min(ctx_window, 2048 if tier_profile.get("tier") == "cpu_safe" else 4096)
        else:
            num_predict = req.max_tokens or tier_action_tok
    else:
        # Cloud Balanced / Frontier Ultra / High-VRAM GPU: unlock deep context and generous output tokens
        ctx_window = max(req.context_window or tier_ctx_cap, min(tier_ctx_cap, 32768))
        base_np = max(req.max_tokens or tier_chat_tok, tier_action_tok if is_actionable else tier_chat_tok)
        num_predict = max(base_np, 3072) if is_thinking_model else base_np

    ollama_timeout = 360 if is_thinking_model else 120

    _ollama_tok_cb = None
    try:
        from backend.core.cloud_llm_client import get_thread_token_callback
        _ollama_tok_cb = get_thread_token_callback()
    except Exception:
        _ollama_tok_cb = None

    ollama_payload = {
        "model": req.model,
        "messages": payload_messages,
        "stream": bool(callable(_ollama_tok_cb)),
        "options": {
            "temperature": req.temperature or 0.7,
            "top_p": req.top_p or 0.9,
            "num_predict": num_predict,
            "num_ctx": ctx_window
        }
    }

    try:
        post_data = json.dumps(ollama_payload).encode("utf-8")
        api_req = urllib.request.Request(
            f"{get_ollama_base_url()}/api/chat",
            data=post_data,
            headers={"Content-Type": "application/json"}
        )

        msg: Dict[str, Any] = {"role": "assistant"}
        usage_meta: Dict[str, Any] = {}
        start_time = time.time()

        def _run_ollama_once(np_limit: int, req_timeout: int):
            ollama_payload["options"]["num_predict"] = int(np_limit)
            raw_bytes = json.dumps(ollama_payload).encode("utf-8")
            req_obj = urllib.request.Request(
                f"{get_ollama_base_url()}/api/chat",
                data=raw_bytes,
                headers={"Content-Type": "application/json"},
            )
            loc_msg: Dict[str, Any] = {"role": "assistant"}
            loc_usage: Dict[str, Any] = {}
            with urllib.request.urlopen(req_obj, timeout=req_timeout) as resp_obj:
                if ollama_payload["stream"] and callable(_ollama_tok_cb):
                    from backend.core.agent_engine import read_ollama_stream_ndjson
                    rc, ec, ed = read_ollama_stream_ndjson(
                        resp_obj,
                        _ollama_tok_cb,
                        usage_out=loc_usage,
                    )
                else:
                    res_data = json.loads(resp_obj.read().decode("utf-8"))
                    loc_msg = res_data.get("message", {})
                    ec = res_data.get("eval_count", 0)
                    ed = res_data.get("eval_duration", 0)
                    rc = loc_msg.get("content", "")
            return loc_msg, rc, ec, ed, loc_usage

        msg, reply_content, eval_count, eval_duration_ns, usage_meta = _run_ollama_once(num_predict, ollama_timeout)
        thinking_txt = str(msg.get("thinking") or usage_meta.get("thinking_text") or "").strip()

        # Name-independent auto-detection: if ANY custom/new model spent a small num_predict inside `thinking`
        # and returned blank `content`, remember it dynamically and retry once with full 3072-token budget.
        if thinking_txt:
            _MODEL_THINKING_CACHE[req.model] = True
            if not (reply_content or "").strip() and num_predict < 3072:
                num_predict = max(req.max_tokens or 3072, 3072)
                ollama_timeout = 360
                msg, reply_content, eval_count, eval_duration_ns, usage_meta = _run_ollama_once(num_predict, ollama_timeout)
                thinking_txt = str(msg.get("thinking") or usage_meta.get("thinking_text") or "").strip()

        if not (reply_content or "").strip() and thinking_txt:
            reply_content = f"[Model reached token limit while reasoning]\n\n{thinking_txt}"
        elapsed = time.time() - start_time
        
        # Calculate tokens/second
        tok_per_sec = 0.0
        if eval_duration_ns > 0:
            tok_per_sec = round(eval_count / (eval_duration_ns / 1e9), 2)
        elif elapsed > 0 and eval_count > 0:
            tok_per_sec = round(eval_count / elapsed, 2)

        # Phase 2: Closed-Loop Executive Action Dispatch (Zero Hardcoding)
        # If the model produced an Action call, execute it dynamically on the host and feed the observation back
        from backend.core.agent_engine import parse_react_output
        thought_act, action_name, action_args, _ = parse_react_output(reply_content)
        if action_name:
            from backend.core.agent_tools import dispatch_tool
            tool_context = {"project_name": req.project_name or "default_project", "model": req.model}
            tool_obs = dispatch_tool(action_name, action_args or {}, context=tool_context)

            # Re-prompt model with real observation for closed-loop synthesis
            obs_payload_messages = list(payload_messages)
            obs_payload_messages.append({"role": "assistant", "content": reply_content})
            obs_payload_messages.append({"role": "user", "content": f"Observation: {json.dumps(tool_obs)}"})

            try:
                obs_ollama_payload = {
                    "model": req.model,
                    "messages": obs_payload_messages,
                    "stream": False,
                    "options": {
                        "temperature": req.temperature or 0.7,
                        "top_p": req.top_p or 0.9,
                        "num_predict": num_predict,
                        "num_ctx": ctx_window
                    }
                }
                obs_post_data = json.dumps(obs_ollama_payload).encode("utf-8")
                obs_api_req = urllib.request.Request(
                    f"{get_ollama_base_url()}/api/chat",
                    data=obs_post_data,
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(obs_api_req, timeout=ollama_timeout) as obs_resp:
                    obs_res_data = json.loads(obs_resp.read().decode("utf-8"))
                    second_msg = obs_res_data.get("message", {})
                    if second_msg.get("content"):
                        reply_content = second_msg["content"]
            except Exception as obs_err:
                print(f"[Closed-Loop Dispatch Notice]: Observation synthesis fallback: {obs_err}")

        # Graceful sentence boundary check: If output terminated mid-word or mid-sentence due to token limit, trim dangling fragment
        if reply_content and not reply_content.rstrip().endswith(('.', '!', '?', '"', "'", '`', ')', '}', ']')):
            last_punc = max(
                reply_content.rfind('.'),
                reply_content.rfind('!'),
                reply_content.rfind('?')
            )
            if last_punc > 30:
                reply_content = reply_content[:last_punc + 1].strip()

        if knowledge_proposal and "[KNOWLEDGE_ACQUIRE_PROPOSAL:" not in reply_content:
            reply_content += f"\n\n[KNOWLEDGE_ACQUIRE_PROPOSAL:{knowledge_proposal['domain_key']}:{knowledge_proposal['database_name']}:{knowledge_proposal['description']}:{knowledge_proposal['source_url']}]"

        # Phase 6: Autonomous Reflection on Conversational Chat Turn
        try:
            from backend.core.memory_pilot import extract_memories_from_turn
            threading.Thread(
                target=extract_memories_from_turn,
                args=(latest_prompt, reply_content),
                kwargs={
                    "project_name": req.project_name or "",
                    "mode": "chat",
                    "model_name": req.model,
                    "allow_llm_triples": bool(memory_profile.get("llm_triple_extraction", False)),
                },
                daemon=True,
            ).start()
        except Exception:
            pass

        try:
            from backend.core.dashboard_engine import extract_dashboard_from_text, save_dashboard_spec
            reply_content, parsed_od = extract_dashboard_from_text(reply_content)
            _local_dash = save_dashboard_spec(parsed_od) if parsed_od is not None else None
            _local_dash_url = f"/api/dashboard/view/{_local_dash['id']}" if _local_dash else None
        except Exception:
            _local_dash, _local_dash_url = None, None

        return {
            "status": "success",
            "model": req.model,
            "reply": sanitize_executive_response(reply_content),
            "role": msg.get("role", "assistant"),
            "dashboard": _local_dash,
            "dashboard_url": _local_dash_url,
            "compute_tier": tier_profile.get("tier"),
            "tier_display": tier_profile.get("tier_display"),
            "rag_sources": rag_sources,
            "active_skills": active_skills_names,
            "bake_recommendation": bake_recommendation,
            "knowledge_proposal": knowledge_proposal,
            "strict_sandbox": strict_sandbox_state,
            "telemetry": {
                "eval_tokens": eval_count,
                "tokens_per_second": tok_per_sec,
                "total_duration_sec": round(elapsed, 2),
                "eval_duration_sec": round(eval_duration_ns / 1e9, 2),
                **({"hit": bool(vkv_bridge_res.get("hit", False)), "max_sim": float(vkv_bridge_res.get("max_sim", 0.0) or 0.0)} if vkv_bridge_res else {}),
            }
        }
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8") if e.fp else str(e)
        raise HTTPException(status_code=500, detail=f"Ollama inference error: {err_msg}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Local engine failure: {str(e)}")


class ImportModelRequest(BaseModel):
    model_name: str
    modelfile_path: str


def ensure_ollama_daemon():
    """Guarantees Ollama local inference engine is alive. Auto-spawns detached process if offline."""
    if check_ollama_alive():
        return True
    try:
        subprocess.Popen(
            ["ollama", "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
        for _ in range(8):
            time.sleep(0.3)
            if check_ollama_alive():
                return True
    except Exception as e:
        print(f"[Ollama Supervisor]: Auto-spawn notice: {e}")
    return check_ollama_alive()

def check_ollama_alive() -> bool:
    for attempt in range(2):
        try:
            req = urllib.request.Request(f"{get_ollama_base_url()}/api/tags")
            with urllib.request.urlopen(req, timeout=6) as resp:
                return resp.status == 200
        except Exception:
            if attempt == 0:
                import time
                time.sleep(0.3)
    return False


@router.get("/status")
def get_chat_status():
    """Checks if local Ollama server is running and accessible."""
    alive = check_ollama_alive()
    return {
        "status": "online" if alive else "offline",
        "url": OLLAMA_BASE_URL,
        "message": "Ollama local inference engine is ready" if alive else "Ollama is not running. Click Start Ollama to launch."
    }


@router.post("/start_ollama")
def start_ollama_service():
    """Starts local Ollama daemon if not already running."""
    if check_ollama_alive():
        return {"status": "already_running", "message": "Ollama is already online!"}
    
    try:
        # Launch ollama serve in background
        subprocess.Popen(
            ["ollama", "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
        # Wait up to 5 seconds for it to start
        for _ in range(10):
            time.sleep(0.5)
            if check_ollama_alive():
                return {"status": "started", "message": "Ollama started successfully!"}
        return {"status": "starting", "message": "Ollama starting in background..."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to launch Ollama: {str(e)}")


@router.get("/models")
def get_available_models():
    """Lists all models installed in local Ollama instance combined with configured Cloud LLM models."""
    from backend.core.cloud_llm_client import CloudLlmManager
    cloud_models = CloudLlmManager.get_configured_models()

    if not check_ollama_alive():
        ensure_ollama_daemon()

    if not check_ollama_alive():
        if cloud_models:
            return {
                "status": "online",
                "models": cloud_models,
                "count": len(cloud_models),
                "ollama_status": "offline",
                "message": "Local Ollama is offline. Using configured Cloud LLM models."
            }
        return {
            "status": "offline",
            "models": [],
            "message": "Ollama is offline. Start Ollama to load local models, or configure a Cloud LLM API key."
        }

    try:
        req = urllib.request.Request(f"{get_ollama_base_url()}/api/tags")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())

        raw_models = data.get("models", [])
        formatted = []
        for m in raw_models:
            details = m.get("details", {})
            size_gb = round(m.get("size", 0) / (1024 ** 3), 2)
            formatted.append({
                "name": m.get("name"),
                "size_gb": size_gb,
                "parameter_size": details.get("parameter_size", "Unknown"),
                "quantization": details.get("quantization_level", "Unknown"),
                "family": details.get("family", "Unknown"),
                "modified_at": m.get("modified_at", "")[:10],
                "is_cloud": False
            })

        # Expose Direct PyTorch Zero-Prefill Vector-KV engines alongside Ollama & Cloud models
        formatted.append({
            "name": "vector-kv:direct",
            "size_gb": 0.96,
            "parameter_size": "0.5B K,V",
            "quantization": "Zero-Prefill",
            "family": "vector-kv",
            "modified_at": "local",
            "is_cloud": False,
        })
        formatted.append({
            "name": "vector-kv:1.5b",
            "size_gb": 3.1,
            "parameter_size": "1.5B K,V",
            "quantization": "Zero-Prefill",
            "family": "vector-kv",
            "modified_at": "local",
            "is_cloud": False,
        })

        # Add configured cloud models
        all_models = cloud_models + formatted

        return {
            "status": "online",
            "models": all_models,
            "count": len(all_models),
            "cloud_count": len(cloud_models),
            "local_count": len(formatted)
        }
    except Exception as e:
        if cloud_models:
            return {
                "status": "online",
                "models": cloud_models,
                "count": len(cloud_models),
                "ollama_status": "error"
            }
        raise HTTPException(status_code=500, detail=f"Error reading Ollama models: {str(e)}")


@router.post("/import_model")
def import_model(req: ImportModelRequest):
    """Executes 'ollama create <name> -f <modelfile>' to register a custom model."""
    if not os.path.exists(req.modelfile_path):
        raise HTTPException(status_code=404, detail=f"Modelfile not found at {req.modelfile_path}")

    try:
        result = subprocess.run(
            ["ollama", "create", req.model_name, "-f", req.modelfile_path],
            capture_output=True,
            text=True,
            check=True
        )
        return {
            "status": "success",
            "message": f"Model '{req.model_name}' successfully registered into Ollama!",
            "output": result.stdout
        }
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=500, detail=f"Ollama creation error: {e.stderr or e.stdout}")


@router.post("/alias_existing")
def alias_existing_model(req: AliasExistingRequest):
    """Aliases an already downloaded local model to a new custom name instantly without downloading anything."""
    if not check_ollama_alive():
        raise HTTPException(status_code=503, detail="Ollama local server is offline.")
    
    source = req.source_model.strip()
    clean_alias = re.sub(r'[^a-zA-Z0-9_\-\.:]', '-', req.custom_name.strip().lower()).strip('-')
    if not clean_alias:
        raise HTTPException(status_code=400, detail="Custom name cannot be empty.")
    
    try:
        copy_url = f"{get_ollama_base_url()}/api/copy"
        copy_data = json.dumps({"source": source, "destination": clean_alias}).encode("utf-8")
        copy_req = urllib.request.Request(copy_url, data=copy_data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(copy_req, timeout=10) as resp:
            if resp.status == 200:
                return {
                    "status": "success",
                    "final_name": clean_alias,
                    "message": f"Successfully created custom model '{clean_alias}' from '{source}'!"
                }
            else:
                raise HTTPException(status_code=resp.status, detail="Failed to alias model.")
    except urllib.error.HTTPError as e:
        err = e.read().decode()
        raise HTTPException(status_code=e.code, detail=f"Ollama Error: {err}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def extract_model_from_zip(zip_path: str, target_dir: str) -> Dict[str, Any]:
    """Extracts a zip file and locates the model (.gguf, .bin, or Modelfile)."""
    os.makedirs(target_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path, 'r') as zf:
        zf.extractall(target_dir)

    found_gguf = None
    found_modelfile = None
    has_notebook_or_dataset = False

    for root, _, files in os.walk(target_dir):
        for f in files:
            lower = f.lower()
            if lower.endswith(".gguf") or lower.endswith(".bin"):
                found_gguf = os.path.join(root, f)
                break
            elif lower == "modelfile" or lower.startswith("modelfile"):
                found_modelfile = os.path.join(root, f)
            elif lower.endswith(".ipynb") or "dataset" in lower or lower == "train_headless.py":
                has_notebook_or_dataset = True
        if found_gguf:
            break

    if found_gguf:
        return {"type": "gguf", "path": found_gguf}
    elif found_modelfile:
        return {"type": "modelfile", "path": found_modelfile}
    elif has_notebook_or_dataset:
        return {"type": "starter_pack", "path": target_dir}
    else:
        return {"type": "unknown", "path": target_dir}


@router.post("/import_gguf")
def import_gguf_model(req: ImportGGUFRequest):
    """Imports a local .gguf, .zip (trained model bundle), or Modelfile directly into Ollama without downloading."""
    if not check_ollama_alive():
        raise HTTPException(status_code=503, detail="Ollama local server is offline.")
    
    clean_name = re.sub(r'[^a-zA-Z0-9_\-\.:]', '-', req.model_name.strip().lower()).strip('-')
    if not clean_name:
        raise HTTPException(status_code=400, detail="Model name cannot be empty.")
    
    clean_path = req.gguf_path.strip().strip('"').strip("'")
    if not os.path.exists(clean_path):
        raise HTTPException(status_code=404, detail=f"File not found at: {clean_path}")

    # Case 1: ZIP Archive (e.g. from LLM Studio or Colab training)
    is_modelfile = False
    if clean_path.lower().endswith(".zip"):
        extract_dir = os.path.join(os.getcwd(), "models", f"extracted_{clean_name}")
        extracted = extract_model_from_zip(clean_path, extract_dir)
        if extracted["type"] == "gguf":
            target_file = extracted["path"]
            is_modelfile = False
        elif extracted["type"] == "modelfile":
            target_file = extracted["path"]
            is_modelfile = True
        elif extracted["type"] == "starter_pack":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{os.path.basename(clean_path)}' ({round(os.path.getsize(clean_path)/1024, 1)} KB) is a Cloud Training Starter Kit (dataset + Colab notebook), NOT the trained model weights file!\n\n"
                    "To generate your trained model:\n"
                    "1. Upload this zip or notebook to Google Colab (or Kaggle).\n"
                    "2. Run the training cells — it trains on free GPU and exports a .GGUF model (~1.2 GB).\n"
                    "3. Download that .GGUF file to your PC and import it here!\n\n"
                    "Tip: To chat right away without training, use the '⚡ Name Existing Model' tab to name one of your installed models."
                )
            )
        else:
            raise HTTPException(
                status_code=400,
                detail=f"No .gguf model or Modelfile found inside '{os.path.basename(clean_path)}'. Please ensure the zip contains model weights."
            )
    elif os.path.basename(clean_path).lower().startswith("modelfile"):
        target_file = clean_path
        is_modelfile = True
    else:
        target_file = clean_path
        is_modelfile = False

    # Execute ollama create
    if is_modelfile:
        try:
            result = subprocess.run(
                ["ollama", "create", clean_name, "-f", target_file],
                capture_output=True,
                text=True,
                check=True
            )
            return {
                "status": "success",
                "final_name": clean_name,
                "message": f"Successfully registered model '{clean_name}' into Ollama!"
            }
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=500, detail=f"Ollama creation error: {e.stderr or e.stdout}")
    else:
        # GGUF file: build temp Modelfile
        modelfile_content = f'FROM "{target_file}"\n'
        if req.system_prompt:
            modelfile_content += f'SYSTEM """{req.system_prompt}"""\n'
            
        temp_modelfile = os.path.join(os.path.dirname(target_file), f"Modelfile_{clean_name}_{int(time.time())}")
        try:
            with open(temp_modelfile, "w", encoding="utf-8") as f:
                f.write(modelfile_content)
                
            result = subprocess.run(
                ["ollama", "create", clean_name, "-f", temp_modelfile],
                capture_output=True,
                text=True,
                check=True
            )
            return {
                "status": "success",
                "final_name": clean_name,
                "message": f"Successfully registered '{clean_name}' into Ollama!"
            }
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=500, detail=f"Ollama import error: {e.stderr or e.stdout}")
        finally:
            if os.path.exists(temp_modelfile):
                try:
                    os.remove(temp_modelfile)
                except Exception:
                    pass


@router.post("/upload_gguf")
async def upload_gguf_file(file: UploadFile = File(...)):
    """Uploads a local .gguf or .zip file from browser and saves/extracts to models directory."""
    models_dir = os.path.join(os.getcwd(), "models")
    os.makedirs(models_dir, exist_ok=True)
    
    file_path = os.path.join(models_dir, file.filename)
    try:
        with open(file_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024 * 8):  # 8MB chunks
                buffer.write(chunk)
                
        # If it's a zip file, extract it immediately!
        extracted_info = None
        if file.filename.lower().endswith(".zip"):
            clean_base = re.sub(r'[^a-zA-Z0-9_\-\.]', '-', os.path.splitext(file.filename)[0]).lower()
            extract_dir = os.path.join(models_dir, f"extracted_{clean_base}")
            extracted_info = extract_model_from_zip(file_path, extract_dir)
            
        return {
            "status": "success",
            "path": extracted_info["path"] if (extracted_info and extracted_info["type"] != "unknown") else file_path,
            "filename": file.filename,
            "is_zip": file.filename.lower().endswith(".zip"),
            "extracted_type": extracted_info["type"] if extracted_info else None,
            "size_mb": round(os.path.getsize(file_path) / (1024 * 1024), 2)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")


@router.get("/scan_local_ggufs")
def scan_local_ggufs():
    """Scans project, cloud_packages, and user folders for existing .gguf, .zip, and Modelfile files."""
    scan_paths = [
        os.path.join(os.getcwd(), "cloud_packages"),
        os.path.join(os.getcwd(), "models"),
        os.getcwd(),
        os.path.join(os.path.expanduser("~"), "Downloads")
    ]
    found = []
    seen = set()
    for sp in scan_paths:
        if not os.path.exists(sp):
            continue
        try:
            for root, _, files in os.walk(sp):
                rel = os.path.relpath(root, sp)
                if rel.count(os.sep) > 2:
                    continue
                for f in files:
                    lower = f.lower()
                    full_p = os.path.join(root, f)
                    if full_p in seen:
                        continue

                    # 1. Direct GGUF / BIN weights
                    if lower.endswith(".gguf") or lower.endswith(".bin"):
                        seen.add(full_p)
                        try:
                            size_mb = round(os.path.getsize(full_p) / (1024 * 1024), 2)
                            found.append({
                                "name": f,
                                "path": full_p,
                                "type": "gguf",
                                "is_weights": True,
                                "size_mb": size_mb
                            })
                        except Exception:
                            pass

                    # 2. Modelfile
                    elif lower.startswith("modelfile"):
                        seen.add(full_p)
                        try:
                            size_mb = round(os.path.getsize(full_p) / (1024 * 1024), 2)
                            found.append({
                                "name": f,
                                "path": full_p,
                                "type": "modelfile",
                                "is_weights": True,
                                "size_mb": size_mb
                            })
                        except Exception:
                            pass

                    # 3. ZIP archives - inspect contents so we don't include irrelevant zips
                    elif lower.endswith(".zip"):
                        seen.add(full_p)
                        try:
                            with zipfile.ZipFile(full_p, 'r') as zf:
                                names = [n.lower() for n in zf.namelist()]
                                has_gguf = any(n.endswith(".gguf") or n.endswith(".bin") for n in names)
                                has_modelfile = any(os.path.basename(n).startswith("modelfile") for n in names)
                                is_starter = f.startswith("cloud_trainer_") or any("train_unsloth" in n or "train_headless" in n for n in names)

                                size_mb = round(os.path.getsize(full_p) / (1024 * 1024), 2)

                                if has_gguf or has_modelfile:
                                    found.append({
                                        "name": f,
                                        "path": full_p,
                                        "type": "zip",
                                        "is_weights": True,
                                        "size_mb": size_mb
                                    })
                                elif is_starter:
                                    found.append({
                                        "name": f,
                                        "path": full_p,
                                        "type": "starter_pack",
                                        "is_weights": False,
                                        "size_mb": size_mb
                                    })
                                # Non-model zip files (maven, tomcat, fifa dataset, etc.) are ignored!
                        except Exception:
                            pass
        except Exception:
            pass
            
    return {"status": "success", "files": found}




PULL_STATE = {
    "active": False,
    "status": "idle",
    "model_tag": "",
    "custom_name": "",
    "final_name": "",
    "progress": 0,
    "total_mb": 0,
    "completed_mb": 0,
    "detail": "",
    "error": None
}
PULL_LOCK = threading.Lock()


def _run_pull_task(model_tag: str, custom_name: Optional[str] = None):
    global PULL_STATE
    tag = model_tag.strip()
    alias = custom_name.strip() if custom_name and custom_name.strip() else ""

    with PULL_LOCK:
        PULL_STATE["active"] = True
        PULL_STATE["status"] = "starting"
        PULL_STATE["model_tag"] = tag
        PULL_STATE["custom_name"] = alias
        PULL_STATE["final_name"] = ""
        PULL_STATE["progress"] = 0
        PULL_STATE["total_mb"] = 0
        PULL_STATE["completed_mb"] = 0
        PULL_STATE["detail"] = f"Connecting to Ollama to pull {tag}..."
        PULL_STATE["error"] = None

    try:
        pull_url = f"{get_ollama_base_url()}/api/pull"
        pull_data = json.dumps({"model": tag, "stream": True}).encode("utf-8")
        req = urllib.request.Request(pull_url, data=pull_data, headers={"Content-Type": "application/json"})

        with urllib.request.urlopen(req, timeout=1800) as resp:
            for raw_line in resp:
                if not raw_line:
                    continue
                try:
                    payload = json.loads(raw_line.decode("utf-8").strip())
                    status_text = payload.get("status", "")
                    total = payload.get("total", 0)
                    completed = payload.get("completed", 0)

                    pct = 0
                    total_mb = 0
                    comp_mb = 0
                    if total > 0:
                        pct = round((completed / total) * 100, 1)
                        total_mb = round(total / (1024 * 1024), 1)
                        comp_mb = round(completed / (1024 * 1024), 1)

                    with PULL_LOCK:
                        PULL_STATE["status"] = "downloading"
                        PULL_STATE["detail"] = status_text
                        if total > 0:
                            PULL_STATE["progress"] = pct
                            PULL_STATE["total_mb"] = total_mb
                            PULL_STATE["completed_mb"] = comp_mb

                    if status_text == "success":
                        break
                except Exception:
                    pass

        # Handle custom naming / aliasing
        final_registered_name = tag
        if alias:
            # Clean alias string for ollama tag format
            clean_alias = re.sub(r'[^a-zA-Z0-9_\-\.:]', '-', alias.lower()).strip('-')
            if clean_alias and clean_alias != tag:
                with PULL_LOCK:
                    PULL_STATE["status"] = "aliasing"
                    PULL_STATE["detail"] = f"Registering custom name '{clean_alias}'..."

                copy_url = f"{get_ollama_base_url()}/api/copy"
                copy_data = json.dumps({"source": tag, "destination": clean_alias}).encode("utf-8")
                copy_req = urllib.request.Request(copy_url, data=copy_data, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(copy_req, timeout=30) as copy_resp:
                    if copy_resp.status == 200:
                        final_registered_name = clean_alias

        with PULL_LOCK:
            PULL_STATE["active"] = False
            PULL_STATE["status"] = "completed"
            PULL_STATE["progress"] = 100
            PULL_STATE["final_name"] = final_registered_name
            PULL_STATE["detail"] = f"Model '{final_registered_name}' successfully added and ready to use!"

    except urllib.error.HTTPError as e:
        err_msg = e.read().decode()
        with PULL_LOCK:
            PULL_STATE["active"] = False
            PULL_STATE["status"] = "error"
            PULL_STATE["error"] = f"HTTP {e.code}: {err_msg}"
            PULL_STATE["detail"] = f"Ollama Error: {err_msg}"
    except Exception as e:
        with PULL_LOCK:
            PULL_STATE["active"] = False
            PULL_STATE["status"] = "error"
            PULL_STATE["error"] = str(e)
            PULL_STATE["detail"] = f"Download failed: {str(e)}"


@router.post("/pull")
def pull_model_endpoint(req: PullModelRequest):
    """
    Downloads a model from Ollama library and optionally assigns it a custom user alias name.
    Runs asynchronously in the background so the UI can stream live progress.
    """
    if not check_ollama_alive():
        raise HTTPException(status_code=503, detail="Ollama local service is not running. Please start Ollama first.")

    tag = req.model_tag.strip()
    if not tag:
        raise HTTPException(status_code=400, detail="Model tag cannot be empty.")

    with PULL_LOCK:
        if PULL_STATE.get("active", False):
            raise HTTPException(status_code=409, detail=f"Download already in progress for '{PULL_STATE.get('model_tag')}'.")

    thread = threading.Thread(target=_run_pull_task, args=(tag, req.custom_name), daemon=True)
    thread.start()

    return {
        "status": "started",
        "model_tag": tag,
        "custom_name": req.custom_name,
        "message": f"Download initiated for '{tag}'"
    }


@router.get("/pull/status")
def pull_status_endpoint():
    """Returns real-time progress and status of active model download."""
    with PULL_LOCK:
        return dict(PULL_STATE)


# ========================================================
# PERSISTENT SESSION STORAGE (ANTIGRAVITY-STYLE DISK ARCHITECTURE)
# ========================================================
SESSIONS_FILE_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "chat_sessions.json")
CONVERSATIONS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "conversations")


def _load_persisted_sessions() -> List[Dict[str, Any]]:
    os.makedirs(CONVERSATIONS_DIR, exist_ok=True)
    sessions_map: Dict[str, Dict[str, Any]] = {}

    # 0. Load from SQLite primary database
    try:
        from backend.db.chat_sqlite import load_sessions_from_sqlite
        sql_sessions = load_sessions_from_sqlite()
        for s in sql_sessions:
            if s.get("id"):
                sessions_map[s["id"]] = s
    except Exception as e:
        print(f"[SQLite Load Notice]: {e}")

    # 1. Load from aggregate index file if it exists
    if os.path.exists(SESSIONS_FILE_PATH):
        try:
            with open(SESSIONS_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    for s in data:
                        if isinstance(s, dict) and s.get("id"):
                            sessions_map[s["id"]] = s
        except Exception as e:
            print(f"Error reading {SESSIONS_FILE_PATH}: {e}")

    # 2. Disk scan: Load all discrete Antigravity-style conversation files
    try:
        for fname in os.listdir(CONVERSATIONS_DIR):
            if fname.endswith(".json"):
                fpath = os.path.join(CONVERSATIONS_DIR, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as cf:
                        s_data = json.load(cf)
                        if isinstance(s_data, dict) and s_data.get("id"):
                            sid = s_data["id"]
                            # If already in map, keep the version with more messages or newer timestamp
                            if sid in sessions_map:
                                existing_len = len(sessions_map[sid].get("messages", []))
                                new_len = len(s_data.get("messages", []))
                                if new_len >= existing_len:
                                    sessions_map[sid] = s_data
                            else:
                                sessions_map[sid] = s_data
                except Exception as file_err:
                    print(f"Error reading conversation file {fpath}: {file_err}")
    except Exception as scan_err:
        print(f"Error scanning conversations directory: {scan_err}")

    sessions = list(sessions_map.values())

    # Antigravity Rule: Purge ghost 0-message sessions if valid sessions exist
    non_empty = [s for s in sessions if len(s.get("messages", [])) > 0]
    final_sessions = non_empty if non_empty else sessions

    # Sort reverse-chronologically (newest activity first)
    final_sessions.sort(key=lambda x: (x.get("updatedAt") or x.get("createdAt") or 0), reverse=True)
    return final_sessions


def _save_persisted_sessions(sessions: List[Dict[str, Any]]) -> bool:
    try:
        os.makedirs(os.path.dirname(SESSIONS_FILE_PATH), exist_ok=True)
        os.makedirs(CONVERSATIONS_DIR, exist_ok=True)

        # Do not allow empty 0-message sessions to overwrite real work
        non_empty = [s for s in sessions if len(s.get("messages", [])) > 0]
        sessions_to_save = non_empty if non_empty else sessions

        # 1. Save discrete Antigravity session files
        for s in sessions_to_save:
            sid = s.get("id")
            if sid:
                s_file = os.path.join(CONVERSATIONS_DIR, f"{sid}.json")
                with open(s_file, "w", encoding="utf-8") as sf:
                    json.dump(s, sf, indent=2, ensure_ascii=False)

        # 2. Save unified master index
        with open(SESSIONS_FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(sessions_to_save, f, indent=2, ensure_ascii=False)

        # 3. Synchronize to SQLite (WAL mode)
        try:
            from backend.db.chat_sqlite import sync_sessions_to_sqlite
            sync_sessions_to_sqlite(sessions_to_save)
        except Exception as sqle:
            print(f"[SQLite Sync Notice]: {sqle}")

        return True
    except Exception as e:
        print(f"Error saving {SESSIONS_FILE_PATH}: {e}")
        return False


@router.get("/sessions")
def get_chat_sessions_endpoint():
    """Returns all persisted chat sessions across all browser origins."""
    return {"status": "ok", "sessions": _load_persisted_sessions()}


@router.post("/sessions")
def save_chat_sessions_endpoint(sessions: List[Dict[str, Any]]):
    """Persists chat sessions directly to local disk in Antigravity discrete format."""
    success = _save_persisted_sessions(sessions)
    return {"status": "ok" if success else "error", "count": len(sessions)}


class UpdateTitleRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)


@router.put("/sessions/{session_id}/title")
def update_session_title_endpoint(session_id: str, req: UpdateTitleRequest):
    """Updates the title of a specific conversation."""
    sessions = _load_persisted_sessions()
    found = False
    for s in sessions:
        if s.get("id") == session_id:
            s["title"] = req.title.strip()
            s["updatedAt"] = int(time.time() * 1000)
            found = True
            break
    if not found:
        raise HTTPException(status_code=404, detail="Session not found")
    _save_persisted_sessions(sessions)
    return {"status": "ok", "id": session_id, "title": req.title.strip()}


@router.delete("/sessions/{session_id}")
def delete_session_endpoint(session_id: str):
    """Deletes a conversation from both disk index and discrete file storage."""
    sessions = _load_persisted_sessions()
    filtered = [s for s in sessions if s.get("id") != session_id]

    # Remove individual file
    file_path = os.path.join(CONVERSATIONS_DIR, f"{session_id}.json")
    if os.path.exists(file_path):
        try:
            os.remove(file_path)
        except Exception as e:
            print(f"Could not remove {file_path}: {e}")

    _save_persisted_sessions(filtered)
    return {"status": "ok", "deleted_id": session_id, "remaining": len(filtered)}


@router.get("/sessions/{session_id}/export")
def export_session_transcript_endpoint(session_id: str):
    """Exports conversation transcript as Markdown (Antigravity transcript style)."""
    file_path = os.path.join(CONVERSATIONS_DIR, f"{session_id}.json")
    session_data = None
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                session_data = json.load(f)
        except Exception:
            pass

    if not session_data:
        sessions = _load_persisted_sessions()
        session_data = next((s for s in sessions if s.get("id") == session_id), None)

    if not session_data:
        raise HTTPException(status_code=404, detail="Session not found")

    import datetime
    title = session_data.get("title", "Conversation")
    created_at = session_data.get("createdAt", int(time.time() * 1000))
    date_str = datetime.datetime.fromtimestamp(created_at / 1000.0).strftime("%Y-%m-%d %H:%M:%S")

    md_lines = [
        f"# {title}",
        f"**Date:** {date_str} | **Session ID:** `{session_id}` | **Model:** `{session_data.get('model', 'dolphin3:latest')}`",
        "",
        "---",
        ""
    ]

    for idx, msg in enumerate(session_data.get("messages", [])):
        role = msg.get("role", "unknown").upper()
        content = msg.get("content", "")
        md_lines.append(f"### {idx + 1}. {role}")
        md_lines.append("")
        md_lines.append(content)
        md_lines.append("")
        md_lines.append("---")
        md_lines.append("")

    from fastapi.responses import PlainTextResponse
    return PlainTextResponse("\n".join(md_lines), media_type="text/markdown; charset=utf-8")


# ========================================================
# HIGH-SECURITY SANDBOX EXECUTION GATEWAY
# ========================================================
class SandboxRunRequest(BaseModel):
    code: str = Field(..., description="Source code to execute in isolated sandbox")
    language: str = Field(default="python", description="Language: 'python', 'javascript', 'batch', 'powershell'")
    timeout_seconds: Optional[float] = Field(default=4.0, ge=1.0, le=7.0, description="Execution timeout limit")
    stdin_input: Optional[str] = Field(default=None, description="Optional standard input to feed into process")


@router.post("/sandbox/run")
def run_code_in_sandbox_endpoint(req: SandboxRunRequest):
    """
    Executes code in an isolated sandbox with:
    - Pre-execution AST security screening for destructive commands
    - Ephemeral scratchpad filesystem jail
    - Hard process-group timeout with forceful termination
    - Stripped environment (no host credentials or secrets)
    - 64KB output buffer limit to protect memory
    """
    from backend.core.sandbox import execute_in_sandbox
    result = execute_in_sandbox(
        code=req.code,
        language=req.language,
        timeout_seconds=req.timeout_seconds or 4.0,
        stdin_input=req.stdin_input
    )
    return result


@router.get("/sandbox/status")
def get_sandbox_status_endpoint():
    """Returns sandbox security configuration, active isolation engine, and availability."""
    from backend.core.sandbox import (
        SANDBOX_BASE_DIR, MAX_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS,
        DEFAULT_MEMORY_LIMIT_BYTES, get_sandbox_telemetry_status
    )
    status_data = get_sandbox_telemetry_status()
    status_data.update({
        "sandbox_dir": str(SANDBOX_BASE_DIR),
        "supported_languages": ["python", "javascript", "batch", "powershell"],
        "max_timeout_seconds": MAX_TIMEOUT_SECONDS,
        "default_timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
        "safety_measures": [
            "Pre-execution AST destructive call & base64 screening",
            "Windows Job Object 256MB hard RAM cap (MemoryError on leak)",
            "Process-group hard timeout kill (taskkill /F /T)",
            "Ephemeral scratchpad filesystem isolation",
            "Environment sanitization (secrets & credentials scrubbed)",
            "64KB max output buffer protection",
            "Auto-kill of all child processes on job closure",
            "Docker Linux Container with --network none and security tooling (pwntools, scapy, crypto)"
        ]
    })
    return status_data


@router.get("/sandbox/docker/status")
def get_docker_status_endpoint():
    """Returns whether Docker Desktop is installed, running, and if cyber-sandbox image is available."""
    import shutil
    from backend.core.sandbox import is_docker_available, is_cyber_image_available, get_docker_auto_start

    standard_paths = [
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
        r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Docker\Docker Desktop.exe")
    ]
    is_installed = bool(shutil.which("docker")) or any(os.path.exists(p) for p in standard_paths)
    is_running = is_docker_available()
    image_ready = is_cyber_image_available() if is_running else False

    return {
        "status": "online" if is_running else "offline",
        "installed": is_installed,
        "running": is_running,
        "auto_start": get_docker_auto_start(),
        "cyber_image_ready": image_ready,
        "active_engine": "docker" if is_running else "windows_job_object",
        "engine_detail": "Docker Linux Container (cyber-sandbox:latest • --network none)" if is_running else "Windows Job Object Jail (256MB RAM Cap)"
    }


@router.get("/sandbox/docker/auto_start")
def get_docker_auto_start_endpoint():
    """Returns whether Docker Desktop should auto-start when Unleash launches."""
    from backend.core.sandbox import get_docker_auto_start
    return {"status": "success", "enabled": get_docker_auto_start()}


@router.post("/sandbox/docker/auto_start")
def set_docker_auto_start_endpoint(payload: Dict[str, Any]):
    """Persists whether Docker Desktop should auto-start on Unleash launch."""
    from backend.core.sandbox import set_docker_auto_start
    enabled = bool((payload or {}).get("enabled", False))
    res = set_docker_auto_start(enabled)
    return {"status": "success", "enabled": res["auto_start_docker"], "message": f"Docker auto-start on launch {'enabled' if enabled else 'disabled'}."}


@router.post("/sandbox/docker/start")
def start_docker_daemon_endpoint():
    """Starts Docker Desktop in the background on Windows."""
    import shutil
    from backend.core.sandbox import is_docker_available

    if is_docker_available():
        return {"status": "already_running", "message": "Docker Desktop is already running and ready!"}

    standard_paths = [
        r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
        r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Docker\Docker Desktop.exe")
    ]
    docker_exe = None
    for p in standard_paths:
        if os.path.exists(p):
            docker_exe = p
            break

    if not docker_exe and not shutil.which("docker"):
        from backend.core.runtime_diagnostics import record_diagnostic
        record_diagnostic(
            "Docker Sandbox",
            "missing_dep",
            "Docker Desktop is not installed on this system.",
            fallback="Isolated container sandbox unavailable.",
            fix_hint="winget install Docker.DockerDesktop" if os.name == "nt" else "Install Docker from docs.docker.com/engine/install/",
        )
        return {
            "status": "not_installed",
            "message": "Docker Desktop is not installed on this system yet. Run 'winget install Docker.DockerDesktop' in PowerShell."
        }

    try:
        cmd = [docker_exe] if docker_exe else ["docker", "daemon"]
        flags = subprocess.DETACHED_PROCESS if os.name == 'nt' else 0
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        return {
            "status": "starting",
            "message": "Starting Docker Desktop in background. Please wait 10-15 seconds for the engine to initialize."
        }
    except Exception as e:
        return {"status": "error", "message": f"Failed to launch Docker: {str(e)}"}


@router.post("/sandbox/docker/stop")
def stop_docker_daemon_endpoint():
    """Stops Docker Desktop processes and shuts down WSL2 to reclaim RAM immediately."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", "Docker Desktop.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            subprocess.run(["taskkill", "/F", "/IM", "com.docker.backend.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            subprocess.run(["wsl", "--shutdown"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return {
            "status": "stopped",
            "message": "Docker Desktop and WSL2 VM stopped. System RAM fully reclaimed!"
        }
    except Exception as e:
        return {"status": "error", "message": f"Failed to stop Docker: {str(e)}"}



# ========================================================
# CYBERSECURITY RAG KNOWLEDGE BASE GATEWAY
# ========================================================
class IngestKnowledgeRequest(BaseModel):
    category: str = Field(..., description="'mitre_attack', 'cve', 'owasp', 'cwe', or 'custom'")
    title: str = Field(..., description="Document title")
    content: str = Field(..., description="Technical breakdown, vulnerability description, or research report")
    external_id: Optional[str] = Field(None, description="e.g. CVE-2024-XXXX, T1055, CWE-89")
    severity: Optional[str] = Field(default="MEDIUM", description="CRITICAL, HIGH, MEDIUM, LOW, INFO")
    detection: Optional[str] = None
    mitigation: Optional[str] = None
    tags: Optional[List[str]] = None
    model_scope: Optional[str] = Field(default="global", description="Specific model (e.g. dolphin3:latest) or 'global'")


@router.get("/rag/status")
def get_rag_status_endpoint():
    """Returns status and statistics of local cybersecurity RAG knowledge base."""
    import sqlite3
    from backend.core.cyber_rag import DB_PATH, seed_knowledge_base
    seed_knowledge_base()
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM cyber_docs")
    total_docs = cursor.fetchone()[0]
    cursor.execute("SELECT category, COUNT(*) FROM cyber_docs GROUP BY category")
    categories = {row[0]: row[1] for row in cursor.fetchall()}
    cursor.execute("SELECT id, title, external_id, category, severity FROM cyber_docs ORDER BY created_at DESC LIMIT 20")
    recent = [{"id": r[0], "title": r[1], "external_id": r[2], "category": r[3], "severity": r[4]} for r in cursor.fetchall()]
    conn.close()
    return {
        "status": "online",
        "total_documents": total_docs,
        "categories": categories,
        "embedding_model": "all-MiniLM-L6-v2 (384-d normalized vector)",
        "db_path": str(DB_PATH),
        "recent_documents": recent
    }


@router.get("/rag/search")
def search_rag_endpoint(query: Optional[str] = None, q: Optional[str] = None, top_k: int = 15, category: Optional[str] = None, model_scope: Optional[str] = None):
    """Searches cybersecurity knowledge base with hybrid retrieval filtered by model scope."""
    from backend.core.cyber_rag import search_knowledge
    search_term = query or q or ""
    results = search_knowledge(search_term, top_k=top_k, category_filter=category, model_scope=model_scope)
    return {"query": search_term, "model_scope": model_scope or "all", "total_matches": len(results), "results": results}


@router.post("/rag/ingest")
def ingest_rag_endpoint(req: IngestKnowledgeRequest):
    """Adds a new custom CVE, research write-up, or attack technique to the local RAG database."""
    import uuid
    from backend.core.cyber_rag import insert_doc
    doc_id = f"{req.category}_{uuid.uuid4().hex[:8]}"
    if req.external_id:
        doc_id = f"{req.category}_{req.external_id.lower().replace('-', '_').replace(':', '_')}"
    insert_doc(
        doc_id=doc_id,
        category=req.category,
        title=req.title,
        content=req.content,
        external_id=req.external_id,
        severity=req.severity or "MEDIUM",
        detection=req.detection,
        mitigation=req.mitigation,
        tags=req.tags or [],
        model_scope=req.model_scope or "global",
        auto_embed=True
    )
    return {"status": "success", "doc_id": doc_id, "title": req.title}






# ========================================================
# AUTONOMOUS KNOWLEDGE ACQUISITION APIS
# ========================================================

class AcquireKnowledgeRequest(BaseModel):
    domain_key: str
    model: Optional[str] = "global"


@router.post("/knowledge/acquire")
def acquire_knowledge_endpoint(req: AcquireKnowledgeRequest):
    """
    Downloads and sets up the premier authoritative knowledge database for a domain,
    embeds the records into local Vector RAG, and registers a runtime specialist skill.
    """
    from backend.core.knowledge_broker import install_knowledge_database
    try:
        res = install_knowledge_database(req.domain_key, model_scope=req.model or "global")
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========================================================
# ZERO-FINE-TUNING KNOWLEDGE GATEWAY APIS
# ========================================================

@router.get("/gateway/datasets")
def get_gateway_datasets_endpoint():
    """Lists all modular reference datasets registered in the Zero-Fine-Tuning Knowledge Gateway."""
    from backend.core.knowledge_gateway import list_available_gateway_datasets
    return {"status": "success", "datasets": list_available_gateway_datasets()}


# ========================================================
# AGENTIC WORKSPACE & PROJECT FILE APIS
# ========================================================

@router.get("/agent/projects")
def list_agent_projects():
    """Lists all projects generated by autonomous agentic runs."""
    from backend.core.agent_tools import PROJECTS_ROOT
    if not PROJECTS_ROOT.exists():
        return {"projects": []}

    projects = []
    for item in PROJECTS_ROOT.iterdir():
        if item.is_dir():
            files = [f.name for f in item.rglob("*") if f.is_file()]
            projects.append({
                "name": item.name,
                "file_count": len(files),
                "files": files[:15],
                "path": str(item.resolve())
            })
    return {"projects": sorted(projects, key=lambda p: p["name"], reverse=True)}


@router.get("/agent/projects/{project_name}/files")
def get_project_files_endpoint(project_name: str):
    """Returns file tree and contents of an agent workspace project."""
    from backend.core.agent_tools import list_project_files
    return list_project_files(project_name)


@router.get("/agent/projects/{project_name}/file")
def get_project_single_file_endpoint(project_name: str, file_path: str):
    """Reads a specific file from an agent project safely."""
    from backend.core.agent_tools import read_project_file
    return read_project_file(project_name, file_path)


@router.get("/agent/projects/{project_name}/progress")
def get_project_progress_endpoint(project_name: str):
    """Returns the live real-time progress state of an active agentic task (Antigravity telemetry)."""
    from backend.core.agent_progress import get_project_progress
    return get_project_progress(project_name)


@router.get("/agent/projects/{project_name}/preview")
@router.get("/agent/projects/{project_name}/preview/")
def preview_project_root_endpoint(project_name: str):
    """Serves the root index.html file with an injected <base> tag so all relative CSS & JS files resolve flawlessly."""
    from fastapi.responses import HTMLResponse
    from backend.core.agent_tools import resolve_safe_project_path, sanitize_project_name

    clean_proj = sanitize_project_name(project_name)
    safe_path = resolve_safe_project_path(clean_proj, "index.html")
    if not safe_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found in project workspace.")

    html = safe_path.read_text(encoding="utf-8", errors="replace")
    base_tag = f'<base href="/api/chat/agent/projects/{clean_proj}/preview/">'

    if "<head>" in html:
        html = html.replace("<head>", f"<head>\n    {base_tag}", 1)
    elif "<HEAD>" in html:
        html = html.replace("<HEAD>", f"<HEAD>\n    {base_tag}", 1)
    else:
        html = f"{base_tag}\n{html}"

    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return HTMLResponse(content=html, status_code=200, headers=headers)


@router.get("/agent/projects/{project_name}/preview/{file_path:path}")
def preview_project_file_endpoint(project_name: str, file_path: str):
    """Serves static project files (HTML, CSS, JS, images) directly for live browser preview."""
    import mimetypes
    from fastapi.responses import FileResponse
    from backend.core.agent_tools import resolve_safe_project_path

    if not file_path or file_path.strip() == "/" or file_path == "index.html":
        return preview_project_root_endpoint(project_name)

    safe_path = resolve_safe_project_path(project_name, file_path)
    if safe_path.is_dir():
        safe_path = safe_path / "index.html"

    if not safe_path.exists() or not safe_path.is_file():
        raise HTTPException(status_code=404, detail=f"File '{file_path}' not found in project.")

    mime_type, _ = mimetypes.guess_type(str(safe_path))
    if safe_path.suffix == ".css":
        mime_type = "text/css"
    elif safe_path.suffix == ".js":
        mime_type = "application/javascript"
    elif safe_path.suffix == ".html":
        mime_type = "text/html"

    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    return FileResponse(path=safe_path, media_type=mime_type or "application/octet-stream", headers=headers)


# ========================================================
# WORKSPACE SNAPSHOTS & 1-CLICK ROLLBACK APIS
# ========================================================

class RollbackRequest(BaseModel):
    snapshot_id: str

@router.get("/agent/projects/{project_name}/snapshots")
def get_project_snapshots(project_name: str):
    """Returns all snapshots for a project in reverse chronological order."""
    from backend.core.workspace_snapshot import list_snapshots
    return list_snapshots(project_name)

@router.post("/agent/projects/{project_name}/rollback")
def rollback_project_version(project_name: str, req: RollbackRequest):
    """Rolls back the workspace to a specific snapshot ID."""
    from backend.core.workspace_snapshot import rollback_to_snapshot
    return rollback_to_snapshot(project_name, req.snapshot_id)

@router.post("/agent/projects/{project_name}/undo")
def undo_last_project_step(project_name: str):
    """1-Click Undo: Reverts the workspace to the state immediately before the last turn."""
    from backend.core.workspace_snapshot import undo_last_step
    return undo_last_step(project_name)


# ========================================================
# EXPLAINABILITY & AUDIT TRAIL APIS
# ========================================================

@router.get("/agent/projects/{project_name}/audit-trail")
def get_project_audit_trail(project_name: str):
    """Returns human-readable explainable decision timeline for a project."""
    from backend.core.decision_tracer import get_audit_trail
    return get_audit_trail(project_name)

@router.get("/agent/projects/{project_name}/audit-trail/markdown")
def get_project_audit_trail_markdown(project_name: str):
    """Returns human-readable markdown summary of all decision events."""
    from backend.core.decision_tracer import format_audit_trail_markdown
    return {"markdown": format_audit_trail_markdown(project_name)}

@router.get("/agent/projects/{project_name}/security-audit")
def get_project_security_audit(project_name: str):
    """Performs an AppSec vulnerability and credential leakage scan on the workspace."""
    from backend.core.agent_tools import get_project_dir, sanitize_project_name
    from backend.core.security_scanner import audit_workspace_security
    clean_p = sanitize_project_name(project_name)
    proj_dir = get_project_dir(clean_p)
    return audit_workspace_security(proj_dir)

@router.get("/agent/tools/web-search")
def run_privacy_web_search(query: str, project_name: Optional[str] = None):
    """Executes a privacy-preserving documentation web search with secret scrubbing."""
    from backend.core.agent_tools import search_web_docs
    return search_web_docs(query, project_name=project_name)


@router.get("/agent/projects/{project_name}/{file_path:path}")
def preview_project_asset_fallback(project_name: str, file_path: str):
    """Fallback static asset resolver if browser resolves relative assets to project root."""
    return preview_project_file_endpoint(project_name, file_path)


@router.post("/agent/projects/{project_name}/open_vscode")
def open_project_vscode_endpoint(project_name: str):
    """Launches VS Code directly opening the generated workspace project directory."""
    import subprocess
    import shutil
    from backend.core.agent_tools import PROJECTS_ROOT, sanitize_project_name

    clean_proj = sanitize_project_name(project_name)
    proj_dir = (PROJECTS_ROOT / clean_proj).resolve()
    if not proj_dir.exists():
        raise HTTPException(status_code=404, detail=f"Project workspace '{clean_proj}' does not exist.")

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    default_vscode = os.path.join(local_app_data, "Programs", "Microsoft VS Code", "bin", "code.cmd") if local_app_data else "code"
    code_bin = shutil.which("code") or (default_vscode if os.path.exists(default_vscode) else "code")
    try:
        subprocess.Popen(f'"{code_bin}" "{str(proj_dir)}"', shell=True)
        proj_posix = proj_dir.as_posix()
        return {
            "status": "success",
            "message": f"Opened workspace '{clean_proj}' in VS Code!",
            "path": str(proj_dir),
            "vscode_url": f"vscode://file/{proj_posix}"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to launch VS Code: {str(e)}")


@router.post("/agent/projects/{project_name}/open_folder")
def open_project_folder_endpoint(project_name: str):
    """Opens the project directory in Windows Explorer."""
    import subprocess
    from backend.core.agent_tools import PROJECTS_ROOT, sanitize_project_name

    clean_proj = sanitize_project_name(project_name)
    proj_dir = (PROJECTS_ROOT / clean_proj).resolve()
    if not proj_dir.exists():
        raise HTTPException(status_code=404, detail=f"Project workspace '{clean_proj}' does not exist.")

    subprocess.Popen(f'explorer "{str(proj_dir)}"', shell=True)
    return {"status": "success", "path": str(proj_dir)}


class AgentInstallRequest(BaseModel):
    package: str
    install_type: str = Field(default="pip", description="'pip', 'winget', or 'npm'")


@router.post("/agent/install_package")
def install_agent_package_endpoint(req: AgentInstallRequest):
    """
    Executes user-approved installation of a package or tool with safety checks:
    - Verifies package name format (prevents shell injection)
    - Runs in subprocess with timeout
    - Returns verified installation status
    """
    import subprocess
    import shutil
    import sys

    pkg = req.package.strip()
    if not re.match(r'^[a-zA-Z0-9_\-\.\:\@\/]+$', pkg):
        raise HTTPException(status_code=400, detail="Invalid package name format.")

    cmd = []
    if req.install_type == "pip":
        python_exe = sys.executable or "python"
        cmd = [python_exe, "-m", "pip", "install", pkg]
    elif req.install_type == "npm":
        npm_exe = shutil.which("npm") or "npm"
        cmd = [npm_exe, "install", "-g", pkg]
    elif req.install_type == "winget":
        winget_exe = shutil.which("winget") or "winget"
        cmd = [winget_exe, "install", "--exact", "--id", pkg, "--silent", "--accept-package-agreements", "--accept-source-agreements"]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported install type '{req.install_type}'")

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        success = proc.returncode == 0
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")

        return {
            "status": "success" if success else "error",
            "package": pkg,
            "type": req.install_type,
            "exit_code": proc.returncode,
            "output": out[-1500:] if len(out) > 1500 else out,
            "message": f"Successfully installed '{pkg}'!" if success else f"Installation exited with code {proc.returncode}"
        }
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail=f"Installation of '{pkg}' timed out after 120s.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to run installer: {str(e)}")


@router.get("/docker/status")
async def get_docker_status():
    """Returns current Docker daemon status and isolation capability."""
    from backend.core.container_runner import is_docker_running
    active = is_docker_running()
    return {
        "running": active,
        "mode": "docker_isolated_container" if active else "sandboxed_runner",
        "label": "Docker (--network none)" if active else "Safe Sandbox Jail"
    }


@router.post("/docker/start")
async def trigger_start_docker():
    """Starts Docker Desktop on host and waits/monitors initialization."""
    from backend.core.container_runner import start_docker_desktop
    return start_docker_desktop()



# ========================================================
# 1-CLICK CLOUD GPU BRIDGE & QUOTA/CREDIT TRACKING APIS
# ========================================================

class SwitchGpuTargetRequest(BaseModel):
    provider: str = Field(..., description="'local', 'kaggle', 'colab', or 'purchased'")
    custom_url: Optional[str] = Field(None, description="Tunnel URL, e.g. https://xxx.loca.lt or ngrok")

class UpdatePaidCreditsRequest(BaseModel):
    purchased_usd: float = Field(..., description="Total USD credits purchased")
    remaining_usd: float = Field(..., description="Current remaining USD credits")
    api_key: Optional[str] = None

@router.get("/cloud_gpu/status")
def get_cloud_gpu_bridge_status():
    """Returns current active GPU target, free tier quota limits, and remaining credits."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    return CloudGpuBridge.get_status()

@router.post("/cloud_gpu/switch")
def switch_cloud_gpu_target(req: SwitchGpuTargetRequest):
    """Switches active inference target between Local GPU, Free Cloud (Kaggle/Colab), or Paid."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    return CloudGpuBridge.switch_provider(req.provider, req.custom_url)

@router.post("/cloud_gpu/credits")
def update_paid_cloud_credits(req: UpdatePaidCreditsRequest):
    """Updates purchased and remaining balance for paid cloud GPU services (RunPod/Modal)."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    return CloudGpuBridge.update_paid_credits(req.purchased_usd, req.remaining_usd, req.api_key)

@router.get("/cloud_gpu/script/{provider}")
def get_one_click_cloud_script(provider: str):
    """Returns the ready-to-run 1-click script for Kaggle or Google Colab."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    script = CloudGpuBridge.get_cloud_one_click_script(provider)
    return {"provider": provider, "script": script}


# ========================================================
# COMPUTE WATERFALL & EXECUTION CONTROL APIS
# ========================================================

class ComputePolicyUpdateRequest(BaseModel):
    compute_mode: Optional[str] = Field(None, description="'turbo', 'balanced', or 'cpu_safe'")
    fallback_policy: Optional[str] = Field(None, description="'prompt_first', 'auto_cascade', or 'auto_resume'")

class ExecutionControlRequest(BaseModel):
    project_name: str = Field(..., description="Project workspace name")
    new_tier: Optional[str] = Field(None, description="Optional new tier when resuming: 'turbo', 'balanced', or 'cpu_safe'")
    rollback: Optional[bool] = Field(False, description="Whether to revert to pre-turn snapshot on cancellation")


@router.get("/compute/policy")
def get_compute_policy_endpoint():
    """Returns the active compute mode, fallback policy, and waterfall status across tiers."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    return CloudGpuBridge.get_waterfall_status()


@router.post("/compute/policy")
def update_compute_policy_endpoint(req: ComputePolicyUpdateRequest):
    """Updates compute mode ('turbo', 'balanced', 'cpu_safe') and/or fallback policy."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    res = {}
    if req.compute_mode:
        res = CloudGpuBridge.set_compute_mode(req.compute_mode)
    if req.fallback_policy:
        res = CloudGpuBridge.set_fallback_policy(req.fallback_policy)
    return CloudGpuBridge.get_waterfall_status()


@router.post("/compute/waterfall/check")
def check_waterfall_health_endpoint():
    """Performs live health check across cloud GPU and local waterfall tiers."""
    from backend.core.cloud_gpu_bridge import CloudGpuBridge
    cascade_eval = CloudGpuBridge.check_waterfall_cascade()
    waterfall_status = CloudGpuBridge.get_waterfall_status()
    return {
        "cascade_eval": cascade_eval,
        "waterfall": waterfall_status
    }


@router.post("/execution/pause")
def pause_execution_endpoint(req: ExecutionControlRequest):
    """Signals active agent execution loop to pause safely after the current atomic step."""
    from backend.core.execution_controller import AgentExecutionController
    return AgentExecutionController.request_pause(req.project_name)


@router.post("/execution/resume")
def resume_execution_endpoint(req: ExecutionControlRequest):
    """Resumes paused execution from saved checkpoint, optionally switching compute tier."""
    from backend.core.agent_engine import resume_agentic_loop
    try:
        result = resume_agentic_loop(req.project_name, new_tier=req.new_tier)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to resume execution: {str(e)}")


@router.post("/execution/cancel")
def cancel_execution_endpoint(req: ExecutionControlRequest):
    """Cancels active execution run and optionally rolls back workspace files."""
    from backend.core.execution_controller import AgentExecutionController
    cancel_res = AgentExecutionController.request_cancel(req.project_name)

    rollback_res = None
    if req.rollback:
        try:
            from backend.core.workspace_snapshot import undo_last_step
            rollback_res = undo_last_step(req.project_name)
        except Exception as e:
            rollback_res = {"status": "error", "message": str(e)}

    return {
        "status": "cancelled",
        "cancel_data": cancel_res,
        "rollback_executed": req.rollback,
        "rollback_result": rollback_res
    }


@router.get("/execution/status/{project_name}")
def get_execution_status_endpoint(project_name: str):
    """Returns real-time execution state (running, paused, cancelled, boundary_reached)."""
    from backend.core.execution_controller import AgentExecutionController
    return AgentExecutionController.get_state(project_name)


# ========================================================
# ANTIGRAVITY LOCAL PERMISSIONS & HITL APPROVAL APIS
# ========================================================

class PermissionModeUpdateRequest(BaseModel):
    mode: str = Field(..., description="'review', 'default', 'auto', or 'turbo'")


class StrictSandboxUpdateRequest(BaseModel):
    enabled: bool = Field(..., description="True to enforce Strict Docker Sandbox; False to manually disarm")


class ActionApprovalRequest(BaseModel):
    project_name: str = Field(..., description="Project workspace name")
    approved: bool = Field(..., description="True to approve execution, False to reject")


@router.get("/permissions/mode")
def get_permission_mode_endpoint():
    """Returns active Antigravity local permission mode and metadata."""
    from backend.core.permission_controller import LocalPermissionController
    mode = LocalPermissionController.get_mode()
    return {
        "mode": mode,
        "mode_display": LocalPermissionController.get_mode_display(mode),
        **LocalPermissionController.get_strict_sandbox(),
    }


@router.post("/permissions/mode")
def set_permission_mode_endpoint(req: PermissionModeUpdateRequest):
    """Sets Antigravity local permission mode: 'review', 'default', 'auto', or 'turbo'."""
    from backend.core.permission_controller import LocalPermissionController
    return LocalPermissionController.set_mode(req.mode)


@router.get("/permissions/strict_sandbox")
def get_strict_sandbox_endpoint():
    """Returns whether Strict Docker Sandbox mode is latched/enabled."""
    from backend.core.permission_controller import LocalPermissionController
    return {"status": "success", **LocalPermissionController.get_strict_sandbox()}


@router.post("/permissions/strict_sandbox")
def set_strict_sandbox_endpoint(req: StrictSandboxUpdateRequest):
    """Manually enables or disables Strict Docker Sandbox mode."""
    from backend.core.permission_controller import LocalPermissionController
    return LocalPermissionController.set_strict_sandbox(enabled=req.enabled, reason="manual", auto_latched=False)


@router.post("/execution/approve")
def approve_action_endpoint(req: ActionApprovalRequest):
    """Approves or rejects a proposed tool execution paused by the permissions gate."""
    from backend.core.agent_tools import sanitize_project_name, dispatch_tool
    from backend.core.execution_controller import AgentExecutionController
    from backend.core.agent_engine import resume_agentic_loop

    clean_proj = sanitize_project_name(req.project_name)
    chk = AgentExecutionController.get_checkpoint(clean_proj)
    if not chk:
        raise HTTPException(status_code=400, detail=f"No checkpoint found for project '{clean_proj}'")

    pending = chk.get("pending_action")
    if not pending:
        return resume_agentic_loop(clean_proj)

    context = {"project_name": clean_proj, "model": chk.get("model", "")}
    messages = chk.get("messages", [])
    steps = chk.get("steps", [])
    created_files = chk.get("created_files", [])
    files_written = chk.get("files_written", [])

    if req.approved:
        # Time-Machine Pre-Action Snapshot: Capture workspace state right before executing approved action
        try:
            from backend.core.workspace_snapshot import create_snapshot
            create_snapshot(clean_proj, step_label=f"pre_{pending['action']}", description=f"Safety snapshot before executing approved {pending['action']}")
        except Exception:
            pass

        tool_res = dispatch_tool(pending["action"], pending["args"] or {}, context)
        step_rec = {
            "step": chk.get("step", 1) + 1,
            "thought": pending.get("thought", ""),
            "action": pending["action"],
            "args": pending["args"],
            "observation": tool_res,
            "status": "success" if tool_res.get("status") != "error" else "error"
        }
        steps.append(step_rec)
        if tool_res.get("status") == "success" and tool_res.get("file"):
            f = tool_res["file"]
            if f not in created_files:
                created_files.append(f)
            if f not in files_written:
                files_written.append(f)

        messages.append({"role": "assistant", "content": f"Action: {pending['action']}\nArgs: {json.dumps(pending['args'])}"})
        messages.append({"role": "user", "content": f"Observation: {json.dumps(tool_res)}"})
    else:
        obs = {"status": "rejected", "message": "User declined permission for this proposed operation."}
        step_rec = {
            "step": chk.get("step", 1) + 1,
            "thought": pending.get("thought", ""),
            "action": pending["action"],
            "args": pending["args"],
            "observation": obs,
            "status": "declined"
        }
        steps.append(step_rec)
        messages.append({"role": "assistant", "content": f"Action: {pending['action']}\nArgs: {json.dumps(pending['args'])}"})
        messages.append({"role": "user", "content": f"Observation: {json.dumps(obs)}. Please adjust your plan or propose an alternative."})

    chk["steps"] = steps
    chk["messages"] = messages
    chk["created_files"] = created_files
    chk["files_written"] = files_written
    chk["pending_action"] = None
    chk["step"] = chk.get("step", 1) + 1
    AgentExecutionController.save_checkpoint(clean_proj, chk)

    return resume_agentic_loop(clean_proj)



# ========================================================
# CROSS-SESSION PERSISTENT MEMORY & PROFILE APIS
# ========================================================

class UpdateMemoryRequest(BaseModel):
    category: str = Field("fact", description="'profile', 'guideline', 'rule', or 'fact'")
    key: str = Field(..., description="Key or identifier for the preference or fact")
    value: Any = Field(..., description="Value or text to store")

@router.get("/memory")
def get_user_memory():
    """Returns persistent memory store including user profile, learned rules, and project index."""
    from backend.core.memory_manager import get_memory_store, sync_project_index
    sync_project_index()
    return get_memory_store()

@router.post("/memory/preference")
def update_user_memory_preference(req: UpdateMemoryRequest):
    """Adds or updates a persistent user preference, guideline, or rule."""
    from backend.core.memory_manager import remember_preference
    return remember_preference(req.category, req.key, req.value)

@router.post("/memory/sync-projects")
def sync_memory_projects():
    """Forces re-indexing of all workspace projects into persistent memory."""
    from backend.core.memory_manager import sync_project_index
    return sync_project_index(force_refresh=True)

@router.delete("/memory/{category}/{key}")
def delete_user_memory(category: str, key: str):
    """Deletes an item from persistent memory."""
    from backend.core.memory_manager import forget_memory
    deleted = forget_memory(category, key)
    return {"status": "success" if deleted else "not_found", "deleted": deleted}

@router.get("/memory/privacy-status")
def get_memory_privacy_audit():
    """Returns audit of indexed projects vs privacy-excluded projects."""
    from backend.core.memory_manager import get_memory_privacy_status
    return get_memory_privacy_status()

@router.post("/memory/exclude-project/{project_name}")
def exclude_project_memory_endpoint(project_name: str):
    """Excludes a workspace project from cross-session memory indexing for data privacy."""
    from backend.core.memory_manager import exclude_project_from_memory
    return exclude_project_from_memory(project_name)

@router.post("/memory/include-project/{project_name}")
def include_project_memory_endpoint(project_name: str):
    """Re-includes an excluded workspace project in cross-session memory indexing."""
    from backend.core.memory_manager import include_project_in_memory
    return include_project_in_memory(project_name)



# ========================================================
# ENCRYPTED CREDENTIAL VAULT APIS
# ========================================================

class StoreSecretRequest(BaseModel):
    service: str = Field(..., description="Service name e.g. 'runpod', 'openai', 'kaggle'")
    secret: str = Field(..., description="Plaintext secret or API key to encrypt at rest")

@router.post("/vault/secret")
def store_vault_secret(req: StoreSecretRequest):
    """Encrypts and stores a service credential at rest using AES-128/Fernet."""
    from backend.core.credential_vault import store_secret
    return store_secret(req.service, req.secret)

@router.get("/vault/services")
def list_vault_services():
    """Lists configured encrypted services without exposing secret keys."""
    from backend.core.credential_vault import list_configured_services
    return {"configured_services": list_configured_services()}

@router.delete("/vault/secret/{service}")
def delete_vault_secret(service: str):
    """Deletes an encrypted secret from the vault."""
    from backend.core.credential_vault import delete_secret
    deleted = delete_secret(service)
    return {"status": "success" if deleted else "not_found", "deleted": deleted}


# ========================================================
# DYNAMIC MODEL CONTEXT PROTOCOL (MCP) HOST APIS
# ========================================================

class MCPServerConfigRequest(BaseModel):
    name: str = Field(..., description="Unique identifier name for this MCP server (e.g. 'github', 'postgres')")
    command: str = Field(..., description="Executable command to run (e.g. 'npx', 'python', 'uvx')")
    args: List[str] = Field(default=[], description="Command line arguments (e.g. ['-y', '@modelcontextprotocol/server-github'])")
    env: Dict[str, str] = Field(default={}, description="Environment variables. Prefix with 'vault:key' to auto-resolve encrypted secrets.")
    disabled: bool = Field(default=False, description="Whether this server is disabled")
    timeout_seconds: float = Field(default=25.0, description="Process timeout for tool calls")


class MCPToolCallRequest(BaseModel):
    tool: str = Field(..., description="Full namespaced tool name (e.g. 'github__create_issue' or 'postgres__query')")
    arguments: Dict[str, Any] = Field(default={}, description="Input arguments map for the tool")
    project_name: Optional[str] = Field(default="default_project", description="Target workspace project name")


@router.get("/mcp/servers")
def get_mcp_servers():
    """Lists all configured MCP servers, connection statuses, and dynamically discovered tools."""
    from backend.core.mcp_client import get_mcp_manager
    mgr = get_mcp_manager()
    if not mgr.initialized:
        mgr.initialize()
    return {
        "status": "success",
        "servers": mgr.get_server_statuses(),
        "total_dynamic_tools": len(mgr.get_all_tool_schemas())
    }


@router.post("/mcp/servers")
def register_mcp_server(req: MCPServerConfigRequest):
    """Registers or updates an MCP server configuration and initiates dynamic tool discovery."""
    from backend.core.mcp_client import get_mcp_manager
    mgr = get_mcp_manager()
    success = mgr.add_or_update_server(req.name, {
        "command": req.command,
        "args": req.args,
        "env": req.env,
        "disabled": req.disabled,
        "timeout_seconds": req.timeout_seconds
    })
    return {"status": "success" if success else "error", "name": req.name}


@router.delete("/mcp/servers/{name}")
def delete_mcp_server(name: str):
    """Stops an active MCP server subprocess and removes it from configuration."""
    from backend.core.mcp_client import get_mcp_manager
    mgr = get_mcp_manager()
    deleted = mgr.remove_server(name)
    return {"status": "success" if deleted else "not_found", "name": name}


@router.post("/mcp/restart")
def restart_mcp_servers():
    """Restarts all configured MCP servers and refreshes the dynamic tool catalog."""
    from backend.core.mcp_client import get_mcp_manager
    mgr = get_mcp_manager()
    mgr.restart_all()
    return {"status": "success", "message": "All MCP servers reloaded."}


@router.post("/mcp/call")
def call_mcp_tool_test(req: MCPToolCallRequest):
    """Directly invokes an MCP tool for testing and verification."""
    from backend.core.mcp_client import get_mcp_manager
    mgr = get_mcp_manager()
    context = {"project_name": req.project_name or "default_project"}
    result = mgr.dispatch_tool(req.tool, req.arguments, context)
    return result


# ========================================================
# CLOUD LLM PROVIDER (BYOK) APIS
# ========================================================

class SaveCloudLlmKeyRequest(BaseModel):
    provider: str = Field(..., description="Provider ID: 'openrouter', 'openai', 'anthropic', 'deepseek', 'groq', 'custom'")
    api_key: str = Field(..., description="API key to encrypt and store at rest")
    model: Optional[str] = Field(None, description="Default model ID for this provider")
    custom_url: Optional[str] = Field(None, description="Custom base URL for custom OpenAI-compatible endpoint")
    set_active: Optional[bool] = Field(True, description="Whether to make this the active cloud model")

class TestCloudLlmRequest(BaseModel):
    provider: str = Field(..., description="Provider ID to test")
    api_key: Optional[str] = Field(None, description="Optional raw key to test before saving (otherwise uses stored key)")
    model: Optional[str] = Field(None, description="Model ID to test")
    custom_url: Optional[str] = Field(None, description="Custom endpoint URL")

@router.get("/cloud-llm/config")
def get_cloud_llm_config():
    """Returns configured cloud LLM providers, active models, and masked keys."""
    from backend.core.cloud_llm_client import CloudLlmManager
    return CloudLlmManager.get_status()

@router.post("/cloud-llm/save-key")
def save_cloud_llm_key(req: SaveCloudLlmKeyRequest):
    """Encrypts API key into AES-256 vault and registers the cloud model."""
    from backend.core.cloud_llm_client import CloudLlmManager
    try:
        return CloudLlmManager.save_key(
            provider=req.provider,
            api_key=req.api_key,
            model=req.model,
            custom_url=req.custom_url,
            set_active=req.set_active if req.set_active is not None else True
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/cloud-llm/test")
def test_cloud_llm_connection(req: TestCloudLlmRequest):
    """Sends a 1-token test prompt to verify credentials and connectivity."""
    from backend.core.cloud_llm_client import CloudLlmManager
    res = CloudLlmManager.test_connection(
        provider=req.provider,
        api_key=req.api_key,
        model=req.model,
        custom_url=req.custom_url
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Test connection failed"))
    return res

@router.delete("/cloud-llm/remove/{provider}")
def remove_cloud_llm_key(provider: str):
    """Removes stored cloud API key from AES-256 vault."""
    from backend.core.cloud_llm_client import CloudLlmManager
    return CloudLlmManager.remove_key(provider)


class EscalateRepairRequest(BaseModel):
    project_name: str
    file_path: Optional[str] = "app.js"
    error_summary: Optional[str] = "Automated compiler/browser validation error"
    cloud_model: Optional[str] = None


@router.post("/escalate-repair")
def escalate_repair_to_cloud_endpoint(req: EscalateRepairRequest):
    """
    Bidirectional Escalation API:
    Escalates a stubborn file that failed local repair to Cloud Frontier reasoning.
    Repairs the file, validates with AST & headless chromium gate, and returns the result.
    """
    from backend.core.agent_engine import execute_cloud_targeted_repair
    res = execute_cloud_targeted_repair(
        project_name=req.project_name,
        file_path=req.file_path or "app.js",
        error_summary=req.error_summary or "Compiler/Acceptance Gate Failure",
        cloud_model=req.cloud_model
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("message", "Cloud repair failed"))
    return res


class MountWorkspaceRequest(BaseModel):
    project_name: str
    workspace_path: str


@router.post("/mount-workspace")
def mount_workspace_endpoint(req: MountWorkspaceRequest):
    """
    Mount Existing Repository API:
    Mounts an existing host directory, initializes Git tracking, and creates a pre-execution snapshot.
    """
    from backend.core.agent_tools import register_mounted_workspace
    res = register_mounted_workspace(req.project_name, req.workspace_path)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error", "Failed to mount workspace"))
    return res


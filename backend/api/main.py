from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from backend.api import llm_studio_router, chat_router, skills_router, voice_router, memory_router, daemon_router, traces_router, mobile_router, images_router, accounts_router, diagnostics_router
from backend.core.paths import FRONTEND_DIR
import os

app = FastAPI(title="Unleash-Agent API")

_raw_cors = os.getenv(
    "UNLEASH_CORS_ORIGINS",
    "http://127.0.0.1:8001,http://localhost:8001,http://127.0.0.1:8000,http://localhost:8000"
)
_allowed_origins = [o.strip() for o in _raw_cors.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def optional_api_token_auth(request: Request, call_next):
    """Enforces Bearer / X-API-Key authentication on /api/* when UNLEASH_API_TOKEN is configured."""
    expected_token = os.getenv("UNLEASH_API_TOKEN", "").strip()
    if expected_token and request.url.path.startswith("/api/"):
        auth_header = request.headers.get("Authorization", "")
        api_key = request.headers.get("X-API-Key", "")
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        if bearer != expected_token and api_key != expected_token:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized: invalid or missing API token."})
    return await call_next(request)

app.include_router(llm_studio_router.router, prefix="/api")
app.include_router(chat_router.router, prefix="/api/chat")
app.include_router(skills_router.router)
app.include_router(voice_router.router, prefix="/api/voice")
app.include_router(memory_router.router, prefix="/api/memory")
app.include_router(daemon_router.router)
app.include_router(daemon_router.dashboard_router)
app.include_router(traces_router.router)
app.include_router(mobile_router.router)
app.include_router(images_router.router)
app.include_router(accounts_router.router)
app.include_router(diagnostics_router.router)


@app.get("/mobile")
@app.get("/mobile/")
def serve_mobile_pwa():
    """Serves the self-updating Unleash Mobile PWA with no-store headers."""
    p = os.path.join(FRONTEND_DIR, "mobile", "index.html")
    return FileResponse(p, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/mobile/manifest.json")
def serve_mobile_manifest():
    p = os.path.join(FRONTEND_DIR, "mobile", "manifest.json")
    return FileResponse(p, media_type="application/manifest+json", headers={"Cache-Control": "no-store"})


@app.get("/mobile/sw.js")
def serve_mobile_sw():
    p = os.path.join(FRONTEND_DIR, "mobile", "sw.js")
    return FileResponse(p, media_type="application/javascript", headers={"Cache-Control": "no-store"})


@app.get("/api/system/telemetry")
def get_system_telemetry_top_level():
    """Returns verified real-time workstation hardware telemetry in < 1ms."""
    from backend.core.workstation_sensors import get_full_workstation_telemetry
    return get_full_workstation_telemetry()


_BACKEND_DAEMON_MUTEX = None


def _claim_daemon_leadership() -> bool:
    """Ensure background daemons (watchdog + wake word) only start in one backend process."""
    global _BACKEND_DAEMON_MUTEX
    if _BACKEND_DAEMON_MUTEX is not None:
        return True
    import os
    if os.name != "nt":
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.CreateMutexW(None, False, "Local\\UnleashBackendDaemonsMutex")
        if not handle:
            return True
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _BACKEND_DAEMON_MUTEX = handle
        return True
    except Exception:
        return True


@app.on_event("startup")
def startup_event():
    """Background startup warm-up: conditionally starts Docker if user enabled it, Ollama, and watchdog."""
    import threading
    try:
        from backend.core.sandbox import get_docker_auto_start, ensure_docker_daemon_async
        if get_docker_auto_start():
            threading.Thread(target=ensure_docker_daemon_async, daemon=True).start()
    except Exception as e:
        print(f"[Startup Warning] Docker lazy check notice: {e}")

    from backend.api.chat_router import ensure_ollama_daemon
    threading.Thread(target=ensure_ollama_daemon, daemon=True).start()

    is_primary = _claim_daemon_leadership()
    if is_primary:
        try:
            from backend.core import account_hub, event_collector, os_notification_listener
            account_hub.set_notification_hook(account_hub.emit_default_watcher_notification)
            account_hub.resume_enabled_watchers()
            event_collector.sync_collector_threads()
            os_notification_listener.sync_os_notification_listener()
        except Exception as e:
            print(f"[Startup Warning] Account hub watcher hook notice: {e}")
        from backend.core.task_daemon import start_proactive_watchdog_loop
        start_proactive_watchdog_loop(interval_sec=120)
        try:
            mobile_router.start_mobile_keep_awake_loop(interval_sec=30.0)
        except Exception as e:
            print(f"[Startup Warning] Mobile keep-awake notice: {e}")
    else:
        print("[Startup Notice] Secondary backend instance detected; skipping duplicate watchdog & wake-word daemon.")

    def _warmup_semantic_router():
        try:
            import time as _t
            _t.sleep(2.5)  # Let initial HTTP requests (GET /) serve unblocked before heavy embedding load
            from backend.core.fast_path_router import try_fast_path_os_dispatch
            try_fast_path_os_dispatch("what time is it")
        except Exception:
            pass
        try:
            from backend.core.voice_pilot import prewarm_piper_voice
            prewarm_piper_voice()
        except Exception:
            pass

    threading.Thread(target=_warmup_semantic_router, daemon=True, name="SemanticRouterWarmup").start()

    if is_primary:
        try:
            from backend.core.voice_pilot import load_voice_config
            v_cfg = load_voice_config()
            if v_cfg.get("wake_word_enabled", False):
                from backend.core.wake_word_listener import start_native_wake_word_daemon
                start_native_wake_word_daemon(in_background=True)
        except Exception as e:
            print(f"[Startup Warning] Native Wake-Word Daemon startup notice: {e}")


@app.on_event("shutdown")
def shutdown_event():
    """Ensures Ctrl+C / terminal shutdown stops Gyro Sphere, Ollama, Docker, and voice daemons."""
    try:
        mobile_router.stop_mobile_keep_awake()
    except Exception:
        pass
    try:
        from backend.api.daemon_router import cleanup_all_runtime_processes
        cleanup_all_runtime_processes()
    except Exception as e:
        print(f"[Shutdown Notice]: {e}")


@app.get("/debug/gemini")
def debug_gemini():
    from backend.core.gemini_client import _call_gemini, gemini_available
    from backend.core.config import settings
    try:
        if not gemini_available():
            return {"status": "error", "message": "gemini_available() is False. API Key missing?", "key_starts_with": str(settings.GEMINI_API_KEY)[:5]}
        
        # Test a raw call
        res = _call_gemini("Say 'hello world'")
        return {"status": "success", "response": res}
    except Exception as e:
        import traceback
        return {"status": "error", "message": str(e), "traceback": traceback.format_exc()}


# Serve frontend assets from project-relative path (works locally and on cloud hosts)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

@app.get("/")
def read_index():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))


def run_studio_cli():
    """CLI entrypoint for `unleash-studio` (pip install -e .)."""
    import uvicorn
    port = int(os.getenv("UNLEASH_PORT", "8001"))
    host = os.getenv("UNLEASH_HOST", "127.0.0.1")
    uvicorn.run("backend.api.main:app", host=host, port=port, reload=False)

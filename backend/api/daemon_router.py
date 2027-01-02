"""
FastAPI Router for Unleash Autonomous Background Daemon & Policy Governance.
Provides endpoints for asynchronous background workers and project-level security policies.
"""

import os
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from typing import Dict, Any, List, Optional

from backend.core.task_daemon import (
    spawn_daemon_task, get_task_status, list_active_tasks,
    list_all_tasks, pause_task, resume_task, cancel_task,
    get_proactive_alerts, get_watchdog_status, configure_watchdog,
    proactive_watchdog_tick
)
from backend.core.desktop_perception import get_ambient_desktop_context
from backend.core.habit_miner import synthesize_user_habits, get_current_habit_summary
from backend.core.permission_controller import LocalPermissionController

router = APIRouter(prefix="/api/daemon", tags=["Autonomous Daemon & Policy"])
dashboard_router = APIRouter(prefix="/api/dashboard", tags=["Interactive Visual Dashboards"])


@dashboard_router.get("/{dash_id}")
def get_dashboard_json_endpoint(dash_id: str) -> Dict[str, Any]:
    from backend.core.dashboard_engine import get_dashboard_spec
    spec = get_dashboard_spec(dash_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
    return {"status": "success", "dashboard": spec}


@dashboard_router.get("/view/{dash_id}", response_class=HTMLResponse)
def view_dashboard_html_endpoint(dash_id: str):
    from backend.core.dashboard_engine import get_dashboard_spec, render_dashboard_html
    spec = get_dashboard_spec(dash_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Dashboard not found.")
    return HTMLResponse(content=render_dashboard_html(spec))


def _resolve_hud_python_executable() -> str:
    """Resolves a silent windowless Windows Python executable (`pythonw.exe`) that has voice/GUI deps."""
    import sys
    import shutil
    from pathlib import Path

    exe = Path(sys.executable)
    if os.name == "nt":
        # Prefer global pythonw when current interpreter is a stripped venv lacking speech_recognition/pyaudio
        try:
            __import__("speech_recognition")
            __import__("pyaudio")
            has_voice_deps = True
        except ImportError:
            has_voice_deps = False

        if has_voice_deps:
            candidate_w = exe.with_name("pythonw.exe")
            if candidate_w.exists():
                return str(candidate_w)

        sys_pythonw = shutil.which("pythonw")
        if sys_pythonw and "windowsapps" not in sys_pythonw.lower():
            return sys_pythonw
        candidate_w = exe.with_name("pythonw.exe")
        if candidate_w.exists():
            return str(candidate_w)
    return str(exe)


def _hud_ipc_send(cmd: str) -> Optional[Dict[str, Any]]:
    """Sends a sub-millisecond loopback command to the live Gyro Sphere HUD across Window Stations."""
    import json
    import socket
    port = int(os.getenv("UNLEASH_HUD_IPC_PORT", "48001"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.08) as sock:
            sock.settimeout(0.12)
            sock.sendall((cmd.strip().upper() + "\n").encode("utf-8"))
            raw = sock.recv(512).decode("utf-8", errors="ignore").strip()
            return json.loads(raw) if raw else {"status": "ok"}
    except Exception:
        return None


@router.get("/hud/state")
def get_hud_state_endpoint() -> Dict[str, Any]:
    """Single lightweight (<1ms) state snapshot for the Floating Gyroscopic Sphere HUD."""
    duplex: Dict[str, Any] = {
        "is_listening": False,
        "is_speaking": False,
        "duplex_state": "IDLE",
        "speech_energy": 0.0,
    }
    try:
        from backend.core.wake_word_listener import get_duplex_listener_status
        duplex = get_duplex_listener_status()
    except Exception:
        try:
            from backend.core.voice_pilot import get_duplex_state
            duplex = get_duplex_state()
        except Exception:
            pass

    mic_active = bool(
        duplex.get("is_listening", False)
        or str(duplex.get("duplex_state", "IDLE")).upper() == "LISTENING"
        or duplex.get("brainstorm_active", False)
    )

    active_tasks = list_active_tasks()
    top_task = active_tasks[0] if active_tasks else None
    ipc_stat = _hud_ipc_send("STATUS")
    hud_running = bool(ipc_stat and ipc_stat.get("running"))
    if not hud_running and os.name == "nt":
        try:
            import ctypes
            hud_running = bool(ctypes.windll.user32.FindWindowW("UnleashGyroSphereHUDWindow", "Unleash Gyro Sphere HUD"))
        except Exception:
            pass
    try:
        from backend.core.meeting_watcher import get_meeting_watch_status, pop_completed_meeting_summary
        mw_stat = get_meeting_watch_status()
        pending_ms = pop_completed_meeting_summary()
    except Exception:
        mw_stat = {"active": False}
        pending_ms = None

    try:
        from backend.core.gesture_pilot import get_gesture_status
        g_stat = get_gesture_status()
    except Exception:
        g_stat = {"active": False, "gesture_state": "OFF"}

    pending_proposals_count = 0
    try:
        from backend.core.cognitive_loop import list_proposals
        pending_proposals_count = len(list_proposals(status="pending", limit=20))
    except Exception:
        pass

    return {
        "status": "success",
        "hud_running": hud_running,
        "hud_visible": bool(ipc_stat.get("visible", False)) if ipc_stat else False,
        "mic_active": mic_active,
        "is_listening": bool(duplex.get("is_listening", False)),
        "is_speaking": bool(duplex.get("is_speaking", False)),
        "duplex_state": duplex.get("duplex_state", "IDLE"),
        "speech_energy": float(duplex.get("speech_energy", 0.0) or 0.0),
        "mic_energy": float(duplex.get("mic_energy", 0.0) or 0.0),
        "brainstorm_active": bool(duplex.get("brainstorm_active", False)),
        "brainstorm_turns": int(duplex.get("brainstorm_turns", 0) or 0),
        "active_tasks_count": len(active_tasks),
        "top_task_progress": float(top_task.get("progress", 0.0)) if top_task else 0.0,
        "top_task_title": str(top_task.get("title", "")) if top_task else "",
        "meeting_watching": bool(mw_stat.get("active", False)),
        "pending_meeting_summary": pending_ms,
        "gesture_active": bool(g_stat.get("active", False)),
        "gesture_state": str(g_stat.get("gesture_state", "OFF")),
        "pending_proposals_count": pending_proposals_count,
    }


class GestureToggleRequest(BaseModel):
    active: Optional[bool] = Field(default=None, description="True to turn on, False to turn off, None to toggle")
    camera_index: Optional[int] = Field(default=None, description="Optional webcam index override")


@router.get("/gesture/status")
def get_gesture_status_endpoint() -> Dict[str, Any]:
    """Returns live hand-gesture mouse/editing control status."""
    from backend.core.gesture_pilot import get_gesture_status
    res = get_gesture_status()
    return {"status": "success", **res}


@router.post("/gesture/toggle")
def toggle_gesture_endpoint(req: Optional[GestureToggleRequest] = None) -> Dict[str, Any]:
    """Starts, stops, or toggles webcam hand-gesture OS control."""
    from backend.core.gesture_pilot import start_gesture_mode, stop_gesture_mode, toggle_gesture_mode
    if req is None or req.active is None:
        return toggle_gesture_mode()
    return start_gesture_mode(camera_index=req.camera_index) if req.active else stop_gesture_mode()


@router.post("/hud/toggle")
def toggle_desktop_hud_endpoint() -> Dict[str, Any]:
    """Toggles visibility of the live Windows Gyro Sphere if running, without duplicating windows."""
    ipc_res = _hud_ipc_send("TOGGLE")
    if ipc_res:
        return {"status": "success", "hud_running": True, "visible": bool(ipc_res.get("visible", False))}
    if os.name == "nt":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW("UnleashGyroSphereHUDWindow", "Unleash Gyro Sphere HUD")
            if hwnd:
                is_vis = bool(user32.IsWindowVisible(hwnd))
                user32.PostMessageW(hwnd, 0x8002 if is_vis else 0x8001, 0, 0)
                return {"status": "success", "hud_running": True, "visible": not is_vis}
        except Exception as e:
            return {"status": "error", "error": str(e)}
    return {"status": "success", "hud_running": False, "visible": False}


@router.post("/hud/quit")
def quit_desktop_hud_endpoint() -> Dict[str, Any]:
    """Terminates the running Windows Gyro Sphere HUD process cleanly."""
    ipc_res = _hud_ipc_send("QUIT")
    if ipc_res:
        return {"status": "success", "hud_running": False, "message": "Gyro Sphere process stopped cleanly."}
    if os.name == "nt":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW("UnleashGyroSphereHUDWindow", "Unleash Gyro Sphere HUD")
            if hwnd:
                user32.PostMessageW(hwnd, 0x8003, 0, 0)  # WM_USER_QUIT
                return {"status": "success", "hud_running": False, "message": "Gyro Sphere process stopped."}
        except Exception as e:
            return {"status": "error", "error": str(e)}
    return {"status": "success", "hud_running": False, "message": "Gyro Sphere was not running."}


def _terminate_residual_unleash_processes(include_current: bool = False) -> None:
    """Force-stops any lingering Unleash uvicorn/HUD/Ollama processes on Windows."""
    if os.name != "nt":
        return
    import subprocess
    flags = subprocess.CREATE_NO_WINDOW
    cur_pid = os.getpid()
    ps_cmd = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "($_.Name -like 'python*' -and (($_.CommandLine -like '*uvicorn*backend.api.main*') -or ($_.CommandLine -like '*unleash_desktop_hud.py*'))) "
        "-or ($_.Name -eq 'ollama.exe') "
        "} | ForEach-Object { "
        + (f"if ($_.ProcessId -ne {cur_pid}) {{ " if not include_current else "{ ")
        + "Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } "
        "}"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            check=False,
            timeout=6.0,
        )
    except Exception:
        pass


def cleanup_all_runtime_processes() -> None:
    """Stops mic listener, audio, Gyro Sphere HUD, Ollama, leftover uvicorn workers, and Docker/WSL2 cleanly."""
    import subprocess
    try:
        from backend.core.wake_word_listener import stop_native_wake_word_daemon
        stop_native_wake_word_daemon()
    except Exception:
        pass
    try:
        from backend.core.voice_pilot import stop_speaking
        stop_speaking()
    except Exception:
        pass
    try:
        from backend.core.gesture_pilot import stop_gesture_mode
        stop_gesture_mode()
    except Exception:
        pass
    try:
        quit_desktop_hud_endpoint()
    except Exception:
        pass

    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
        docker_was_active = False
        for proc_name in ("ollama.exe", "Docker Desktop.exe", "com.docker.backend.exe", "docker-agent.exe"):
            try:
                res = subprocess.run(
                    ["taskkill", "/F", "/IM", proc_name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    check=False,
                    timeout=3.0,
                )
                if res.returncode == 0 and "docker" in proc_name.lower():
                    docker_was_active = True
            except Exception:
                pass
        if docker_was_active:
            try:
                subprocess.run(
                    ["wsl", "--shutdown"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    check=False,
                    timeout=5.0,
                )
            except Exception:
                pass
        _terminate_residual_unleash_processes(include_current=False)


@router.post("/app/shutdown")
def shutdown_unleash_app_endpoint() -> Dict[str, Any]:
    """Cleanly shuts down Gyro Sphere, mic daemon, Ollama, Docker/WSL2, and all Unleash backend workers."""
    import threading

    def _delayed_shutdown():
        try:
            cleanup_all_runtime_processes()
        except Exception:
            pass
        os._exit(0)

    threading.Timer(0.15, _delayed_shutdown).start()
    return {"status": "success", "message": "Unleash Agent, Sphere, Ollama, and background workers are shutting down."}


@router.post("/hud/launch")
def launch_desktop_hud_endpoint() -> Dict[str, Any]:
    """Launches the floating Gyroscopic Sphere HUD overlay widget on Windows."""
    import subprocess
    from pathlib import Path

    if _hud_ipc_send("SHOW"):
        return {"status": "success", "hud_running": True, "message": "Existing Gyro Sphere surfaced on Windows display."}

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "unleash_desktop_hud.py"
    try:
        creation_flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
        hud_python = _resolve_hud_python_executable()
        proc = subprocess.Popen(
            [hud_python, str(script_path), "--visible"],
            creationflags=creation_flags,
        )
        return {"status": "success", "pid": proc.pid, "message": "Floating Gyroscopic Sphere launched on Windows display."}
    except Exception as e:
        return {"status": "error", "error": str(e)}


class HudStartupRequest(BaseModel):
    enabled: bool = Field(..., description="Whether to register the Floating Gyro Sphere in Windows Startup")


def _get_hud_startup_shortcut_path() -> "Path":
    from pathlib import Path
    appdata = os.getenv("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "UnleashGyroSphere.lnk"


def _set_hud_startup_enabled(enabled: bool, spawn_if_missing: bool = True) -> Dict[str, Any]:
    from pathlib import Path
    shortcut_path = _get_hud_startup_shortcut_path()
    project_root = Path(__file__).resolve().parent.parent.parent
    script_path = project_root / "backend" / "scripts" / "unleash_desktop_hud.py"

    if enabled:
        if os.name != "nt":
            return {"status": "error", "enabled": False, "error": "Windows Startup shortcuts are only supported on Windows."}
        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        hud_python = _resolve_hud_python_executable()
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortcut(str(shortcut_path))
        shortcut.TargetPath = hud_python
        shortcut.Arguments = f'"{script_path}" --hidden'
        shortcut.WorkingDirectory = str(project_root)
        shortcut.Description = "Unleash-Agent Floating Gyro Sphere (Ctrl+Shift+Space)"
        shortcut.WindowStyle = 7  # Minimized/hidden
        shortcut.Save()

        if spawn_if_missing:
            try:
                import ctypes
                import subprocess
                hwnd = ctypes.windll.user32.FindWindowW("UnleashGyroSphereHUDWindow", "Unleash Gyro Sphere HUD")
                if not hwnd:
                    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
                    subprocess.Popen([hud_python, str(script_path), "--hidden"], creationflags=flags)
            except Exception:
                pass
        return {
            "status": "success",
            "enabled": True,
            "shortcut_path": str(shortcut_path),
            "message": "Gyro Sphere armed for Windows Startup (Ctrl+Shift+Space ready).",
        }
    else:
        if shortcut_path.exists():
            shortcut_path.unlink()
        return {
            "status": "success",
            "enabled": False,
            "shortcut_path": str(shortcut_path),
            "message": "Removed Gyro Sphere from Windows Startup.",
        }


@router.get("/hud/startup")
def get_hud_startup_endpoint() -> Dict[str, Any]:
    """Checks whether the Floating Gyro Sphere is registered to start on Windows login."""
    shortcut_path = _get_hud_startup_shortcut_path()
    return {
        "status": "success",
        "enabled": shortcut_path.exists(),
        "shortcut_path": str(shortcut_path),
    }


@router.post("/hud/startup")
def set_hud_startup_endpoint(req: HudStartupRequest) -> Dict[str, Any]:
    """Enables or disables Windows Startup auto-arm for the Floating Gyro Sphere."""
    try:
        return _set_hud_startup_enabled(req.enabled)
    except Exception as e:
        return {"status": "error", "enabled": False, "error": str(e)}


@router.post("/wakeword/start")
def start_wakeword_listener_endpoint() -> Dict[str, Any]:
    """Starts the native OS-level background wake-word engine across Windows."""
    try:
        from backend.core.wake_word_listener import start_native_wake_word_daemon
        start_native_wake_word_daemon(in_background=True)
        return {"status": "success", "message": "Native OS Wake-Word daemon started. Listening for 'Hey Unleash'..."}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@router.post("/wakeword/stop")
def stop_wakeword_listener_endpoint() -> Dict[str, Any]:
    """Stops the native OS-level background wake-word engine."""
    try:
        from backend.core.wake_word_listener import stop_native_wake_word_daemon
        stop_native_wake_word_daemon()
        return {"status": "success", "message": "Native OS Wake-Word daemon stopped."}
    except Exception as e:
        return {"status": "error", "error": str(e)}


@router.get("/habits")
def get_user_habits_endpoint() -> Dict[str, Any]:
    """Returns mined user behavior habits and profile summary."""
    return synthesize_user_habits()


@router.get("/perception")
def get_desktop_perception_endpoint() -> Dict[str, Any]:
    """Returns ambient perception of the user's active desktop, dev stack, and top applications."""
    return get_ambient_desktop_context()


@router.get("/alerts")
def get_proactive_alerts_endpoint(limit: int = 10) -> Dict[str, Any]:
    """Returns recent proactive alerts issued autonomously by the watchdog."""
    alerts = get_proactive_alerts(limit=limit)
    return {"status": "success", "count": len(alerts), "alerts": alerts}


@router.get("/watchdog/status")
def get_watchdog_status_endpoint() -> Dict[str, Any]:
    """Returns real-time status of the proactive ambient watchdog daemon."""
    return get_watchdog_status()


@router.post("/watchdog/configure")
def configure_watchdog_endpoint(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Updates watchdog monitoring thresholds (RAM %, GPU temp, battery, interval)."""
    return configure_watchdog(updates)


@router.post("/watchdog/tick")
def trigger_watchdog_tick_endpoint() -> Dict[str, Any]:
    """Manually triggers an immediate proactive watchdog tick evaluation."""
    return proactive_watchdog_tick()


class SpawnTaskRequest(BaseModel):
    title: str = Field(..., description="Title or goal of the background task")
    description: Optional[str] = Field(default="", description="Detailed instructions")
    steps: Optional[List[str]] = Field(default=None, description="Optional custom step plan")
    project_name: Optional[str] = Field(default="default_project", description="Target workspace project")


class PolicyRequest(BaseModel):
    project_name: str = Field(..., description="Project name")
    policy_key: str = Field(default="require_approval", description="Policy rule key (e.g. require_approval, ask_every_time)")
    value: bool = Field(default=True, description="Boolean flag")


@router.get("/tasks")
def get_tasks_endpoint(limit: int = 25) -> Dict[str, Any]:
    """Lists all recent background daemon tasks."""
    return {"status": "success", "tasks": list_all_tasks(limit=limit)}


@router.get("/tasks/active")
def get_active_tasks_endpoint() -> Dict[str, Any]:
    """Lists currently queued, running, or paused daemon tasks."""
    actives = list_active_tasks()
    return {"status": "success", "count": len(actives), "tasks": actives}


@router.post("/tasks")
def spawn_task_endpoint(req: SpawnTaskRequest) -> Dict[str, Any]:
    """Spawns an asynchronous background daemon worker."""
    res = spawn_daemon_task(
        title=req.title,
        description=req.description or req.title,
        steps=req.steps,
        project_name=req.project_name or "default_project"
    )
    return res


@router.get("/tasks/{task_id}")
def get_task_status_endpoint(task_id: str) -> Dict[str, Any]:
    """Gets real-time telemetry and logs for a specific daemon task."""
    status = get_task_status(task_id)
    if not status:
        raise HTTPException(status_code=404, detail=f"Daemon task '{task_id}' not found.")
    return {"status": "success", "task": status}


@router.post("/tasks/{task_id}/pause")
def pause_task_endpoint(task_id: str) -> Dict[str, Any]:
    """Pauses an ongoing daemon task."""
    return pause_task(task_id)


@router.post("/tasks/{task_id}/resume")
def resume_task_endpoint(task_id: str) -> Dict[str, Any]:
    """Resumes a paused daemon task."""
    return resume_task(task_id)


@router.post("/tasks/{task_id}/cancel")
def cancel_task_endpoint(task_id: str) -> Dict[str, Any]:
    """Cancels a daemon task."""
    return cancel_task(task_id)


@router.post("/tasks/cancel_all")
def cancel_all_tasks_endpoint() -> Dict[str, Any]:
    """Cancels all active daemon tasks."""
    actives = list_active_tasks()
    for t in actives:
        cancel_task(t["task_id"])
    return {"status": "success", "cancelled_count": len(actives)}


@router.get("/policy/{project_name}")
def get_policy_endpoint(project_name: str) -> Dict[str, Any]:
    """Gets project-specific governance policies."""
    policies = LocalPermissionController.get_project_policy(project_name)
    return {"status": "success", "project_name": project_name, "policies": policies}


@router.post("/policy")
def set_policy_endpoint(req: PolicyRequest) -> Dict[str, Any]:
    """Sets a project-specific governance policy rule."""
    res = LocalPermissionController.set_project_policy(req.project_name, req.policy_key, req.value)
    return res


@router.delete("/policy/{project_name}")
def clear_policy_endpoint(project_name: str, policy_key: Optional[str] = None) -> Dict[str, Any]:
    """Clears project-specific governance policies."""
    res = LocalPermissionController.clear_project_policy(project_name, policy_key)
    return res


@router.get("/async-job/{job_id}")
def get_async_job_endpoint(job_id: str) -> Dict[str, Any]:
    """Returns live status and any auto-resumed reply for an async_resume_jobs entry."""
    from backend.core.task_daemon import check_async_jobs
    res = check_async_jobs(job_id=job_id)
    job = res.get("job") if isinstance(res, dict) else None
    if not job:
        raise HTTPException(status_code=404, detail=f"Async job '{job_id}' not found.")
    return {"status": "success", "job": job}


# ---------------------------------------------------------------------------
# Autonomous Simulation Lab Endpoints (Build -> Mock -> Simulate -> Fix -> Report)
# ---------------------------------------------------------------------------

class SimLabStartRequest(BaseModel):
    goal: str = Field(..., description="App, website, or defensive security tool to build and simulate")
    max_rounds: int = Field(default=5, ge=1, le=100)
    max_minutes: float = Field(default=15.0, ge=0.5, le=720.0)
    model: str = Field(default="unleash-qlora:latest")
    personas: Optional[List[str]] = Field(default=None)
    strict_sandbox: bool = Field(default=False)


@router.post("/sim-lab/start")
def start_sim_lab_endpoint(req: SimLabStartRequest) -> Dict[str, Any]:
    """Starts an isolated Simulation Lab run asynchronously in a background worker."""
    from backend.core.sim_lab import start_simulation_lab_async
    res = start_simulation_lab_async(
        goal=req.goal,
        max_rounds=req.max_rounds,
        max_minutes=req.max_minutes,
        model=req.model,
        personas=req.personas,
        strict_sandbox=req.strict_sandbox,
    )
    if res.get("status") == "blocked":
        raise HTTPException(status_code=403, detail=res.get("error", "Simulation goal blocked by safety policy."))
    return res


@router.get("/sim-lab/runs")
def list_sim_lab_runs_endpoint(limit: int = 20) -> Dict[str, Any]:
    """Lists recent Simulation Lab runs and their pass scores."""
    from backend.core.sim_lab import list_sim_runs
    runs = list_sim_runs(limit=limit)
    return {"status": "success", "count": len(runs), "runs": runs}


@router.get("/sim-lab/{sim_id}")
def get_sim_lab_run_endpoint(sim_id: str) -> Dict[str, Any]:
    """Gets live status, round traces, mock files, and final report for a Simulation Lab run."""
    from backend.core.sim_lab import load_sim_state
    st = load_sim_state(sim_id)
    if not st:
        raise HTTPException(status_code=404, detail=f"Simulation '{sim_id}' not found.")
    return {"status": "success", "simulation": st}


@router.post("/sim-lab/{sim_id}/cancel")
def cancel_sim_lab_run_endpoint(sim_id: str) -> Dict[str, Any]:
    """Cancels an active Simulation Lab run cleanly."""
    from backend.core.sim_lab import cancel_sim_run
    res = cancel_sim_run(sim_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "Simulation not found."))
    return res


@router.post("/sim-lab/{sim_id}/open-folder")
def open_sim_lab_folder_endpoint(sim_id: str) -> Dict[str, Any]:
    """Opens the best_checkpoint (or workspace) folder for a Simulation Lab run in the OS file explorer."""
    import subprocess
    from pathlib import Path
    from backend.core.sim_lab import load_sim_state, SIM_LAB_ROOT

    st = load_sim_state(sim_id)
    if not st:
        raise HTTPException(status_code=404, detail=f"Simulation '{sim_id}' not found.")

    best_p = Path(str(st.get("best_checkpoint_dir") or ""))
    ws_p = Path(str(st.get("workspace_dir") or ""))
    target = best_p if best_p.exists() else ws_p
    if not target.exists():
        raise HTTPException(status_code=404, detail="Simulation output folder does not exist yet.")

    # Ensure path stays inside SIM_LAB_ROOT or PROJECTS_ROOT
    resolved = target.resolve()
    sim_root_ok = resolved.is_relative_to(SIM_LAB_ROOT.resolve())
    proj_root_ok = "projects" in [part.lower() for part in resolved.parts]
    if not (sim_root_ok or proj_root_ok):
        raise HTTPException(status_code=403, detail="Refused to open path outside Simulation Lab workspace.")

    try:
        if os.name == "nt":
            os.startfile(str(resolved))
        else:
            subprocess.Popen(["xdg-open", str(resolved)])
        return {"status": "success", "path": str(resolved)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to open folder: {exc}")


# ---------------------------------------------------------------------------
# Cognitive Reflection Daemon Endpoints (Event/Idle LLM Awareness)
# ---------------------------------------------------------------------------

class CognitiveConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    min_interval_sec: Optional[float] = Field(default=None, ge=10.0, le=3600.0)
    gpu_temp_ceiling_c: Optional[float] = Field(default=None, ge=50.0, le=95.0)
    ram_ceiling_pct: Optional[float] = Field(default=None, ge=50.0, le=99.0)
    min_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    model: Optional[str] = None


class CognitiveReflectRequest(BaseModel):
    force: bool = Field(default=False)


class ProposalResolveRequest(BaseModel):
    action: str = Field(..., description="'approve' or 'dismiss'")
    note: str = Field(default="")


@router.get("/cognitive/status")
def get_cognitive_status_endpoint() -> Dict[str, Any]:
    """Returns Cognitive Reflection Daemon config, counters, and pending proposal count."""
    from backend.core.cognitive_loop import get_cognitive_config, list_proposals
    info = get_cognitive_config()
    pending = list_proposals(status="pending", limit=20)
    return {
        "status": "success",
        **info,
        "pending_proposals_count": len(pending),
    }


@router.post("/cognitive/configure")
def configure_cognitive_endpoint(req: CognitiveConfigRequest) -> Dict[str, Any]:
    """Updates Cognitive Reflection Daemon thermal/cooldown/confidence thresholds."""
    from backend.core.cognitive_loop import configure_cognitive_loop
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    cfg = configure_cognitive_loop(updates)
    return {"status": "success", "config": cfg}


@router.post("/cognitive/reflect")
def trigger_cognitive_reflect_endpoint(req: CognitiveReflectRequest) -> Dict[str, Any]:
    """Triggers a single Cognitive Reflection cycle (respecting thermal & cooldown unless force=True)."""
    from backend.core.cognitive_loop import reflect_once
    return reflect_once(force=req.force)


@router.get("/cognitive/proposals")
def list_cognitive_proposals_endpoint(status: Optional[str] = None, limit: int = 20) -> Dict[str, Any]:
    """Lists pending, approved, or dismissed proposals created by the Cognitive Reflection Daemon."""
    from backend.core.cognitive_loop import list_proposals
    props = list_proposals(status=status, limit=limit)
    return {"status": "success", "count": len(props), "proposals": props}


@router.post("/cognitive/proposals/{proposal_id}/resolve")
def resolve_cognitive_proposal_endpoint(proposal_id: str, req: ProposalResolveRequest) -> Dict[str, Any]:
    """Approves or dismisses a pending proposal (approved self_patch_proposals run sandboxed)."""
    from backend.core.cognitive_loop import resolve_proposal
    res = resolve_proposal(proposal_id=proposal_id, action=req.action, note=req.note)
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error", "Could not resolve proposal."))
    return res


@router.get("/cognitive/history")
def list_cognitive_history_endpoint(limit: int = 20) -> Dict[str, Any]:
    """Returns recent cognitive reflection decisions and reasoning traces."""
    from backend.core.cognitive_loop import get_reflection_history
    items = get_reflection_history(limit=limit)
    return {"status": "success", "count": len(items), "reflections": items}


@router.get("/cognitive/lessons")
def list_strategy_lessons_endpoint(domain: Optional[str] = None, limit: int = 12) -> Dict[str, Any]:
    """Returns learned behavioral/strategy outcomes from unleash_habits.db."""
    from backend.core.habit_miner import get_strategy_lessons
    items = get_strategy_lessons(domain=domain, limit=limit)
    return {"status": "success", "count": len(items), "lessons": items}


# ---------------------------------------------------------------------------
# Sandboxed Self-Patching Orchestrator Endpoints
# ---------------------------------------------------------------------------

class SelfPatchStartRequest(BaseModel):
    target_rel_path: str = Field(..., description="Relative repo path inside allowed backend/frontend dirs")
    issue: str = Field(..., description="Bug or improvement description")
    max_rounds: int = Field(default=3, ge=1, le=10)
    max_diff_lines: int = Field(default=120, ge=10, le=500)
    models: Optional[List[str]] = Field(default=None)


class TrajectoryRecordRequest(BaseModel):
    source: str = Field(default="user_correction")
    instruction: str = Field(..., min_length=1)
    response: str = Field(..., min_length=1)
    metadata: Optional[Dict[str, Any]] = Field(default=None)


class TrajectoryExportRequest(BaseModel):
    output_name: str = Field(default="self_improvement_sft.jsonl")


@router.post("/self-patch/start")
def start_self_patch_endpoint(req: SelfPatchStartRequest) -> Dict[str, Any]:
    """Starts a sandboxed, blast-radius-limited self-patch loop in a background thread."""
    from backend.core.self_patcher import start_self_patch_async
    res = start_self_patch_async(
        target_rel_path=req.target_rel_path,
        issue=req.issue,
        max_rounds=req.max_rounds,
        max_diff_lines=req.max_diff_lines,
        models=req.models,
    )
    if res.get("status") == "blocked":
        raise HTTPException(status_code=403, detail=res.get("error", "Self-patch target blocked."))
    return res


@router.get("/self-patch/runs")
def list_self_patch_runs_endpoint(limit: int = 20) -> Dict[str, Any]:
    """Lists recent self-patch attempts and their verification status."""
    from backend.core.self_patcher import list_self_patches
    runs = list_self_patches(limit=limit)
    return {"status": "success", "count": len(runs), "runs": runs}


@router.get("/self-patch/trajectories")
def list_trajectories_endpoint(limit: int = 50) -> Dict[str, Any]:
    """Lists harvested QLoRA trajectories (verified self-patches, passed Sim Lab runs, corrections)."""
    from backend.core.self_patcher import list_trajectories, TRAJECTORIES_PATH
    items = list_trajectories(limit=limit)
    total_count = 0
    if TRAJECTORIES_PATH.exists():
        try:
            total_count = sum(1 for ln in TRAJECTORIES_PATH.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip())
        except Exception:
            total_count = len(items)
    return {"status": "success", "count": len(items), "total_count": total_count, "trajectories": items}


@router.post("/self-patch/trajectories/record")
def record_trajectory_endpoint(req: TrajectoryRecordRequest) -> Dict[str, Any]:
    """Records a user-corrected turn or verified trajectory for Model Forge QLoRA training."""
    from backend.core.self_patcher import record_training_trajectory
    return record_training_trajectory(
        source=req.source,
        prompt_text=req.instruction,
        completion_text=req.response,
        metadata=req.metadata,
    )


@router.post("/self-patch/trajectories/export-to-forge")
def export_trajectories_to_forge_endpoint(req: TrajectoryExportRequest) -> Dict[str, Any]:
    """Exports harvested trajectories into Model Forge's SFT dataset JSONL for Kaggle Dual-T4 QLoRA."""
    from backend.core.self_patcher import export_trajectories_for_forge
    return export_trajectories_for_forge(output_name=req.output_name)


@router.get("/self-patch/{patch_id}")
def get_self_patch_run_endpoint(patch_id: str) -> Dict[str, Any]:
    """Returns detailed round traces and verification status for a self-patch run."""
    from backend.core.self_patcher import load_patch_state
    st = load_patch_state(patch_id)
    if not st:
        raise HTTPException(status_code=404, detail=f"Patch '{patch_id}' not found.")
    return {"status": "success", "patch": st}


@router.post("/self-patch/{patch_id}/apply")
def apply_self_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    """Applies a verified patch to the live repo with automatic backup & rollback on healthcheck failure."""
    from backend.core.self_patcher import apply_verified_patch
    res = apply_verified_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Patch could not be applied."))
    return res


@router.post("/self-patch/{patch_id}/rollback")
def rollback_self_patch_endpoint(patch_id: str) -> Dict[str, Any]:
    """Restores the original backed-up file for a previously applied self-patch."""
    from backend.core.self_patcher import rollback_patch
    res = rollback_patch(patch_id)
    if res.get("status") in ("error", "blocked"):
        raise HTTPException(status_code=400, detail=res.get("error", "Rollback failed."))
    return res


# ---------------------------------------------------------------------------
# On-Demand Click-Through Screen Pointer Overlay Endpoints (Milestone A)
# ---------------------------------------------------------------------------

class PointerShowRequest(BaseModel):
    x: int = Field(..., ge=0)
    y: int = Field(..., ge=0)
    label: str = Field(default="")
    duration_sec: float = Field(default=6.0, ge=0.5, le=30.0)


class PointerLocateRequest(BaseModel):
    target: str = Field(..., min_length=1)
    label: str = Field(default="")
    window_title: Optional[str] = Field(default=None)
    duration_sec: float = Field(default=6.0, ge=0.5, le=30.0)


@router.get("/pointer/status")
def get_pointer_status_endpoint() -> Dict[str, Any]:
    """Returns current on-demand Screen Pointer Overlay status."""
    from backend.core.pointer_overlay import get_pointer_status
    return {"status": "success", **get_pointer_status()}


@router.post("/pointer/show")
def show_pointer_endpoint(req: PointerShowRequest) -> Dict[str, Any]:
    """Draws a click-through glowing arrow + tooltip at explicit screen coordinates."""
    from backend.core.pointer_overlay import show_screen_pointer
    return show_screen_pointer(
        target_x=req.x,
        target_y=req.y,
        label=req.label,
        duration_sec=req.duration_sec,
    )


@router.post("/pointer/locate")
def locate_and_point_endpoint(req: PointerLocateRequest) -> Dict[str, Any]:
    """Locates a UI element semantically via Windows UIA and points at it without clicking."""
    from backend.core.pointer_overlay import locate_and_point_ui_target
    res = locate_and_point_ui_target(
        target_desc=req.target,
        label=req.label,
        window_title=req.window_title,
        duration_sec=req.duration_sec,
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=400, detail=res.get("error", "Pointer lookup failed."))
    return res


@router.post("/pointer/dismiss")
def dismiss_pointer_endpoint() -> Dict[str, Any]:
    """Dismisses any currently visible Screen Pointer Overlay immediately."""
    from backend.core.pointer_overlay import dismiss_screen_pointer
    return dismiss_screen_pointer()


# ---------------------------------------------------------------------------
# Async Background Job Manager Endpoints
# ---------------------------------------------------------------------------
@router.get("/background-jobs")
def list_background_jobs_endpoint() -> Dict[str, Any]:
    """Lists active and recent async background jobs started by Unleash agents."""
    from backend.core.background_jobs import list_background_jobs
    return list_background_jobs()


@router.get("/background-jobs/stream")
async def stream_background_jobs_endpoint():
    """Server-Sent Events stream pushing live background-job completion notifications to Chat Arena."""
    import asyncio
    import json
    import queue as _q
    from fastapi.responses import StreamingResponse
    from backend.core.background_jobs import subscribe_job_events, unsubscribe_job_events

    sub_q = subscribe_job_events()

    async def _gen():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    ev = await asyncio.to_thread(sub_q.get, True, 15.0)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except _q.Empty:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe_job_events(sub_q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/background-jobs/{job_id}")
def get_background_job_endpoint(job_id: str, tail_lines: int = 40) -> Dict[str, Any]:
    """Returns live status and rolling output tail for one background job."""
    from backend.core.background_jobs import get_background_job_status
    res = get_background_job_status(job_id, tail_lines=tail_lines)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found."))
    return res


@router.post("/background-jobs/{job_id}/kill")
def kill_background_job_endpoint(job_id: str) -> Dict[str, Any]:
    """Terminates a running async background job cleanly."""
    from backend.core.background_jobs import kill_background_job
    res = kill_background_job(job_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "Job not found."))
    return res


# ---------------------------------------------------------------------------
# Async Subagent Orchestration Endpoints (2-Axis Policy)
# ---------------------------------------------------------------------------
@router.get("/subagents")
def list_subagents_endpoint() -> Dict[str, Any]:
    """Lists active and recent async subagents."""
    from backend.core.subagent_runner import list_subagents
    return list_subagents()


@router.get("/subagents/{subagent_id}")
def get_subagent_endpoint(subagent_id: str) -> Dict[str, Any]:
    """Returns live status and summary for one subagent."""
    from backend.core.subagent_runner import get_subagent_status
    res = get_subagent_status(subagent_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "Subagent not found."))
    return res


@router.post("/subagents/{subagent_id}/kill")
def kill_subagent_endpoint(subagent_id: str) -> Dict[str, Any]:
    """Stops a queued or running async subagent cleanly."""
    from backend.core.subagent_runner import kill_subagent
    res = kill_subagent(subagent_id)
    if res.get("status") == "error":
        raise HTTPException(status_code=404, detail=res.get("error", "Subagent not found."))
    return res

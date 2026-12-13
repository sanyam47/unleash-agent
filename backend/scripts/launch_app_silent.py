"""
Windowless Unleash-Agent Desktop Launcher (`pythonw.exe`).

Starts the Unleash-Agent backend on port 8001 (no console window), arms the
system-wide Floating Gyro Sphere hotkey (`Ctrl+Shift+Space`) in standby,
and opens http://127.0.0.1:8001 in the user's browser cleanly.
"""

from __future__ import annotations

import argparse
import ctypes
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND_PORT = 8001
BACKEND_URL = f"http://127.0.0.1:{BACKEND_PORT}"


def _is_port_open(host: str = "127.0.0.1", port: int = BACKEND_PORT, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolve_python_executables() -> tuple[str, str]:
    """Returns `(python_console_exe, pythonw_gui_exe)` preferring the global Python install."""
    exe = Path(sys.executable)
    if os.name != "nt":
        return str(exe), str(exe)

    sys_py = shutil.which("python")
    sys_pyw = shutil.which("pythonw")
    py_console = sys_py if (sys_py and "windowsapps" not in sys_py.lower()) else str(exe.with_name("python.exe"))
    py_gui = sys_pyw if (sys_pyw and "windowsapps" not in sys_pyw.lower()) else str(exe.with_name("pythonw.exe"))
    if not Path(py_console).exists():
        py_console = str(exe)
    if not Path(py_gui).exists():
        py_gui = py_console
    return py_console, py_gui


def ensure_ollama_running(wait_secs: float = 5.0) -> bool:
    """Starts the local Ollama daemon silently in the background if port 11434 is offline."""
    if _is_port_open("127.0.0.1", 11434, timeout=0.25):
        return True

    ollama_exe = shutil.which("ollama")
    if not ollama_exe and os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or ""
        cand = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
        if cand.exists():
            ollama_exe = str(cand)
    if not ollama_exe:
        return False

    try:
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
        subprocess.Popen(
            [ollama_exe, "serve"],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception:
        return False

    deadline = time.monotonic() + max(0.5, float(wait_secs))
    while time.monotonic() < deadline:
        if _is_port_open("127.0.0.1", 11434, timeout=0.25):
            return True
        time.sleep(0.2)
    return False


def _is_backend_http_healthy(timeout: float = 0.8) -> bool:
    """Returns True only when FastAPI HTTP server actually answers requests cleanly."""
    import urllib.request
    try:
        req = urllib.request.Request(f"{BACKEND_URL}/api/daemon/hud/state", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 0) or 0) < 400
    except Exception:
        return False


def _cleanup_zombie_backend_on_port(port: int) -> None:
    """Terminates a dead/wedged uvicorn process holding the port without responding to HTTP."""
    if os.name != "nt":
        return
    try:
        ps_cmd = (
            f"$pids = (Get-NetTCPConnection -LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue).OwningProcess; "
            "foreach ($p in $pids) { "
            "$c = (Get-CimInstance Win32_Process -Filter \"ProcessId=$p\" -ErrorAction SilentlyContinue).CommandLine; "
            "if ($c -and ($c -like '*uvicorn*') -and ($c -like '*backend.api.main*')) { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue } "
            "}"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            timeout=5.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def ensure_backend_running(wait_secs: float = 15.0) -> bool:
    """Starts a single FastAPI backend instance cleanly on port 8001 without racing."""
    ensure_ollama_running(wait_secs=3.0)
    if _is_backend_http_healthy():
        return True

    mutex_handle = None
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            mutex_handle = kernel32.CreateMutexW(None, False, "Local\\UnleashBackendLauncherMutex")
            if mutex_handle:
                kernel32.WaitForSingleObject(mutex_handle, 12000)
        except Exception:
            mutex_handle = None

    try:
        if _is_backend_http_healthy():
            return True

        # Wait briefly in case an instance is just finishing uvicorn boot
        if _is_port_open("127.0.0.1", BACKEND_PORT):
            for _ in range(8):
                if _is_backend_http_healthy(timeout=0.5):
                    return True
                time.sleep(0.25)
            # Socket is held open but HTTP accept is dead (e.g., WinError 64 zombie)
            _cleanup_zombie_backend_on_port(BACKEND_PORT)
            time.sleep(0.3)

        py_console, py_gui = _resolve_python_executables()
        log_dir = PROJECT_ROOT / "backend" / "data" / "voice_profiles"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "studio_server.log"

        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        env["PYTHONUNBUFFERED"] = "1"
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0

        with open(log_path, "ab") as log_f:
            subprocess.Popen(
                [py_console, "-m", "uvicorn", "backend.api.main:app", "--host", "127.0.0.1", "--port", str(BACKEND_PORT)],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_f,
                stderr=log_f,
                creationflags=flags,
            )

        deadline = time.monotonic() + max(3.0, float(wait_secs))
        while time.monotonic() < deadline:
            if _is_backend_http_healthy(timeout=0.6):
                return True
            time.sleep(0.25)
        return _is_port_open("127.0.0.1", BACKEND_PORT)
    finally:
        if mutex_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.ReleaseMutex(mutex_handle)
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass


def ensure_gyro_sphere_armed(start_visible: bool = False) -> bool:
    """Ensures the OS-wide Floating Gyro Sphere HUD is running in this Windows session."""
    if os.name == "nt":
        try:
            hwnd = ctypes.windll.user32.FindWindowW("UnleashGyroSphereHUDWindow", "Unleash Gyro Sphere HUD")
            if hwnd:
                if start_visible:
                    ctypes.windll.user32.PostMessageW(hwnd, 0x8001, 0, 0)  # WM_USER_SHOW
                return True
        except Exception:
            pass

    _, py_gui = _resolve_python_executables()
    hud_script = PROJECT_ROOT / "backend" / "scripts" / "jarvis_desktop_hud.py"
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0
    arg = "--visible" if start_visible else "--hidden"
    subprocess.Popen(
        [py_gui, str(hud_script), arg],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    return True


def install_desktop_shortcuts() -> dict:
    """Registers Desktop & Start Menu `Unleash Agent` shortcuts using the official Unleash logo."""
    if os.name != "nt":
        return {"status": "error", "error": "Desktop shortcuts only supported on Windows."}

    import win32com.client

    official_ico = PROJECT_ROOT / "frontend" / "assets" / "favicon.ico"
    fallback_ico = PROJECT_ROOT / "backend" / "data" / "voice_profiles" / "unleash_gyro.ico"
    ico_path = official_ico if official_ico.exists() else fallback_ico

    _, py_gui = _resolve_python_executables()
    shell = win32com.client.Dispatch("WScript.Shell")
    created = []
    for folder in (shell.SpecialFolders("Desktop"), shell.SpecialFolders("Programs")):
        lnk_path = Path(folder) / "Unleash Agent.lnk"
        sc = shell.CreateShortcut(str(lnk_path))
        sc.TargetPath = py_gui
        sc.Arguments = f'"{Path(__file__).resolve()}"'
        sc.WorkingDirectory = str(PROJECT_ROOT)
        sc.IconLocation = str(ico_path)
        sc.Description = "Unleash-Agent Studio & Floating Gyro Sphere (Ctrl+Shift+Space)"
        sc.WindowStyle = 7
        sc.Save()
        created.append(str(lnk_path))
    return {"status": "success", "icon": str(ico_path), "shortcuts": created}


def ensure_perryagent_running() -> bool:
    """Starts Perryagent.exe in the system tray if it is not already running."""
    if os.name != "nt":
        return False

    try:
        # Check the exact single-instance mutex used by Perryagent.exe to avoid its duplicate-instance popup.
        handle = ctypes.windll.kernel32.OpenMutexW(0x00100000, False, "PerryagentWindowsReceiverMutex")
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
    except Exception:
        pass

    candidates = []
    local_app = os.environ.get("LOCALAPPDATA") or ""
    if local_app:
        candidates.append(Path(local_app) / "Perryagent" / "Perryagent.exe")
    candidates.append(PROJECT_ROOT.parent / "perryagent-windows" / "Perryagent.exe")

    exe_path = next((p for p in candidates if p.exists()), None)
    if not exe_path:
        return False

    try:
        flags = subprocess.DETACHED_PROCESS
        subprocess.Popen(
            [str(exe_path)],
            cwd=str(exe_path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        return True
    except Exception:
        return False


def launch_all(open_browser: bool = False, show_sphere: bool = True):
    ensure_perryagent_running()
    ensure_gyro_sphere_armed(start_visible=show_sphere)
    ensure_backend_running()
    if open_browser:
        webbrowser.open(BACKEND_URL)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Silent desktop launcher for Unleash-Agent & Floating Gyro Sphere")
    parser.add_argument("--browser", action="store_true", help="Also open Unleash Studio in browser")
    parser.add_argument("--hidden", action="store_true", help="Keep Gyro Sphere hidden in hotkey standby on launch")
    parser.add_argument("--install-shortcut", action="store_true", help="Install Desktop and Start Menu Unleash Agent shortcuts")
    args = parser.parse_args()
    if args.install_shortcut:
        print(install_desktop_shortcuts())
    else:
        launch_all(open_browser=args.browser, show_sphere=not args.hidden)

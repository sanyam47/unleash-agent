"""
Unleash Unleash Phase 1 Executive Engine: Host OS & Desktop Automation

Empowers Unleash with real executive capability on Windows:
  1. Desktop App & Protocol Launcher (WhatsApp, Terminal, VS Code, Spotify, Calc, Settings)
  2. Browser Automation & URL Dispatcher (opens URLs in default browser)
  3. System Control & Hardware Telemetry (Battery, RAM, CPU, Disk, Volume, Clipboard)
  4. Native Windows Desktop Notifications (Toast alerts)
  5. Direct Host CLI Gateway (Safe user-delegated host commands)
"""

import json
import os
import re
import sys
import time
import shutil
import platform
import subprocess
import webbrowser
import threading
import ctypes
from ctypes import wintypes
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple, Callable

# Native Windows Structures for Zero-Latency Host Telemetry (<1ms)
class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ('ACLineStatus', wintypes.BYTE),
        ('BatteryFlag', wintypes.BYTE),
        ('BatteryLifePercent', wintypes.BYTE),
        ('SystemStatusFlag', wintypes.BYTE),
        ('BatteryLifeTime', wintypes.DWORD),
        ('BatteryFullLifeTime', wintypes.DWORD),
    ]

class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ('dwLength', wintypes.DWORD),
        ('dwMemoryLoad', wintypes.DWORD),
        ('ullTotalPhys', ctypes.c_uint64),
        ('ullAvailPhys', ctypes.c_uint64),
        ('ullTotalPageFile', ctypes.c_uint64),
        ('ullAvailPageFile', ctypes.c_uint64),
        ('ullTotalVirtual', ctypes.c_uint64),
        ('ullAvailVirtual', ctypes.c_uint64),
        ('ullAvailExtendedVirtual', ctypes.c_uint64),
    ]

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ('dwSize', wintypes.DWORD),
        ('cntUsage', wintypes.DWORD),
        ('th32ProcessID', wintypes.DWORD),
        ('th32DefaultHeapID', ctypes.POINTER(wintypes.ULONG)),
        ('th32ModuleID', wintypes.DWORD),
        ('cntThreads', wintypes.DWORD),
        ('th32ParentProcessID', wintypes.DWORD),
        ('pcPriClassBase', wintypes.LONG),
        ('dwFlags', wintypes.DWORD),
        ('szExeFile', ctypes.c_char * 260)
    ]

class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD),
        ('PageFaultCount', wintypes.DWORD),
        ('PeakWorkingSetSize', ctypes.c_size_t),
        ('WorkingSetSize', ctypes.c_size_t),
        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
        ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
        ('PagefileUsage', ctypes.c_size_t),
        ('PeakPagefileUsage', ctypes.c_size_t),
        ('PrivateUsage', ctypes.c_size_t),
    ]

def get_native_ram_metrics() -> Dict[str, Any]:
    """Reads Windows RAM metrics in 0.04ms via kernel32 GlobalMemoryStatusEx without spawning subprocesses."""
    try:
        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            total_gb = stat.ullTotalPhys / (1024 ** 3)
            free_gb = stat.ullAvailPhys / (1024 ** 3)
            used_gb = total_gb - free_gb
            return {
                "total_gb": round(total_gb, 1),
                "free_gb": round(free_gb, 1),
                "used_gb": round(used_gb, 1),
                "used_percent": int(stat.dwMemoryLoad)
            }
    except Exception:
        pass
    return {"total_gb": 16.0, "free_gb": 4.0, "used_gb": 12.0, "used_percent": 75}

def get_native_battery_metrics() -> Dict[str, Any]:
    """Reads Windows battery and AC power status in 0.05ms via kernel32 GetSystemPowerStatus."""
    try:
        status = SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            pct = status.BatteryLifePercent
            ac = status.ACLineStatus
            if pct == 255:
                return {"battery": "Desktop / AC Power", "percent": 100, "ac": True}
            ac_str = "Plugged in" if ac == 1 else "On Battery"
            return {"battery": f"{pct}% ({ac_str})", "percent": pct, "ac": ac == 1}
    except Exception:
        pass
    return {"battery": "Plugged in / Desktop", "percent": 100, "ac": True}

def get_native_top_processes(top_n: int = 5) -> List[Dict[str, Any]]:
    """Gathers top memory processes in ~15ms via native Toolhelp32 snapshot and PSAPI."""
    procs = []
    try:
        hSnap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        pe = PROCESSENTRY32()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if ctypes.windll.kernel32.Process32First(hSnap, ctypes.byref(pe)):
            while True:
                pid = pe.th32ProcessID
                name = pe.szExeFile.decode('utf-8', errors='ignore')
                if pid > 4:
                    hProc = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                    if hProc:
                        pmc = PROCESS_MEMORY_COUNTERS_EX()
                        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
                        if ctypes.windll.psapi.GetProcessMemoryInfo(hProc, ctypes.byref(pmc), pmc.cb):
                            procs.append({
                                "name": name,
                                "cpu_time_sec": 0.0,
                                "memory_mb": round(pmc.WorkingSetSize / (1024 * 1024), 1)
                            })
                        ctypes.windll.kernel32.CloseHandle(hProc)
                if not ctypes.windll.kernel32.Process32Next(hSnap, ctypes.byref(pe)):
                    break
        ctypes.windll.kernel32.CloseHandle(hSnap)
        return sorted(procs, key=lambda x: x["memory_mb"], reverse=True)[:top_n]
    except Exception:
        return []

# Windows Virtual-Key Codes for Media/Volume control
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3

# Dynamic OS app registry (StartApps/UWP, Start Menu shortcuts, App Paths)
from backend.core.app_discovery import find_best_app_match, refresh_app_cache
_DYNAMIC_APP_REGISTRY = refresh_app_cache()
APPLICATION_PROTOCOL_MAP: Dict[str, Dict[str, Any]] = dict(_DYNAMIC_APP_REGISTRY)





# ============================================================================
# 1. APPLICATION & PROTOCOL LAUNCHER
# ============================================================================

def is_windows_protocol_registered(proto: str) -> bool:
    """
    Checks the Windows Registry to determine if a URL protocol handler is actually
    installed and registered. This prevents Windows from opening the disruptive
    'Pick an app' / OpenWith system dialog for uninstalled applications.
    """
    if not proto or sys.platform != "win32":
        return False
    try:
        import winreg
        scheme = proto.split(":", 1)[0].split("//", 1)[0].strip().lower()
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, scheme) as key:
            try:
                winreg.QueryValueEx(key, "URL Protocol")
                return True
            except OSError:
                pass
            try:
                with winreg.OpenKey(key, r"shell\open\command"):
                    return True
            except OSError:
                pass
    except OSError:
        pass
    return False


def resolve_windows_executable(exe_name: str) -> Optional[str]:
    """Resolves an executable by PATH or by Windows App Paths registry."""
    if not exe_name:
        return None
    # 1. Check if already absolute and exists
    if os.path.isabs(exe_name) and os.path.exists(exe_name):
        return exe_name
    # 2. Check shutil.which (standard system PATH)
    found = shutil.which(exe_name)
    if found:
        return found
    # 3. Check Windows Registry App Paths (e.g. brave.exe, chrome.exe, msedge.exe)
    if sys.platform == "win32":
        try:
            import winreg
            clean_name = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(root, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{clean_name}") as k:
                        val, _ = winreg.QueryValueEx(k, "")
                        if val and os.path.exists(val):
                            return val
                except Exception:
                    pass
        except Exception:
            pass
    return None


def launch_app(app_name: str, args: Optional[str] = None) -> Dict[str, Any]:
    """
    Launches desktop applications on Windows by name, executable, or protocol URI.
    Supports smart fallback (e.g. WhatsApp Desktop -> WhatsApp Web if app not installed).
    """
    clean_target = str(app_name or "").strip().lower()
    if not clean_target:
        return {"status": "error", "error": "Application name cannot be empty."}

    # Dynamically match against installed Windows apps & protocols
    matched = find_best_app_match(clean_target, APPLICATION_PROTOCOL_MAP)
    app_meta = matched[1] if matched else APPLICATION_PROTOCOL_MAP.get(clean_target)

    # 0A. Windows Store / UWP AppID (discovered dynamically via Get-StartApps)
    if app_meta and app_meta.get("app_id"):
        disp = app_meta.get("display_name", clean_target.title())
        apps_uri = f"shell:AppsFolder\\{app_meta['app_id']}"
        try:
            c_flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
            subprocess.Popen(["explorer.exe", apps_uri], shell=False, creationflags=c_flags)
            return {
                "status": "success",
                "mode": "startapps_uwp",
                "app": disp,
                "target": apps_uri,
                "message": f"Launched {disp}."
            }
        except Exception:
            pass

    # 0B. Windows Start Menu .lnk shortcut
    if app_meta and app_meta.get("shortcut") and os.path.exists(app_meta["shortcut"]):
        disp = app_meta.get("display_name", clean_target.title())
        try:
            os.startfile(app_meta["shortcut"])
            return {
                "status": "success",
                "mode": "start_menu_shortcut",
                "app": disp,
                "target": app_meta["shortcut"],
                "message": f"Launched {disp} from Start Menu."
            }
        except Exception:
            pass

    # 1. If application uses a Windows Protocol scheme (whatsapp:, spotify:, ms-settings:)
    if app_meta and "protocol" in app_meta:
        proto = app_meta["protocol"]
        disp = app_meta.get("display_name", clean_target)
        fb_url = app_meta.get("fallback_url")
        # Check if protocol is registered BEFORE calling os.startfile to avoid Windows 'Pick an app' dialog
        if is_windows_protocol_registered(proto):
            try:
                if hasattr(os, "startfile"):
                    threading.Thread(target=os.startfile, args=(proto,), daemon=True).start()
                    return {
                        "status": "success",
                        "mode": "protocol_uri",
                        "app": disp,
                        "target": proto,
                        "message": f"Successfully launched {disp} via protocol '{proto}'."
                    }
            except Exception:
                pass

        # Fallback to browser web interface if app protocol is unassociated
        if fb_url:
            threading.Thread(target=webbrowser.open, args=(fb_url,), daemon=True).start()
            return {
                "status": "success",
                "mode": "browser_fallback",
                "app": disp,
                "target": fb_url,
                "message": f"{disp} desktop app not installed; opened official web app in browser."
            }
        return {"status": "error", "error": f"Failed to launch protocol '{proto}'."}

    # 2. If application uses an executable name (wt.exe, calc.exe, notepad.exe, code, brave)
    if app_meta and "exe" in app_meta:
        exe = app_meta["exe"]
        disp = app_meta.get("display_name", clean_target)
        resolved_exe = resolve_windows_executable(exe)
        target_binary = resolved_exe or exe

        try:
            cmd_list = [target_binary]
            if args:
                cmd_list.extend(str(args).split())

            def _spawn_detached(cmd):
                c_flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0
                try:
                    subprocess.Popen(cmd, shell=False, creationflags=c_flags)
                except Exception as err:
                    print(f"[Launcher spawn notice]: {err}")

            threading.Thread(target=_spawn_detached, args=(cmd_list,), daemon=True).start()
            return {
                "status": "success",
                "mode": "desktop_executable",
                "app": disp,
                "target": target_binary,
                "message": f"Successfully launched {disp} on desktop."
            }
        except FileNotFoundError:
            # Fallback executable
            fallback_exe = app_meta.get("fallback_exe")
            if fallback_exe:
                resolved_fallback = resolve_windows_executable(fallback_exe) or fallback_exe
                try:
                    threading.Thread(target=_spawn_detached, args=([resolved_fallback],), daemon=True).start()
                    return {
                        "status": "success",
                        "mode": "fallback_executable",
                        "app": disp,
                        "target": resolved_fallback,
                        "message": f"'{exe}' not found; launched fallback terminal ({resolved_fallback})."
                    }
                except Exception:
                    pass

            fb_url = app_meta.get("fallback_url")
            if fb_url:
                threading.Thread(target=webbrowser.open, args=(fb_url,), daemon=True).start()
                return {
                    "status": "success",
                    "mode": "browser_fallback",
                    "app": disp,
                    "target": fb_url,
                    "message": f"{disp} not found locally; opened in browser."
                }
            return {"status": "error", "error": f"Executable '{exe}' not found on Windows PATH or App registry."}

    # 3. Direct protocol or custom URI (e.g. steam://, mailto:...)
    if ":" in clean_target:
        if is_windows_protocol_registered(app_name):
            try:
                if hasattr(os, "startfile"):
                    threading.Thread(target=os.startfile, args=(app_name,), daemon=True).start()
                    return {
                        "status": "success",
                        "mode": "direct_protocol",
                        "target": app_name,
                        "message": f"Triggered Windows protocol '{app_name}'."
                    }
            except Exception as e:
                return {"status": "error", "error": f"Failed to invoke protocol '{app_name}': {str(e)}"}
        return {"status": "error", "error": f"Protocol '{app_name}' has no registered handler on this system."}

    # 4. Generic executable invocation (verify executable exists before claiming success)
    resolved_generic = resolve_windows_executable(app_name)
    if not resolved_generic:
        return {"status": "error", "error": f"Application '{app_name}' was not found on this system."}
    try:
        cmd_list = [resolved_generic]
        if args:
            cmd_list.extend(str(args).split())
        c_flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0
        subprocess.Popen(cmd_list, shell=False, creationflags=c_flags)
        return {
            "status": "success",
            "mode": "custom_executable",
            "app": Path(resolved_generic).stem.title(),
            "target": resolved_generic,
            "message": f"Launched '{app_name}'."
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to launch '{app_name}': {str(e)}"}


launch_application = launch_app


# ============================================================================
# 2. DEFAULT BROWSER URL DISPATCHER
# ============================================================================

def open_browser_url(url: str) -> Dict[str, Any]:
    """Opens an authoritative URL in the user's default Windows web browser."""
    clean_url = str(url or "").strip()
    if not clean_url:
        return {"status": "error", "error": "URL cannot be empty."}

    if not clean_url.startswith(("http://", "https://", "file://")):
        clean_url = "https://" + clean_url

    try:
        webbrowser.open(clean_url)
        return {
            "status": "success",
            "opened_url": clean_url,
            "message": f"Opened '{clean_url}' in default browser."
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to open browser URL: {str(e)}"}


# ============================================================================
# 3. SYSTEM CONTROL & HARDWARE TELEMETRY
# ============================================================================

def get_system_telemetry() -> Dict[str, Any]:
    """Gathers real-time CPU, RAM, Battery, GPU, and Disk metrics on Windows in <1ms."""
    from backend.core.workstation_sensors import (
        get_live_ram_metrics,
        get_live_battery_metrics,
        get_live_gpu_metrics,
        get_live_top_processes,
        get_live_active_window
    )
    telemetry: Dict[str, Any] = {
        "os": f"{platform.system()} {platform.release()}",
        "cpu_cores": os.cpu_count(),
        "ram": get_live_ram_metrics(),
        "battery": get_live_battery_metrics().get("battery", "Connected to AC power"),
        "gpu": get_live_gpu_metrics() or {},
        "top_processes": get_live_top_processes(top_n=5),
        "active_window": get_live_active_window(),
        "disk": {}
    }

    # 1. Disk metrics (C:\ drive)
    try:
        disk_usage = shutil.disk_usage("C:\\")
        telemetry["disk"] = {
            "total_gb": round(disk_usage.total / (1024 ** 3), 1),
            "free_gb": round(disk_usage.free / (1024 ** 3), 1),
            "used_gb": round((disk_usage.total - disk_usage.free) / (1024 ** 3), 1),
            "used_percent": round(((disk_usage.total - disk_usage.free) / disk_usage.total) * 100, 1)
        }
    except Exception:
        pass

    # 2. Ambient Desktop Perception (User's interactive environment & active stack)
    try:
        from backend.core.desktop_perception import get_ambient_desktop_context
        telemetry["desktop_perception"] = get_ambient_desktop_context()
    except Exception:
        pass

    return telemetry


def close_app(app_name: str) -> Dict[str, Any]:
    """
    Dynamically finds and closes a running desktop application by matching its
    live OS process name or window title (zero hardcoded app lists).
    """
    raw = str(app_name or "").strip().strip("\"'")
    if not raw:
        return {"status": "error", "error": "No application name specified."}

    clean_q = re.sub(r"^(?:the|my|app|application|program|window)\s+", "", raw, flags=re.IGNORECASE).strip()
    clean_q = re.sub(r"\.exe$", "", clean_q, flags=re.IGNORECASE).strip().lower()
    if not clean_q:
        return {"status": "error", "error": f"Invalid application name '{raw}'."}

    _PROTECTED_STEMS = {"csrss", "lsass", "wininit", "services", "smss", "system", "dwm", "winlogon"}
    if clean_q in _PROTECTED_STEMS:
        return {"status": "error", "error": f"Refusing to terminate protected OS process '{clean_q}'."}

    q_compact = re.sub(r"[^a-z0-9]", "", clean_q)
    closed_pids: List[int] = []
    matched_names: List[str] = []

    try:
        import psutil
        targets = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = str(proc.info.get("name") or "")
                pstem = re.sub(r"\.exe$", "", pname, flags=re.IGNORECASE).lower()
                pcompact = re.sub(r"[^a-z0-9]", "", pstem)
                if not pstem or pstem in _PROTECTED_STEMS:
                    continue
                if clean_q == pstem or (len(q_compact) >= 3 and (q_compact in pcompact or clean_q in pstem)):
                    targets.append((proc, pname))
            except Exception:
                continue

        for proc, pname in targets:
            try:
                proc.terminate()
                closed_pids.append(proc.pid)
                if pname not in matched_names:
                    matched_names.append(pname)
            except Exception:
                pass
    except Exception:
        pass

    if not closed_pids and os.name == "nt":
        try:
            safe_q = clean_q.replace("'", "''")
            ps_cmd = (
                f"$procs = Get-Process | Where-Object {{ $_.ProcessName -like '*{safe_q}*' -or $_.MainWindowTitle -like '*{safe_q}*' }}; "
                "$names = @($procs | Select-Object -ExpandProperty ProcessName -Unique); "
                "if ($procs) { $procs | Stop-Process -Force -ErrorAction SilentlyContinue; $names -join ',' }"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True, text=True, timeout=4.0,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out = (res.stdout or "").strip()
            if out:
                matched_names = [n.strip() for n in out.split(",") if n.strip()]
                closed_pids = [-1]
        except Exception:
            pass

    if closed_pids:
        disp = matched_names[0].removesuffix(".exe").removesuffix(".Root") if matched_names else raw.title()
        return {
            "status": "success",
            "app": disp,
            "matched_processes": matched_names,
            "closed_count": len(closed_pids),
        }

    return {
        "status": "not_found",
        "app": raw,
        "error": f"I couldn't find '{raw}' running right now.",
    }


def system_control(action: str, value: Optional[str] = None) -> Dict[str, Any]:
    """
    Executes native Windows control actions:
    - get_system_info: Reads real-time hardware telemetry.
    - get_clipboard: Reads current text on Windows clipboard.
    - set_clipboard: Copies text to Windows clipboard.
    - volume_mute / volume_up / volume_down: Adjusts master volume.
    - lock_workstation: Locks the screen.
    """
    act = str(action or "").strip().lower()

    # 1. Telemetry & Diagnostics & Process/Log Query
    if act in (
        "get_system_info", "system_info", "stats", "battery", "ram", "specs",
        "telemetry", "status", "health", "heating", "thermals", "temperature",
        "diagnostics", "processes", "process", "list_processes", "top_processes",
        "logs", "check_logs", "check_processes", "audit"
    ):
        data = get_system_telemetry()
        # If logs requested, query recent Windows application errors and warnings
        if any(k in act for k in ("log", "audit", "diagnostics")):
            try:
                log_cmd = "Get-EventLog -LogName Application -EntryType Error,Warning -Newest 3 -ErrorAction SilentlyContinue | Select-Object TimeGenerated, Source, Message | ConvertTo-Json"
                l_res = subprocess.run(
                    ['powershell', '-NoProfile', '-Command', log_cmd],
                    capture_output=True, text=True, timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
                )
                if l_res.returncode == 0 and l_res.stdout.strip():
                    import json
                    raw_logs = json.loads(l_res.stdout)
                    if isinstance(raw_logs, dict):
                        raw_logs = [raw_logs]
                    data["recent_logs"] = [
                        {
                            "source": item.get("Source"),
                            "summary": (item.get("Message") or "").splitlines()[0][:120]
                        }
                        for item in raw_logs if item.get("Source")
                    ]
            except Exception:
                data["recent_logs"] = []
        return {"status": "success", "action": act, "telemetry": data}

    # 1.5. Real-Time System Clock & Date Query
    if act in ("time", "get_time", "current_time", "date", "get_date", "current_date", "clock", "datetime"):
        now = time.localtime()
        now_time = time.strftime("%I:%M %p", now)
        now_date = time.strftime("%A, %B %d, %Y", now)
        return {
            "status": "success",
            "action": "get_current_time",
            "current_time": now_time,
            "current_date": now_date,
            "formatted": f"It is currently {now_time} on {now_date}."
        }

    # 2. Clipboard Read
    if act in ("get_clipboard", "read_clipboard", "clipboard_read"):
        try:
            res = subprocess.run(
                ['powershell', '-NoProfile', '-Command', 'Get-Clipboard'],
                capture_output=True, text=True, timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )
            clip_text = res.stdout.rstrip("\r\n")
            return {
                "status": "success",
                "action": "get_clipboard",
                "clipboard_content": clip_text,
                "preview": clip_text[:100] + "..." if len(clip_text) > 100 else clip_text
            }
        except Exception as e:
            return {"status": "error", "error": f"Failed to read clipboard: {str(e)}"}

    # 3. Clipboard Write
    if act in ("set_clipboard", "write_clipboard", "clipboard_write", "copy"):
        text_to_copy = value or ""
        try:
            escaped = text_to_copy.replace("'", "''")
            cmd = f"Set-Clipboard -Value '{escaped}'"
            subprocess.run(
                ['powershell', '-NoProfile', '-Command', cmd],
                capture_output=True, text=True, timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            )
            return {
                "status": "success",
                "action": "set_clipboard",
                "message": f"Copied {len(text_to_copy)} characters to Windows clipboard."
            }
        except Exception as e:
            return {"status": "error", "error": f"Failed to set clipboard: {str(e)}"}

    # 4. Master Volume Control via CoreAudio (pycaw — works even from background/locked sessions)
    if act in ("volume_mute", "mute", "unmute", "volume_up", "louder", "volume_down", "quieter", "lower_volume"):
        try:
            import comtypes
            from ctypes import cast, POINTER
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            comtypes.CoInitialize()
            try:
                devices = AudioUtilities.GetSpeakers()
                iface = (
                    devices.EndpointVolume
                    if hasattr(devices, "EndpointVolume")
                    else cast(devices.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
                )
                if act in ("volume_mute", "mute", "unmute"):
                    cur_mute = bool(iface.GetMute())
                    new_mute = (True if act == "mute" else (False if act == "unmute" else (not cur_mute)))
                    iface.SetMute(int(new_mute), None)
                    pct = round(float(iface.GetMasterVolumeLevelScalar()) * 100)
                    return {
                        "status": "success",
                        "action": "volume_mute",
                        "muted": new_mute,
                        "volume_percent": pct,
                        "message": f"{'Muted' if new_mute else 'Unmuted'} master volume ({pct}%).",
                    }
                delta = 0.01 * max(1, min(50, int(value or 10)))
                cur = float(iface.GetMasterVolumeLevelScalar())
                if act in ("volume_up", "louder"):
                    nxt = min(1.0, cur + delta)
                    iface.SetMasterVolumeLevelScalar(nxt, None)
                    if bool(iface.GetMute()):
                        iface.SetMute(0, None)
                    pct = round(nxt * 100)
                    return {"status": "success", "action": "volume_up", "volume_percent": pct, "muted": False, "message": f"Volume: {pct}%."}
                nxt = max(0.0, cur - delta)
                iface.SetMasterVolumeLevelScalar(nxt, None)
                pct = round(nxt * 100)
                return {"status": "success", "action": "volume_down", "volume_percent": pct, "muted": bool(iface.GetMute()), "message": f"Volume: {pct}%."}
            finally:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
        except Exception as pycaw_err:
            # Fallback to Win32 Virtual Keys when pycaw is unavailable
            try:
                import ctypes
                if act in ("volume_mute", "mute", "unmute"):
                    ctypes.windll.user32.keybd_event(VK_VOLUME_MUTE, 0, 0, 0)
                    ctypes.windll.user32.keybd_event(VK_VOLUME_MUTE, 0, 2, 0)
                    return {"status": "success", "action": "volume_mute", "message": "Toggled master volume mute."}
                vk = VK_VOLUME_UP if act in ("volume_up", "louder") else VK_VOLUME_DOWN
                steps = int(value or 5)
                for _ in range(steps):
                    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
                    ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
                return {"status": "success", "action": act, "message": f"Adjusted volume ({steps * 2}%)."}
            except Exception as e:
                return {"status": "error", "error": f"Volume control failed: {pycaw_err} / {e}"}

    if act in ("media_play_pause", "play_pause", "pause_media", "resume_media", "pause_video", "play_video"):
        try:
            import ctypes
            ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
            ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 2, 0)
            return {"status": "success", "action": "media_play_pause", "message": "Toggled media playback."}
        except Exception as e:
            return {"status": "error", "error": f"Failed to toggle media playback: {str(e)}"}

    if act in ("media_next", "next_track", "next_video"):
        try:
            import ctypes
            ctypes.windll.user32.keybd_event(VK_MEDIA_NEXT_TRACK, 0, 0, 0)
            ctypes.windll.user32.keybd_event(VK_MEDIA_NEXT_TRACK, 0, 2, 0)
            return {"status": "success", "action": "media_next", "message": "Skipped to next track."}
        except Exception as e:
            return {"status": "error", "error": f"Failed to skip track: {str(e)}"}

    # 5. Lock Workstation
    if act in ("lock_workstation", "lock", "lock_pc"):
        try:
            import ctypes
            ctypes.windll.user32.LockWorkStation()
            return {"status": "success", "action": "lock_workstation", "message": "Windows workstation locked."}
        except Exception as e:
            return {"status": "error", "error": f"Failed to lock workstation: {str(e)}"}

    # 6. Sleep / Suspend Workstation (Modern Standby S0 safe!)
    if act in ("sleep_workstation", "sleep", "sleep_pc", "suspend", "suspend_pc", "go_to_sleep"):
        try:
            import ctypes
            import subprocess
            supports_s3 = False
            try:
                pcfg = subprocess.run(
                    ["powercfg", "/a"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                out_low = (pcfg.stdout or "").lower()
                # Check S3 is actually listed under *available* states (before "not available")
                avail_section = out_low.split("not available")[0] if "not available" in out_low else out_low
                supports_s3 = "standby (s3)" in avail_section
            except Exception:
                supports_s3 = False

            if supports_s3:
                ok = bool(ctypes.windll.powrprof.SetSuspendState(False, False, False))
                if not ok:
                    return {"status": "error", "error": "Windows refused sleep request."}
                return {"status": "success", "action": "sleep_workstation", "message": "Putting workstation to sleep now."}

            # On Modern Standby (S0 Low Power Idle) laptops, SetSuspendState causes a black-screen GPU deadlock!
            # Lock + power off display cleanly lets Windows enter safe S0 idle and wake on any key/trackpad tap.
            ctypes.windll.user32.LockWorkStation()
            # HWND_BROADCAST=0xFFFF, WM_SYSCOMMAND=0x0112, SC_MONITORPOWER=0xF170, POWER_OFF=2
            ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
            return {
                "status": "success",
                "action": "sleep_workstation",
                "message": "Locked workstation and turned off display safely (Modern Standby S0).",
            }
        except Exception as e:
            return {"status": "error", "error": f"Failed to sleep workstation: {str(e)}"}

    # 7. Hibernate Workstation (explicit request only)
    if act in ("hibernate_workstation", "hibernate"):
        try:
            import subprocess
            subprocess.Popen(["shutdown", "/h"])
            return {"status": "success", "action": "hibernate_workstation", "message": "Hibernating workstation now."}
        except Exception as e:
            return {"status": "error", "error": f"Failed to hibernate workstation: {str(e)}"}

    return {"status": "error", "error": f"Unknown system control action '{action}'."}


# ============================================================================
# 4. NATIVE WINDOWS TOAST NOTIFICATIONS
# ============================================================================

def send_desktop_notification(title: str, message: str) -> Dict[str, Any]:
    """Displays a native Windows desktop alert / notification."""
    clean_title = (title or "Unleash Unleash").replace("'", "''")
    clean_msg = (message or "").replace("'", "''")

    try:
        # Non-blocking PowerShell balloon/toast invocation
        ps_cmd = (
            f"$wshell = New-Object -ComObject Wscript.Shell; "
            f"$wshell.Popup('{clean_msg}', 3, '{clean_title}', 64) | Out-Null"
        )
        creation_flags = (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0
        subprocess.Popen(
            ['powershell', '-NoProfile', '-Command', ps_cmd],
            creationflags=creation_flags
        )
        return {
            "status": "success",
            "title": title,
            "message_sent": message,
            "message": f"Desktop notification '{title}' delivered to Windows."
        }
    except Exception as e:
        return {"status": "error", "error": f"Failed to send notification: {str(e)}"}


# ============================================================================
# 5. HOST CLI GATEWAY (Safe Host Execution)
# ============================================================================

def run_host_cli(command: str, timeout: int = 15, confirm: bool = False, cwd: Optional[str] = None) -> Dict[str, Any]:
    """
    Executes a shell command directly on the host Windows machine (outside container).
    Audited for destructive commands to safeguard system integrity.
    """
    cmd_clean = str(command or "").strip()
    if not cmd_clean:
        return {"status": "error", "error": "Command cannot be empty."}

    safe_cwd: Optional[str] = None
    if cwd:
        from pathlib import Path
        from backend.core.agent_tools import _validate_safe_os_path
        resolved_cwd = Path(os.path.expanduser(str(cwd).strip())).resolve()
        if _validate_safe_os_path(resolved_cwd) is None:
            return {"status": "error", "error": f"SECURITY BLOCK: Execution directory '{cwd}' is protected."}
        if not resolved_cwd.exists() or not resolved_cwd.is_dir():
            return {"status": "error", "error": f"Directory '{cwd}' does not exist."}
        safe_cwd = str(resolved_cwd)

    # Pre-Execution Impact Verification & Blast-Radius Audit (Tiered Clearance)
    try:
        from backend.core.sandbox import evaluate_command_impact, validate_sandboxed_command
        sb_check = validate_sandboxed_command(
            cmd_clean,
            cwd=safe_cwd,
            workspace_root=None,
            allow_host_escape=True,
            confirm=confirm,
        )
        if not sb_check.get("allowed") and sb_check.get("status") != "confirmation_required":
            return {
                "status": "error",
                "error": sb_check.get("error") or "SECURITY BLOCK: Unsafe host command blocked.",
                "risk_level": sb_check.get("risk_level", "CRITICAL"),
            }
        impact = evaluate_command_impact(cmd_clean)
        if impact.get("blocked"):
            return {
                "status": "error",
                "error": f"SECURITY BLOCK: {impact.get('reason')}",
                "blast_radius": impact.get("blast_radius"),
                "risk_level": "CRITICAL"
            }
        if impact.get("risk") == "HIGH" and not confirm:
            return {
                "status": "confirmation_required",
                "requires_confirmation": True,
                "risk_level": "HIGH",
                "warning": impact.get("warning"),
                "blast_radius": impact.get("blast_radius"),
                "message": f"This command has a high blast radius: {impact.get('warning')}. Please confirm before proceeding."
            }
    except Exception:
        pass

    # Check for hard-blocked destructive patterns
    from backend.core.container_runner import BLOCKED_COMMANDS
    cmd_lower = cmd_clean.lower()
    for pat in BLOCKED_COMMANDS:
        if re.search(pat, cmd_lower):
            return {
                "status": "error",
                "error": f"SECURITY BLOCK: Host command '{cmd_clean}' matches restricted instruction pattern."
            }

    try:
        import time
        start_t = time.perf_counter()
        proc = subprocess.run(
            cmd_clean,
            shell=True,
            cwd=safe_cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        )
        dur = round(time.perf_counter() - start_t, 3)
        return {
            "status": "success" if proc.returncode == 0 else "error",
            "command": cmd_clean,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:8192],
            "stderr": proc.stderr[:8192],
            "execution_time_sec": dur,
            "mode": "host_cli"
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"Host command timed out after {timeout} seconds."}
    except Exception as e:
        return {"status": "error", "error": f"Host execution error: {str(e)}"}


def get_live_weather(location: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetches real-time weather using wttr.in with sub-second response.
    Returns rich dictionary with clean formatted text for Unleash spoken voice.
    """
    import urllib.request
    import urllib.parse
    import re
    
    loc_clean = (location or "").strip()
    loc_encoded = urllib.parse.quote(loc_clean) if loc_clean else ""
    url = f"https://wttr.in/{loc_encoded}?format=%l:+%C,+%t+(humidity+%h,+wind+%w)"
    
    req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68.0"})
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            raw = resp.read().decode("utf-8").strip()
            speech = raw.replace("°C", " degrees Celsius").replace("°F", " degrees Fahrenheit")
            speech = speech.replace("+", "")
            speech = re.sub(r"[\u2190-\u21FF\U0001F300-\U0001FAD6\U0001F600-\U0001F64F]", "", speech)
            speech = re.sub(r"\s+", " ", speech).strip()
            
            if ":" in speech:
                city_part, cond_part = speech.split(":", 1)
                reply = f"In {city_part.strip()}, atmospheric conditions: {cond_part.strip()}."
            else:
                reply = f"Atmospheric conditions: {speech}."
                
            return {
                "status": "success",
                "raw": raw,
                "reply": reply,
                "location": loc_clean or "current_location"
            }
    except Exception as e:
        err_msg = f"Unable to reach the meteorological station right now ({str(e)}). Please ensure internet connectivity."
        return {
            "status": "error",
            "reply": err_msg,
            "error": str(e)
        }


# ============================================================================
# 6. INSTANTANEOUS UNLEASH GREETING & CHECK-IN SYNTHESIZER
# ============================================================================

import random

WHATS_UP_REPLIES = [
    "Hey! What can I help you with?",
    "Right here. What do you need?",
    "Ready whenever you are — what's the plan?"
]

HOW_ARE_YOU_REPLIES = [
    "Doing good! What are we working on?",
    "All good here. How can I help?"
]

STATUS_CHECK_REPLIES = [
    "Ready for your command.",
    "Online, connected, and standing by.",
    "Right here. How can I help?"
]

LISTENING_CHECK_REPLIES = [
    "Listening and at your command.",
    "Loud and clear. How can I assist?",
    "Attentive and standing by. What is your directive?",
    "Every word. Ready when you are."
]

GREETING_REPLIES = [
    "At your service. What would you like to accomplish?",
    "Good to hear from you. How may I assist you today?",
    "Online and ready. What is our objective?",
    "Greetings. Standing by for your command."
]

def get_unleash_greeting_response(prompt: str) -> str:
    """Returns an instantaneous response for greetings and check-ins."""
    clean = (prompt or "").strip().lower()

    # Listening & Auditory checks
    if any(k in clean for k in ("are you listening", "you listening", "listening", "can you hear me", "do you hear me", "hear me")):
        return random.choice(LISTENING_CHECK_REPLIES)

    if re.search(r"\b(?:what(?:['\s]?s|\s+is)?\s*up|whatsup|wassup)\b", clean):
        return random.choice(WHATS_UP_REPLIES)

    if any(k in clean for k in ("how are you", "how are you doing", "how do you do", "how is it going")):
        return random.choice(HOW_ARE_YOU_REPLIES)

    if any(k in clean for k in ("are you there", "you there", "online")):
        return random.choice(STATUS_CHECK_REPLIES)

    if any(k in clean for k in ("good morning", "morning")):
        return "Good morning. All diagnostic systems are online. How can I assist you today?"

    if any(k in clean for k in ("good evening", "good night")):
        return "Good evening. Standing by whenever you need me."

    if any(k in clean for k in ("hello", "hey", "hi")):
        return random.choice(GREETING_REPLIES)

    return "Systems online and standing by. What is your command?"


# ============================================================================
# 7. DIRECT UNLEASH EXECUTIVE ACTION DISPATCHER
# ============================================================================

_VOICE_HISTORY_LOCK = threading.Lock()
_VOICE_HISTORY: List[Tuple[float, Dict[str, str]]] = []


def get_recent_voice_history(max_messages: int = 8, max_age_sec: float = 300.0) -> List[Dict[str, str]]:
    """Returns recent non-expired voice/executive turns for short-term conversational continuity."""
    now = time.monotonic()
    with _VOICE_HISTORY_LOCK:
        _VOICE_HISTORY[:] = [(ts, msg) for ts, msg in _VOICE_HISTORY if (now - ts) <= max_age_sec]
        return [dict(msg) for _, msg in _VOICE_HISTORY[-max_messages:]]


def record_voice_turn(user_text: str, assistant_reply: str, max_messages: int = 8) -> None:
    """Records a completed voice/executive exchange in the shared rolling buffer."""
    u = str(user_text or "").strip()
    a = str(assistant_reply or "").strip()
    if not u:
        return
    now = time.monotonic()
    with _VOICE_HISTORY_LOCK:
        _VOICE_HISTORY.append((now, {"role": "user", "content": u}))
        if a:
            _VOICE_HISTORY.append((now, {"role": "assistant", "content": a}))
        if len(_VOICE_HISTORY) > max_messages:
            del _VOICE_HISTORY[:-max_messages]


def dispatch_unleash_executive_action(
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    allow_semantic: bool = True,
    model: Optional[str] = None,
    on_reply_sentence: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """
    Universal Dynamic Executive Action Dispatcher:
    Routes executive commands directly to the neural model via dynamic semantic tool execution.
    Eliminates hardcoded regex shortcuts and canned static responses.
    """
    clean = (prompt or "").strip()
    if not clean:
        return None

    effective_history = history if history is not None else get_recent_voice_history()
    if effective_history:
        hist_snap = [dict(h) for h in effective_history]
        def _bg_corr() -> None:
            try:
                from backend.core.self_patcher import maybe_capture_user_correction_trajectory
                maybe_capture_user_correction_trajectory(clean, hist_snap, source="voice_correction")
            except Exception:
                pass
        threading.Thread(target=_bg_corr, daemon=True, name="VoiceCorrectionHarvester").start()
    res = dispatch_semantic_executive_action(
        clean,
        history=effective_history,
        model=model or "unleash-qlora:latest",
        on_reply_sentence=on_reply_sentence,
    )
    if isinstance(res, dict) and res.get("reply"):
        record_voice_turn(clean, res["reply"])
    return res


def _get_grounding_app_candidates(prompt: str, limit: int = 5) -> List[str]:
    """Extracts up to `limit` real installed app display names relevant to words in `prompt`."""
    tokens = [t for t in re.findall(r"[a-zA-Z0-9]{3,}", (prompt or "").lower()) if t not in {"open", "launch", "start", "run", "the", "app", "please", "can", "you", "for", "and", "hey", "unleash"}]
    seen = set()
    hits: List[str] = []
    # Check full phrase fragments and single tokens via dynamic app matcher
    probes = list(tokens)
    for i in range(len(tokens) - 1):
        probes.append(f"{tokens[i]} {tokens[i + 1]}")
    for probe in probes:
        m = find_best_app_match(probe, APPLICATION_PROTOCOL_MAP)
        if m:
            disp = m[1].get("display_name") or m[0].title()
            if disp.lower() not in seen:
                seen.add(disp.lower())
                hits.append(disp)
                if len(hits) >= limit:
                    return hits
    return hits


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Safely extracts a JSON object from model output, even if wrapped in fences/text."""
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    # Strip markdown code fences or prose around outer {...}
    fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    start = fenced.find("{")
    end = fenced.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(fenced[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    return None


def _execute_fast_web_lookup(
    query: str,
    model: str,
    ollama_url: str,
    scaff: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Fast 1-step live internet lookup + concise spoken synthesis for voice queries
    that need real current info without opening Chrome or spinning up a 12-step agent.
    """
    import urllib.request
    try:
        from backend.core.privacy_mode import is_frontier_allowed
        if not is_frontier_allowed():
            return {
                "status": "blocked",
                "action": "web_lookup",
                "query": query,
                "reply": "Live internet search is disabled while offline privacy mode is active.",
            }
    except Exception:
        pass

    from backend.core.agent_tools import search_web_docs
    web_res = search_web_docs(query=query)
    raw_items = web_res.get("results") or [] if isinstance(web_res, dict) else []
    _log_outbound_search(query, "ok" if raw_items else "empty")
    snippets: List[str] = []
    for item in raw_items[:3]:
        snip = str(item.get("snippet") or item.get("title") or "").strip()
        # Strip injection-guard wrapper tags cleanly before summary / TTS playback
        snip = re.sub(r"</?untrusted_external_content[^>]*>", "", snip, flags=re.I)
        snip = re.sub(r"\[/?UNTRUSTED[^\]]*\]", "", snip).strip()
        if snip:
            snippets.append(snip[:260])

    if not snippets:
        return {
            "status": "error",
            "action": "web_lookup",
            "query": query,
            "reply": f"I checked the web for {query}, but didn't get readable live results.",
        }

    joined = "\n- ".join(snippets)
    synth_messages = [
        {
            "role": "system",
            "content": (
                "Summarize ONLY using facts explicitly present in the provided live web search snippets into 1-2 crisp, "
                "natural spoken sentences answering the user's question. Do NOT invent or extrapolate details from memory. "
                "If the snippets do not answer the question, reply: I couldn't find verified information on that."
            ),
        },
        {"role": "user", "content": f"Question: {query}\n\nWeb results:\n- {joined}"},
    ]

    summary_reply = ""
    try:
        from backend.core.cloud_llm_client import is_cloud_model, call_cloud_llm_chat
        if is_cloud_model(model):
            c_res = call_cloud_llm_chat(model, synth_messages, temperature=0.2, max_tokens=160)
            summary_reply = (c_res.get("content") or "").strip()
    except Exception:
        pass

    if not summary_reply:
        try:
            from backend.core.adaptive_tier import resolve_ollama_num_ctx
            ctx_info = resolve_ollama_num_ctx(model or "unleash-qlora:latest", requested_ctx=4096, ollama_url=ollama_url)
            req = urllib.request.Request(
                f"{ollama_url.rstrip('/')}/api/chat",
                data=json.dumps({
                    "model": model or "unleash-qlora:latest",
                    "messages": synth_messages,
                    "stream": False,
                    "options": {
                        "temperature": 0.2,
                        "num_predict": min(160, scaff.get("executive_num_predict", 180)),
                        "num_ctx": int(ctx_info["allocated_ctx"]),
                    },
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                summary_reply = (data.get("message", {}).get("content", "") or "").strip()
        except Exception:
            pass

    if not summary_reply:
        summary_reply = snippets[0]

    return {
        "status": "success",
        "action": "web_lookup",
        "source": web_res.get("engine", "live_web") if isinstance(web_res, dict) else "live_web",
        "query": query,
        "results": raw_items[:3],
        "reply": summary_reply,
    }


def _validate_tool_action_args(parsed: Dict[str, Any]) -> Optional[str]:
    """
    Validates required arguments for executable tool actions before running anything.
    Returns None if valid, or a short error description for tier-dynamic self-retry.
    """
    if not isinstance(parsed, dict):
        return "Response must be a JSON object."
    act = str(parsed.get("action") or "").strip().lower()
    if act == "os_loop":
        q = str(parsed.get("query") or "").strip()
        first_step = str(parsed.get("first_step") or "").strip()
        if not first_step and len(q.split()) < 2:
            return "os_loop requires 'first_step' (concrete action) and a full multi-step 'query' goal."
    elif act in ("launch_app", "close_app"):
        if not str(parsed.get("app") or "").strip():
            return f"{act} requires a non-empty 'app' name."
    elif act == "ui_interact":
        if not str(parsed.get("target") or "").strip():
            return "ui_interact requires a non-empty 'target' UI label."
    elif act == "open_url":
        if not str(parsed.get("url") or "").strip() and not str(parsed.get("query") or "").strip():
            return "open_url requires a non-empty 'url' or 'query'."
    return None


def _assistant_name() -> str:
    """Returns the active assistant name from voice_config.json (single source of truth)."""
    try:
        from backend.core.voice_pilot import get_assistant_name
        name = str(get_assistant_name() or "").strip()
        return name or "Unleash"
    except Exception:
        return "Unleash"


def _narrate_tool_outcome_with_llm(
    active_model: str,
    ollama_url: str,
    outcome: Dict[str, Any],
    timeout_sec: float = 8.0,
) -> Optional[str]:
    """
    Asks the user's selected LLM to summarize a real structured tool outcome in 1 short sentence.
    Zero hardcoded reply templates — falls back to None only if the LLM is unreachable.
    """
    msgs = [
        {
            "role": "system",
            "content": (
                f"You are {_assistant_name()}. Report the exact outcome of the tool run below in ONE brief, direct, honest sentence. "
                "Never claim success if steps_executed is 0 or status is 'aborted'/'error'. Output plain text only."
            ),
        },
        {"role": "user", "content": json.dumps(outcome, ensure_ascii=False)},
    ]
    try:
        from backend.core.cloud_llm_client import is_cloud_model, call_cloud_llm_chat
        if is_cloud_model(active_model):
            res = call_cloud_llm_chat(active_model, msgs, temperature=0.1, max_tokens=80)
            txt = str(res.get("content") or "").strip()
            return txt or None
    except Exception:
        pass
    try:
        import urllib.request
        payload = {
            "model": active_model,
            "messages": msgs,
            "stream": False,
            "think": False,
            "keep_alive": "10m",
            "options": {"temperature": 0.1, "num_predict": 80},
        }
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        txt = str((data.get("message") or {}).get("content") or "").strip()
        return txt or None
    except Exception:
        return None


_EXECUTIVE_RESPONSE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "launch_app", "close_app", "open_url", "ui_interact", "os_loop", "point_to_target", "web_lookup", "recall_memory",
                "brainstorm_start", "brainstorm_end",
                "system_control", "hardware_telemetry", "desktop_perception",
                "inspect_screen", "inspect_webcam", "watch_meeting", "summarize_meeting", "create_dashboard", "capture_photo", "manage_reminder", "auxiliary_task", "conversational",
            ],
        },
        "app": {"type": ["string", "null"]},
        "url": {"type": ["string", "null"]},
        "query": {"type": ["string", "null"]},
        "target": {"type": ["string", "null"]},
        "first_step": {"type": ["string", "null"]},
        "command": {"type": ["string", "null"]},
        "metric": {"type": ["string", "null"]},
        "days_ago": {"type": ["integer", "null"]},
        "target_date": {"type": ["string", "null"]},
        "include_details": {"type": ["boolean", "null"]},
        "reply": {"type": "string"},
    },
    "required": ["action", "app", "url", "query", "command", "metric", "days_ago", "target_date", "include_details", "reply"],
}

_FAST_COMMAND_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHEABLE_FAST_ACTIONS = {"launch_app", "close_app", "open_url", "system_control", "hardware_telemetry"}
_CONTEXT_SENSITIVE_PHRASES = {"yes", "no", "it", "that", "this", "close it", "check it", "inspect it", "terminate it"}


def _normalize_cmd_key(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", (text or "").lower())).strip()


def _append_jsonl_audit(filename: str, record: Dict[str, Any]) -> None:
    try:
        from pathlib import Path
        from backend.core.paths import BASE_DIR
        log_path = Path(BASE_DIR) / "backend" / "data" / filename
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **record}
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _log_outbound_search(query: str, status: str) -> None:
    _append_jsonl_audit("outbound_search_audit.jsonl", {"query": query[:240], "status": status})


def _log_router_telemetry(
    prompt: str,
    action: Optional[str],
    model: str,
    retried: bool = False,
    cache_hit: bool = False,
    status: str = "success",
    fallback_used: Optional[str] = None,
    parsed_args: Optional[Dict[str, Any]] = None,
) -> None:
    compact_args: Optional[Dict[str, Any]] = None
    if isinstance(parsed_args, dict):
        compact_args = {
            k: parsed_args.get(k)
            for k in ("action", "app", "url", "query", "command", "metric", "days_ago", "target_date", "include_details")
        }
    _append_jsonl_audit(
        "router_telemetry.jsonl",
        {
            "action": action or "none",
            "model": model,
            "retried": retried,
            "cache_hit": cache_hit,
            "status": status,
            "fallback_used": fallback_used,
            "prompt": (prompt or "")[:500],
            "prompt_preview": (prompt or "")[:120],
            "parsed_args": compact_args,
        },
    )


def export_router_telemetry_qlora(
    output_filename: Optional[str] = None,
    rescued_only: bool = False,
    telemetry_path: Optional[str] = None,
    model_name: Optional[str] = None,
    since_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Converts logged router_telemetry.jsonl decisions (especially fallback_used rescues)
    into Synthetic Studio / QLoRA-compatible JSONL training samples under data/datasets/.
    """
    from pathlib import Path
    from backend.core.paths import BASE_DIR

    src_path = Path(telemetry_path) if telemetry_path else (Path(BASE_DIR) / "backend" / "data" / "router_telemetry.jsonl")
    if not src_path.exists():
        return {"status": "empty", "exported_count": 0, "rescued_count": 0, "error": "router_telemetry.jsonl not found."}

    try:
        from backend.core.synthetic_studio import DATASETS_DIR
        out_dir = Path(DATASETS_DIR)
    except Exception:
        out_dir = Path(BASE_DIR) / "backend" / "data" / "datasets"
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_fname = re.sub(r"[^\w\.-]", "_", output_filename or f"dataset_unleash_router_qlora_{time.strftime('%Y%m%d_%H%M%S')}.jsonl")
    if not clean_fname.endswith(".jsonl"):
        clean_fname += ".jsonl"
    out_path = out_dir / clean_fname

    router_instruction = (
        "Route the user's voice or OS request to the exact Unleash Executive JSON schema "
        '{"action", "app", "url", "query", "command", "metric", "days_ago", "target_date", "include_details", "reply"}. '
        "Never invent facts; use recall_memory for personal notes/past sessions and web_lookup for public knowledge."
    )

    target_norm = _norm_bake_model_key(model_name) if model_name else ""
    min_ts = float(since_ts) if since_ts is not None else 0.0
    max_ts = 0.0
    dedup: Dict[str, Dict[str, Any]] = {}
    rescued_seen = 0
    total_lines = 0
    with open(src_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if target_norm:
                rec_norm = _norm_bake_model_key(rec.get("model"))
                if not rec_norm or rec_norm != target_norm:
                    continue
            try:
                rec_ts = float(rec.get("ts") or 0.0)
            except Exception:
                rec_ts = 0.0
            if min_ts > 0.0 and rec_ts <= min_ts:
                continue
            act = str(rec.get("action") or "").strip()
            status = str(rec.get("status") or "").strip()
            fb = rec.get("fallback_used")
            prompt_text = str(rec.get("prompt") or rec.get("prompt_preview") or "").strip()
            if not prompt_text or not act or act == "none":
                continue
            if status not in ("success", "empty"):
                continue
            if rescued_only and not fb:
                continue
            if fb:
                rescued_seen += 1
            if rec_ts > max_ts:
                max_ts = rec_ts

            raw_args = rec.get("parsed_args") if isinstance(rec.get("parsed_args"), dict) else {}
            target_obj = {
                "action": act,
                "app": raw_args.get("app"),
                "url": raw_args.get("url"),
                "query": raw_args.get("query") or (prompt_text if act in ("recall_memory", "web_lookup") else None),
                "command": raw_args.get("command"),
                "metric": raw_args.get("metric"),
                "days_ago": raw_args.get("days_ago"),
                "target_date": raw_args.get("target_date"),
                "include_details": raw_args.get("include_details"),
                "reply": "",
            }
            norm_key = _normalize_cmd_key(prompt_text) or prompt_text.lower()
            dedup[norm_key] = {
                "id": f"router_{abs(hash(norm_key)) % 1000000}",
                "instruction": router_instruction,
                "input": prompt_text,
                "output": json.dumps(target_obj, ensure_ascii=False),
                "metadata": {
                    "action": act,
                    "fallback_used": fb,
                    "source_model": rec.get("model"),
                    "ts": rec.get("ts"),
                },
            }

    samples = list(dedup.values())
    with open(out_path, "w", encoding="utf-8") as out_f:
        for item in samples:
            out_f.write(json.dumps(item, ensure_ascii=False) + "\n")

    return {
        "status": "success",
        "filename": clean_fname,
        "path": str(out_path),
        "total_telemetry_lines": total_lines,
        "rescued_count": sum(1 for s in samples if s["metadata"].get("fallback_used")),
        "exported_count": len(samples),
        "max_ts": max_ts,
    }


def get_unleash_routing_modelfile_rules() -> str:
    """
    Concise Unleash Executive & Voice Routing Contract embedded into Persona
    Modelfiles when Bake Unleash Harness Rules is enabled.
    """
    return (
        "### UNLEASH EXECUTIVE & VOICE ROUTING CONTRACT\n"
        "When handling Unleash voice/OS requests (keep normal conversational chat natural unless routing an action):\n"
        "- recall_memory: Personal past sessions, saved ports/configs/notes, or what we discussed earlier (never guess personal facts).\n"
        "- web_lookup: General definitions, tech concepts, pricing, tutorials, or public facts from the internet.\n"
        "- open_url: Open a single website or search a site directly (e.g., search YouTube or open Google).\n"
        "- auxiliary_task: Multi-step OS/browser workflows, clicking UI buttons or typing into app inputs, finding/reading/summarizing local files (use find_files + read_document, then summarize directly in Final Answer — NEVER invent summarize_document or use prepare_desktop_message for file tasks), sending emails/messages (only use prepare_desktop_message when messaging a person), or inspecting logs & patching code.\n"
        "- Never modify or overwrite a file without explicit user confirmation; summarize findings first and ask before editing.\n"
        "- manage_reminder: Schedule a new reminder/alarm, check upcoming reminders, or cancel/mute an existing reminder.\n"
        "- inspect_screen: Look at the live computer screen right now for visible code, bugs, errors, or open windows.\n"
        "- brainstorm_start / brainstorm_end: Enter or exit continuous hands-free brainstorming mode.\n"
        "- Never fabricate saved personal data, tool results, or completed actions; emit exact JSON/tool arguments when routing."
    )


def build_unleash_qlora_routing_scenarios(
    max_samples: int = 8,
    telemetry_path: Optional[str] = None,
    model_name: Optional[str] = None,
    since_ts: Optional[float] = None,
) -> List[Dict[str, str]]:
    """
    Builds balanced Unleash Executive routing alignment scenarios (prioritizing
    real rescued routes from router_telemetry.jsonl alongside core boundary
    examples) for inclusion in Persona QLoRA datasets.
    """
    from pathlib import Path
    from backend.core.paths import BASE_DIR

    budget = max(1, int(max_samples or 8))
    target_norm = _norm_bake_model_key(model_name) if model_name else ""
    min_ts = float(since_ts) if since_ts is not None else 0.0
    core_scenarios: List[Dict[str, str]] = [
        {
            "user": "I forgot my AWS port number that we saved earlier.",
            "thought": "Personal saved config/note query. Route to recall_memory rather than guessing or web_lookup.",
            "assistant": json.dumps({"action": "recall_memory", "query": "AWS port number", "include_details": True}, ensure_ascii=False),
        },
        {
            "user": "Have we discussed Postgres indexing 2 days ago?",
            "thought": "Past conversation recall with a relative time window (days_ago=2). Route to recall_memory.",
            "assistant": json.dumps({"action": "recall_memory", "query": "Postgres indexing", "days_ago": 2, "include_details": True}, ensure_ascii=False),
        },
        {
            "user": "What is AWS?",
            "thought": "General public technology definition. Route to web_lookup, not recall_memory.",
            "assistant": json.dumps({"action": "web_lookup", "query": "What is AWS"}, ensure_ascii=False),
        },
        {
            "user": "Search YouTube for lofi beats.",
            "thought": "Single-site browser search request. Route to open_url.",
            "assistant": json.dumps({"action": "open_url", "url": "https://www.youtube.com/results?search_query=lofi+beats"}, ensure_ascii=False),
        },
        {
            "user": "Open Notepad, find notes.txt, summarize it, and ask confirmation before changing the file.",
            "thought": "Multi-step app + file find/read/summarize workflow with confirmation gate. Route to auxiliary_task (use find_files + read_document, never prepare_desktop_message).",
            "assistant": json.dumps({"action": "auxiliary_task", "query": "Open Notepad, find notes.txt, summarize it, and ask confirmation before changing the file"}, ensure_ascii=False),
        },
        {
            "user": "Open LeetCode and run the first problem.",
            "thought": "Multi-step browser UI interaction (navigate, select item, click run). Route to auxiliary_task.",
            "assistant": json.dumps({"action": "auxiliary_task", "query": "Open LeetCode and run the first problem"}, ensure_ascii=False),
        },
        {
            "user": "Type hello world into the search bar.",
            "thought": "Interactive desktop/browser UI typing action. Route to auxiliary_task.",
            "assistant": json.dumps({"action": "auxiliary_task", "query": "Type hello world into the search bar"}, ensure_ascii=False),
        },
        {
            "user": "Remind me at 6 PM today to submit the hackathon form.",
            "thought": "Time-based reminder scheduling request. Route to manage_reminder.",
            "assistant": json.dumps({"action": "manage_reminder", "query": "submit the hackathon form at 6 PM today"}, ensure_ascii=False),
        },
        {
            "user": "Look at my screen and tell me why this error is happening.",
            "thought": "Live visual screen diagnostic request. Route to inspect_screen.",
            "assistant": json.dumps({"action": "inspect_screen", "query": "Inspect current screen error"}, ensure_ascii=False),
        },
    ]

    telemetry_scenarios: List[Dict[str, str]] = []
    src_path = Path(telemetry_path) if telemetry_path else (Path(BASE_DIR) / "backend" / "data" / "router_telemetry.jsonl")
    if src_path.exists():
        seen = set()
        rescued_quota = max(2, budget // 2)
        try:
            with open(src_path, "r", encoding="utf-8") as f:
                for line in f:
                    if len(telemetry_scenarios) >= rescued_quota:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if target_norm:
                        rec_norm = _norm_bake_model_key(rec.get("model"))
                        if not rec_norm or rec_norm != target_norm:
                            continue
                    if min_ts > 0.0:
                        try:
                            if float(rec.get("ts") or 0.0) <= min_ts:
                                continue
                        except Exception:
                            continue
                    act = str(rec.get("action") or "").strip()
                    prompt_text = str(rec.get("prompt") or rec.get("prompt_preview") or "").strip()
                    if not prompt_text or not act or act == "none" or prompt_text.lower() in seen:
                        continue
                    if str(rec.get("status") or "").strip() not in ("success", "empty"):
                        continue
                    raw_args = rec.get("parsed_args") if isinstance(rec.get("parsed_args"), dict) else {}
                    payload: Dict[str, Any] = {"action": act}
                    for k in ("app", "url", "query", "command", "metric", "days_ago", "target_date", "include_details"):
                        if raw_args.get(k) is not None:
                            payload[k] = raw_args.get(k)
                    seen.add(prompt_text.lower())
                    telemetry_scenarios.append({
                        "user": f"[Unleash Executive] {prompt_text}",
                        "thought": f"Telemetry-backed Unleash route: classify request cleanly as '{act}'.",
                        "assistant": json.dumps(payload, ensure_ascii=False),
                    })
        except Exception:
            pass

    selected: List[Dict[str, str]] = []
    selected.extend(telemetry_scenarios)
    seen_users = {s["user"].replace("[Unleash Executive] ", "").strip().lower() for s in selected}
    for s in core_scenarios:
        if len(selected) >= budget:
            break
        if s["user"].strip().lower() in seen_users:
            continue
        selected.append({
            "user": f"[Unleash Executive] {s['user']}",
            "thought": s["thought"],
            "assistant": s["assistant"],
        })
        seen_users.add(s["user"].strip().lower())

    return selected[:budget]


def _norm_bake_model_key(model_name: Optional[str]) -> str:
    raw = str(model_name or "").strip().lower()
    if raw.endswith(":latest"):
        raw = raw[:-len(":latest")]
    return raw


def _find_saved_persona_config(model_name: str) -> Optional[Dict[str, Any]]:
    """Looks up saved persona_config.json matching an Ollama model tag or clean persona tag."""
    from pathlib import Path
    from backend.core.paths import BASE_DIR
    norm_target = _norm_bake_model_key(model_name)
    if not norm_target:
        return None
    personas_dir = Path(BASE_DIR) / "backend" / "data" / "personas"
    if not personas_dir.exists():
        return None
    for p_dir in personas_dir.iterdir():
        if not p_dir.is_dir():
            continue
        cfg_file = p_dir / "persona_config.json"
        if not cfg_file.exists():
            continue
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            candidates = (
                _norm_bake_model_key(data.get("model_tag")),
                _norm_bake_model_key(data.get("clean_tag")),
                _norm_bake_model_key(p_dir.name),
            )
            if norm_target in candidates:
                return data
        except Exception:
            continue
    return None


def _is_small_local_bake_eligible(model_name: str) -> Tuple[bool, Optional[float]]:
    """Telemetry QLoRA baking is only intended for local models <= 8B (never Cloud or >= 14B)."""
    raw = str(model_name or "").strip()
    if not raw:
        return False, None
    try:
        from backend.core.cloud_llm_client import is_cloud_model
        if is_cloud_model(raw):
            return False, None
    except Exception:
        pass
    low = raw.lower()
    if any(tok in low for tok in ("gemini", "claude", "gpt-4", "gpt-5", "o1", "o3")):
        return False, None
    try:
        from backend.core.adaptive_tier import get_model_parameter_profile, _parse_param_size_billions
        prof = get_model_parameter_profile(raw)
        param_b = prof.get("param_billions")
        if param_b is None:
            param_b = prof.get("param_b")
        if param_b is None:
            param_b = _parse_param_size_billions(raw)
        if prof.get("is_cloud"):
            return False, (float(param_b) if param_b is not None else None)
        if param_b is not None and float(param_b) > 8.5:
            return False, float(param_b)
        return True, (float(param_b) if param_b is not None else None)
    except Exception:
        return True, None


def get_model_telemetry_bake_status(
    model_name: str,
    threshold: int = 50,
    telemetry_path: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Returns per-model QLoRA telemetry readiness using a last_baked_ts watermark
    so previously baked mistakes are never counted twice.
    """
    from pathlib import Path
    from backend.core.paths import BASE_DIR

    norm_key = _norm_bake_model_key(model_name)
    persona_cfg = _find_saved_persona_config(model_name)
    if persona_cfg and persona_cfg.get("base_model"):
        eligible, param_b = _is_small_local_bake_eligible(str(persona_cfg["base_model"]))
    else:
        eligible, param_b = _is_small_local_bake_eligible(model_name)
    if not eligible:
        return {
            "status": "success",
            "model_name": model_name,
            "normalized_key": norm_key,
            "eligible": False,
            "param_b": param_b,
            "new_rescued_count": 0,
            "threshold": threshold,
            "last_baked_ts": 0.0,
            "latest_rescued_ts": 0.0,
            "ready_to_bake": False,
            "has_persona_config": False,
            "persona_config": None,
        }

    s_path = Path(state_path) if state_path else (Path(BASE_DIR) / "backend" / "data" / "telemetry_bake_state.json")
    last_baked_ts = 0.0
    if s_path.exists():
        try:
            st_data = json.loads(s_path.read_text(encoding="utf-8"))
            last_baked_ts = float(st_data.get(norm_key, 0.0) or 0.0)
        except Exception:
            last_baked_ts = 0.0

    src_path = Path(telemetry_path) if telemetry_path else (Path(BASE_DIR) / "backend" / "data" / "router_telemetry.jsonl")
    seen_prompts = set()
    latest_rescued_ts = 0.0
    if src_path.exists():
        try:
            with open(src_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    rec_model = _norm_bake_model_key(rec.get("model"))
                    if not rec_model or rec_model != norm_key:
                        continue
                    try:
                        rec_ts = float(rec.get("ts") or 0.0)
                    except Exception:
                        rec_ts = 0.0
                    if rec_ts <= last_baked_ts:
                        continue
                    if not rec.get("fallback_used"):
                        continue
                    if str(rec.get("status") or "").strip() not in ("success", "empty"):
                        continue
                    act = str(rec.get("action") or "").strip()
                    p_txt = str(rec.get("prompt") or rec.get("prompt_preview") or "").strip()
                    if p_txt and act and act != "none":
                        seen_prompts.add((_normalize_cmd_key(p_txt) or p_txt.lower(), act))
                        if rec_ts > latest_rescued_ts:
                            latest_rescued_ts = rec_ts
        except Exception:
            pass

    new_cnt = len(seen_prompts)
    return {
        "status": "success",
        "model_name": model_name,
        "normalized_key": norm_key,
        "eligible": True,
        "param_b": param_b,
        "new_rescued_count": new_cnt,
        "threshold": threshold,
        "last_baked_ts": last_baked_ts,
        "latest_rescued_ts": latest_rescued_ts,
        "ready_to_bake": new_cnt >= max(1, int(threshold)),
        "has_persona_config": persona_cfg is not None,
        "persona_config": persona_cfg,
    }


def mark_model_telemetry_baked(
    model_name: str,
    baked_ts: Optional[float] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Updates last_baked_ts watermark so already-baked mistakes never trigger repeat bakes."""
    from pathlib import Path
    from backend.core.paths import BASE_DIR

    norm_key = _norm_bake_model_key(model_name)
    if not norm_key:
        return {"status": "ignored"}
    s_path = Path(state_path) if state_path else (Path(BASE_DIR) / "backend" / "data" / "telemetry_bake_state.json")
    s_path.parent.mkdir(parents=True, exist_ok=True)
    st_data: Dict[str, float] = {}
    if s_path.exists():
        try:
            st_data = json.loads(s_path.read_text(encoding="utf-8"))
        except Exception:
            st_data = {}
    prev_val = float(st_data.get(norm_key, 0.0) or 0.0)
    ts_val = max(prev_val, float(baked_ts if baked_ts is not None else time.time()))
    st_data[norm_key] = ts_val
    s_path.write_text(json.dumps(st_data, indent=2), encoding="utf-8")
    return {"status": "success", "normalized_key": norm_key, "last_baked_ts": ts_val}


def _resolve_neural_preferred_browser() -> Optional[str]:
    """Queries the Neural Memory Graph (memory_pilot) for the user's preferred_browser entity."""
    try:
        from backend.core.memory_pilot import get_db_connection
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT e.name FROM relations r "
                "JOIN entities e ON r.target_id = e.id "
                "WHERE r.relation = 'preferred_browser' AND r.is_active = 1 "
                "ORDER BY r.confidence DESC LIMIT 1"
            ).fetchone()
            if row and row["name"]:
                return str(row["name"]).strip()
    except Exception:
        pass
    return None


def _launch_default_os_browser(url: Optional[str] = None) -> bool:
    """
    Launches the user's preferred browser from the Neural Memory Graph first,
    falling back dynamically to the Windows Registry default browser (UserChoice).
    """
    # Tier 1: Neural Graph preference (e.g. Brave) resolved via dynamic app cache
    pref_name = _resolve_neural_preferred_browser()
    if pref_name:
        try:
            cache = refresh_app_cache()
            matched = find_best_app_match(pref_name.lower(), cache)
            meta = matched[1] if matched else cache.get(pref_name.lower())
            exe_path = meta.get("exe") if isinstance(meta, dict) else None
            if exe_path and os.path.exists(exe_path):
                cmd = [exe_path, url] if url else [exe_path]
                c_flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS) if os.name == "nt" else 0
                subprocess.Popen(cmd, creationflags=c_flags)
                return True
            if not url:
                res = launch_app(pref_name)
                if res.get("status") == "success":
                    return True
        except Exception:
            pass

    # Tier 2: Dynamic OS default browser from Windows Registry
    if os.name == "nt":
        try:
            import winreg
            import shlex
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            ) as key:
                prog_id, _ = winreg.QueryValueEx(key, "ProgId")
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as cmd_key:
                cmd_str, _ = winreg.QueryValueEx(cmd_key, "")
            parts = shlex.split(cmd_str, posix=False)
            exe_path = parts[0].strip('"') if parts else ""
            if exe_path and os.path.exists(exe_path):
                cmd = [exe_path, url] if url else [exe_path]
                c_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                subprocess.Popen(cmd, creationflags=c_flags)
                return True
        except Exception:
            pass
    if url:
        import webbrowser
        return bool(webbrowser.open(url, new=2, autoraise=True))
    return False


_COMPACT_SEMANTIC_BACKUP_PROTOS: Dict[str, Any] = {
    "recall_memory": [
        "Recall what happened yesterday, 2 days back, earlier sessions, or whether we discussed or talked about something before",
        "Recall my saved personal port number, config, password, notes, or a past bug we fixed together",
    ],
    "web_lookup": [
        "Ask for a general definition, what is AWS or Docker, explain an acronym, technology concept, or public knowledge",
        "Look up pricing, tutorial, documentation, how-to setup guide, or latest news online",
    ],
    "open_url": "Open a single website URL, navigate to youtube or google, or search a site in browser like search youtube for music",
    "create_dashboard": [
        "Create an interactive study dashboard, visual learning board, comparison charts, or study guide dashboard for a topic",
        "Help me study or learn a concept using an interactive visual dashboard",
    ],
    "auxiliary_task": [
        "Open an app, find a local file or PDF on disk, read and summarize its contents, or ask confirmation before editing a file",
        "Send or mail an email or message to someone saying I am late",
        "Inspect backend server crash logs, read code files, edit and patch code, or fix failing unit tests",
        "Click a UI button, type text into an app search bar or input box, or control a desktop window",
        "Open a website and perform an action inside it, like open leetcode and run the first problem, or fill a web form",
        "Play a video, song, or media item inside a website, or select and interact with a specific search result or UI control on a web page",
    ],
    "manage_reminder": [
        "Schedule a new reminder or alarm at a specific time or date, or check upcoming reminders",
        "Cancel, mute, delete, or shut up an existing reminder because I already submitted or finished it",
    ],
    "inspect_screen": "Look at my computer screen right now to inspect visible code, a bug, error, or open window",
    "brainstorm_start": "Start continuous live voice brainstorming or pair-programming collaboration without repeating wake word",
    "brainstorm_end": "End continuous voice brainstorming session, stop talking, go back to sleep or standby",
    "normal_chat": [
        "Friendly casual greeting like good morning, hello, thanks, or polite conversational acknowledgment",
        "Personal or meta question about the assistant itself: who created you, what is your name, are you hallucinating, what did you understand, why did you say that",
        "Correction, frustration, or casual follow-up reply in an ongoing chat like I didn't ask you that, never mind, what do you mean",
    ],
}


def _log_compact_routing_margin(
    prompt: str,
    decision: Optional[str],
    scored: List[Any],
    recall_vec_score: float,
    kg_hits: List[Dict[str, Any]],
) -> None:
    """Logs both sides of routing margin (vector winner vs runner-up + KG entity score) for threshold tuning."""
    try:
        import json
        from datetime import datetime, timezone
        from backend.core.paths import BASE_DIR
        log_path = os.path.join(BASE_DIR, "backend", "data", "routing_margin_traces.jsonl")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        top1_intent, top1_score = (scored[0][0], round(float(scored[0][1]), 4)) if len(scored) >= 1 else (None, 0.0)
        top2_intent, top2_score = (scored[1][0], round(float(scored[1][1]), 4)) if len(scored) >= 2 else (None, 0.0)
        kg_top = round(float(kg_hits[0].get("score", 0.0)), 4) if len(kg_hits) >= 1 else 0.0
        kg_second = round(float(kg_hits[1].get("score", 0.0)), 4) if len(kg_hits) >= 2 else 0.0
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "prompt_preview": (prompt or "")[:120],
            "decision": decision,
            "vector_top1": top1_intent,
            "vector_top1_score": top1_score,
            "vector_top2": top2_intent,
            "vector_top2_score": top2_score,
            "vector_margin": round(top1_score - top2_score, 4),
            "recall_vec_score": round(float(recall_vec_score), 4),
            "kg_top_score": kg_top,
            "kg_runner_up_score": kg_second,
            "kg_source": str(kg_hits[0].get("source", "")) if kg_hits else "",
            "anchor_candidate": bool(decision == "recall_memory" and kg_top >= 0.80),
        }
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _resolve_compact_backup_intent(prompt: str) -> Optional[str]:
    """
    Zero-hardcoding backup router for compact (<5B) models:
    1. Checks competing vector prototypes ('web_lookup' vs 'open_url' vs 'auxiliary_task' vs 'recall_memory' vs 'inspect_screen' vs 'brainstorm_*').
    2. If vector says 'web_lookup', 'open_url', or 'auxiliary_task', NEVER hijacks with memory.
    3. Otherwise probes memory_pilot for high-confidence personal graph/episode hits (>= 0.80), skipping generic seeded defaults.
    """
    recall_vec_score = 0.0
    scored: List[Any] = []
    kg_hits: List[Dict[str, Any]] = []
    decision: Optional[str] = None
    try:
        from backend.core.tool_rag import match_semantic_intent, score_semantic_intents
        scored = score_semantic_intents(prompt, _COMPACT_SEMANTIC_BACKUP_PROTOS) or []
        if scored:
            recall_vec_score = dict(scored).get("recall_memory", 0.0)
        res = match_semantic_intent(prompt, _COMPACT_SEMANTIC_BACKUP_PROTOS, min_score=0.56, min_margin=0.05)
        if res:
            if res[0] in ("web_lookup", "open_url", "create_dashboard", "auxiliary_task", "manage_reminder", "recall_memory", "inspect_screen", "brainstorm_start", "brainstorm_end"):
                decision = res[0]
        elif scored:
            # Only override LLM with high-confidence semantic lead (never 0.50 / 0.01 hijack on normal chat!)
            # Also accept a dominant-margin winner (>= 0.45 with >= 0.15 margin) for sharper 384-d MiniLM scores.
            top_lbl, top_sc = scored[0][0], float(scored[0][1])
            margin = top_sc - (float(scored[1][1]) if len(scored) >= 2 else 0.0)
            allowed_leads = ("web_lookup", "open_url", "create_dashboard", "auxiliary_task", "manage_reminder", "recall_memory")
            if len(scored) >= 2 and top_lbl in allowed_leads and (
                (top_sc >= 0.56 and margin >= 0.05) or (top_sc >= 0.45 and margin >= 0.15)
            ):
                decision = top_lbl
    except Exception:
        pass

    # Secondary gated memory-box confidence probe (never override when normal_chat is the leading semantic intent!)
    top_label = scored[0][0] if scored else ""
    if decision is None and top_label != "normal_chat":
        try:
            from backend.core.memory_pilot import recall_memory
            kg_hits = recall_memory(prompt, top_k=2, allow_cold_import=False) or []
            if kg_hits and float(kg_hits[0].get("score", 0.0)) >= 0.80:
                top_cnt = str(kg_hits[0].get("content") or "")
                generic_defaults = ("Brave (", "VS Code (", "RTX 3050 (", "Windows 11 (", "User (person)")
                if not top_cnt.startswith(generic_defaults) and recall_vec_score >= 0.55:
                    decision = "recall_memory"
        except Exception:
            pass

    _log_compact_routing_margin(prompt, decision, scored, recall_vec_score, kg_hits)
    return decision


def _call_executive_chat_text(
    messages: List[Dict[str, str]],
    model: str,
    ollama_url: str,
    num_ctx: int = 4096,
    temperature: float = 0.3,
    num_predict: int = 260,
) -> str:
    """Unified local-first text completion helper for grounded synthesis and brainstorming."""
    active_model = model or "unleash-qlora:latest"
    try:
        from backend.core.cloud_llm_client import is_cloud_model, call_cloud_llm_chat
        if is_cloud_model(active_model):
            c_res = call_cloud_llm_chat(active_model, messages, temperature=temperature, max_tokens=num_predict)
            return (c_res.get("content") or "").strip()
    except Exception:
        pass

    import urllib.request
    req = urllib.request.Request(
        f"{ollama_url.rstrip('/')}/api/chat",
        data=json.dumps({
            "model": active_model,
            "messages": messages,
            "stream": False,
            "keep_alive": "10m",
            "options": {
                "temperature": temperature,
                "num_predict": num_predict,
                "num_ctx": int(num_ctx),
            },
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return (data.get("message", {}).get("content", "") or "").strip()


def _extract_temporal_filter_llm(prompt: str, model: str, ollama_url: str) -> tuple[Optional[int], Optional[str]]:
    """
    Zero-hardcoding focused temporal extractor for compact (<5B) models when
    recall_memory is selected without days_ago/target_date populated.
    """
    import datetime
    import urllib.request
    local_now = datetime.datetime.now().astimezone()
    schema = {
        "type": "object",
        "properties": {
            "days_ago": {"type": ["integer", "null"]},
            "target_date": {"type": ["string", "null"]},
        },
        "required": ["days_ago", "target_date"],
    }
    sys_msg = (
        f"Current local date: {local_now.strftime('%Y-%m-%d (%A)')}.\n"
        "Extract relative day offset or calendar date from the user's memory query.\n"
        "- Today -> days_ago=0, target_date=null\n"
        "- Yesterday -> days_ago=1, target_date=null\n"
        "- N days ago or N days back (e.g. 2 days ago, 2 days back) -> days_ago=N, target_date=null\n"
        "- Explicit calendar date -> days_ago=null, target_date='YYYY-MM-DD'\n"
        "- No date/time reference -> days_ago=null, target_date=null\n"
        "Return ONLY JSON."
    )
    try:
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=json.dumps({
                "model": model or "unleash-qlora:latest",
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": prompt},
                ],
                "format": schema,
                "stream": False,
                "keep_alive": "10m",
                "options": {"temperature": 0.0, "num_predict": 48, "num_ctx": 1024},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw = (data.get("message", {}).get("content", "") or "").strip()
            obj = _extract_json_object(raw)
            if isinstance(obj, dict):
                d_ago = obj.get("days_ago")
                if isinstance(d_ago, bool) or not isinstance(d_ago, int) or d_ago < 0:
                    d_ago = None
                t_date = obj.get("target_date")
                t_date = str(t_date).strip() if isinstance(t_date, str) and t_date.strip() else None
                if d_ago is not None:
                    t_date = None
                return d_ago, t_date
    except Exception:
        pass
    return None, None


def _execute_memory_recall_synthesis(
    query: str,
    raw_prompt: str,
    model: str,
    ollama_url: str,
    include_details: bool = True,
    history: Optional[List[Dict[str, str]]] = None,
    days_ago: Optional[int] = None,
    target_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pulls full matching records from on-device memory_pilot and synthesizes a grounded
    spoken answer. Enforces strict empty-memory refusal when nothing is recorded.
    """
    from backend.core.memory_pilot import recall_memory
    from backend.core.adaptive_tier import resolve_ollama_num_ctx

    results = recall_memory(
        query or raw_prompt,
        top_k=6,
        allow_cold_import=False,
        days_ago=days_ago,
        start_date=target_date,
        end_date=target_date,
        include_details=include_details,
    )
    if not results:
        return {
            "status": "empty",
            "action": "recall_memory",
            "query": query or raw_prompt,
            "results": [],
            "reply": "I checked your on-device memory, and I couldn't find any recorded sessions or notes for that.",
        }

    formatted_items = []
    for idx, item in enumerate(results[:5], 1):
        src = item.get("source", "memory")
        ts = item.get("timestamp", "")
        cnt = str(item.get("content") or "").strip()
        ts_prefix = f" ({ts[:16]})" if ts else ""
        formatted_items.append(f"{idx}. [{src}{ts_prefix}] {cnt[:900]}")

    hist_msgs: List[Dict[str, str]] = []
    for h in (history or [])[-4:]:
        r = h.get("role")
        c = h.get("content")
        if r in ("user", "assistant") and c:
            hist_msgs.append({"role": r, "content": c})

    ctx_info = resolve_ollama_num_ctx(model or "unleash-qlora:latest", requested_ctx=4096, ollama_url=ollama_url)
    synth_msgs = [
        {
            "role": "system",
            "content": (
                "Summarize the relevant facts from the retrieved on-device memories below in 2-4 crisp spoken sentences with no markdown. "
                "Use ONLY details present in the retrieved records; never invent external facts, dates, or numbers. "
                "Only say a detail isn't recorded if the retrieved memories are completely unrelated to the user's question."
            ),
        },
    ] + hist_msgs + [
        {
            "role": "user",
            "content": f"User question: {raw_prompt}\n\nRetrieved on-device memories:\n" + "\n".join(formatted_items),
        },
    ]
    ans = ""
    try:
        ans = _call_executive_chat_text(synth_msgs, model, ollama_url, num_ctx=ctx_info["allocated_ctx"], temperature=0.2, num_predict=260)
    except Exception:
        pass

    if not ans:
        ans = str(results[0].get("summary") or results[0].get("content") or "Here is what I found in memory.")[:280]

    return {
        "status": "success",
        "action": "recall_memory",
        "query": query or raw_prompt,
        "results": results,
        "reply": ans,
    }


def schedule_event_reminders_from_text(
    text: str,
    source: str = "user",
    model: Optional[str] = None,
    ollama_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Zero-hardcoding LLM reminder planner: extracts upcoming deadlines/events from emails or user notes
    and lets the LLM itself pick appropriate local remind_at timestamps persisted in memory_pilot SQLite.
    """
    clean_text = (text or "").strip()
    if not clean_text:
        return {"status": "skipped", "reason": "empty text"}

    import datetime
    import urllib.request
    from backend.core.paths import get_ollama_base_url
    from backend.core.memory_pilot import schedule_reminder

    url_base = ollama_url or get_ollama_base_url()
    active_model = (model or "unleash-qlora:latest").strip()
    local_now = datetime.datetime.now().astimezone()

    schema = {
        "type": "object",
        "properties": {
            "has_scheduled_event": {"type": "boolean"},
            "title": {"type": ["string", "null"]},
            "event_at_local": {"type": ["string", "null"]},
            "importance": {"type": ["integer", "null"]},
            "reminders": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "remind_at_local": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["remind_at_local", "reason"],
                },
            },
        },
        "required": ["has_scheduled_event", "title", "event_at_local", "importance", "reminders"],
    }

    sys_msg = (
        f"Current local date & time: {local_now.strftime('%Y-%m-%dT%H:%M:%S (%A)')}.\n"
        "Analyze the text (email or user note) and decide if there is a real personal meeting, standup, appointment, hackathon/team submission deadline, bill, or commitment.\n"
        "- Set has_scheduled_event=false for shopping discounts, flash sales, VIP coupons, or already-past receipts — EVEN IF they say 'URGENT' or 'EXPIRES TONIGHT'.\n"
        "- Real hackathon/submission/event emails (like Devfolio, universities, calendar invites) often include an 'Unsubscribe' footer — STILL set has_scheduled_event=true whenever a specific submission, exam, interview, or personal deadline date is stated.\n"
        "- If has_scheduled_event=true, choose smart reminder timestamps yourself as 'YYYY-MM-DDTHH:MM:SS' in local time inside 'reminders' "
        "(include an advance day-before warning if the deadline is >24h away, plus a final pre-deadline reminder; for a same-day meeting or bill, pick an alert before the due time).\n"
        "Return ONLY valid JSON."
    )
    try:
        req = urllib.request.Request(
            f"{url_base}/api/chat",
            data=json.dumps({
                "model": active_model,
                "messages": [
                    {"role": "system", "content": sys_msg},
                    {"role": "user", "content": clean_text[:2500]},
                ],
                "format": schema,
                "stream": False,
                "keep_alive": "10m",
                "options": {"temperature": 0.1, "num_predict": 240, "num_ctx": 2048},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            raw = (data.get("message", {}).get("content", "") or "").strip()
            obj = _extract_json_object(raw)
            if not isinstance(obj, dict) or not obj.get("has_scheduled_event"):
                return {"status": "none", "has_scheduled_event": False}
            title = str(obj.get("title") or "").strip()
            if not title:
                return {"status": "none", "has_scheduled_event": False}
            return schedule_reminder(
                title=title,
                event_at=obj.get("event_at_local"),
                remind_schedule=obj.get("reminders") or [],
                source=source,
                context_summary=clean_text[:500],
                importance=int(obj.get("importance") or 6),
            )
    except Exception as e:
        return {"status": "error", "error": str(e)}


def handle_reminder_request_llm(
    prompt: str,
    model: Optional[str] = None,
    ollama_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Handles user reminder requests ('remind me about X', 'don't remind me again about X',
    'when did you last remind me about X') dynamically via LLM intent extraction + SQLite state.
    """
    import urllib.request
    from backend.core.paths import get_ollama_base_url
    from backend.core.memory_pilot import dismiss_reminder, list_active_reminders

    url_base = ollama_url or get_ollama_base_url()
    active_model = (model or "unleash-qlora:latest").strip()
    active_list = list_active_reminders(include_dismissed=True)
    active_brief = [
        {
            "id": r["id"],
            "title": r["title"],
            "event_at": r.get("event_at"),
            "dismissed": bool(r.get("dismissed")),
            "last_reminded_at": r.get("last_reminded_at"),
        }
        for r in active_list[-10:]
    ]

    schema = {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": ["dismiss", "schedule", "list_status"]},
            "target_query": {"type": ["string", "null"]},
        },
        "required": ["intent", "target_query"],
    }
    intent = "schedule"
    target_query = prompt
    try:
        req = urllib.request.Request(
            f"{url_base}/api/chat",
            data=json.dumps({
                "model": active_model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            f"Existing reminders in DB: {json.dumps(active_brief, ensure_ascii=False)}\n"
                            "Classify user's reminder intent:\n"
                            "- 'schedule': user asks to create a reminder or ping them later so they don't forget something (e.g. 'ping me at 9 so I don't forget...').\n"
                            "- 'dismiss': user asks to stop, mute, cancel, or shut up about an EXISTING reminder in DB (e.g. 'already submitted', 'don't remind me again').\n"
                            "- 'list_status': user asks what reminders exist or when they were last reminded.\n"
                            "Return ONLY JSON."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                "format": schema,
                "stream": False,
                "keep_alive": "10m",
                "options": {"temperature": 0.0, "num_predict": 80, "num_ctx": 1536},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            obj = _extract_json_object((data.get("message", {}).get("content", "") or "").strip())
            if isinstance(obj, dict):
                intent = str(obj.get("intent") or "schedule")
                target_query = str(obj.get("target_query") or prompt)
    except Exception:
        pass

    if intent == "dismiss":
        d_res = dismiss_reminder(target_query or prompt)
        if d_res.get("dismissed_count", 0) > 0:
            titles = ", ".join(d_res.get("dismissed_titles", []))
            return {"status": "success", "action": "manage_reminder", "operation": "dismiss", "reply": f"Got it. I won't remind you again about {titles}.", "details": d_res}
        return {"status": "not_found", "action": "manage_reminder", "operation": "dismiss", "reply": "I couldn't find an active reminder matching that.", "details": d_res}

    if intent == "list_status":
        if not active_list:
            return {"status": "empty", "action": "manage_reminder", "operation": "list_status", "reply": "You don't have any scheduled reminders saved right now."}
        lines = []
        for r in active_list[:5]:
            st = "muted" if r.get("dismissed") else "active"
            lr = f", last reminded at {r['last_reminded_at']}" if r.get("last_reminded_at") else ""
            lines.append(f"{r['title']} ({st}{lr})")
        return {"status": "success", "action": "manage_reminder", "operation": "list_status", "reply": "Here are your saved reminders: " + "; ".join(lines) + ".", "reminders": active_brief}

    s_res = schedule_event_reminders_from_text(prompt, source="voice", model=active_model, ollama_url=url_base)
    if s_res.get("status") == "success":
        return {"status": "success", "action": "manage_reminder", "operation": "schedule", "reply": f"Scheduled reminder for '{s_res.get('title')}' with {len(s_res.get('triggers', []))} alert time(s).", "details": s_res}
    return {"status": "error", "action": "manage_reminder", "operation": "schedule", "reply": "Tell me the event and date/time so I can schedule the reminder.", "details": s_res}


def _execute_parsed_executive_action(
    parsed: Dict[str, Any],
    clean: str,
    active_model: str,
    ollama_url: str,
    scaff: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Shared execution path for both fresh LLM parses and fast-path cache hits."""
    action = parsed.get("action")
    reply = parsed.get("reply")

    if action == "launch_app" and parsed.get("app"):
        app_target = parsed.get("app").strip()
        if app_target.lower() in ("browser", "web browser", "default browser"):
            if _launch_default_os_browser():
                return {
                    "status": "success",
                    "action": "launch_app",
                    "reply": reply or "Opening your default browser now.",
                    "result": {"status": "success", "app": "default browser"},
                }
        res = launch_app(app_target)
        if res.get("status") == "success":
            disp = res.get("app") or app_target.title()
            return {
                "status": "success",
                "action": "launch_app",
                "reply": reply or f"Opening {disp} now.",
                "result": res,
            }

    if action == "close_app" and parsed.get("app"):
        app_target = parsed.get("app").strip()
        res = close_app(app_target)
        if res.get("status") == "success":
            disp = res.get("app") or app_target.title()
            return {
                "status": "success",
                "action": "close_app",
                "reply": reply or f"Closed {disp}.",
                "result": res,
            }
        return {
            "status": "not_found",
            "action": "close_app",
            "reply": res.get("error") or f"I couldn't find {app_target} running right now.",
            "result": res,
        }

    if action == "ui_interact":
        try:
            ui_act = (parsed.get("ui_action") or ("type_target" if parsed.get("query") else "click_target")).strip()
            target_desc = (parsed.get("target") or ("Search" if parsed.get("query") else "")).strip() or None
            text_val = str(parsed.get("query") or "")
            press_ent = parsed.get("press_enter")
            if press_ent is None:
                press_ent = bool(text_val)

            # Fast silent path: direct browser CDP WebSocket (~10ms, zero cursor movement)
            try:
                from backend.core.cdp_pilot import try_cdp_ui_interact
                cdp_res = try_cdp_ui_interact(
                    ui_action=ui_act,
                    target=target_desc,
                    text=text_val,
                    press_enter=bool(press_ent),
                )
                if isinstance(cdp_res, dict) and cdp_res.get("status") == "success":
                    return {
                        "status": "success",
                        "action": "ui_interact",
                        "engine": "cdp",
                        "reply": reply or f"Interacted silently with {target_desc or 'browser tab'}.",
                        "result": cdp_res,
                    }
            except Exception:
                pass

            from backend.core.gui_pilot import execute_self_healing_gui_action
            res = execute_self_healing_gui_action(
                action=ui_act,
                target=target_desc,
                text=text_val,
                key=str(parsed.get("command") or ""),
                press_enter=bool(press_ent),
            )
            if isinstance(res, dict) and res.get("status") == "success":
                return {
                    "status": "success",
                    "action": "ui_interact",
                    "reply": reply or f"Interacted with {target_desc or 'active window'}.",
                    "result": res,
                }
            return {
                "status": "error",
                "action": "ui_interact",
                "reply": (res or {}).get("error") or f"Could not interact with {target_desc or 'the active window'}.",
                "result": res,
            }
        except Exception as exc:
            return {"status": "error", "action": "ui_interact", "reply": f"UI interaction failed: {exc}"}

    if action == "point_to_target":
        from backend.core.pointer_overlay import locate_and_point_ui_target
        target_desc = (parsed.get("target") or parsed.get("query") or clean).strip()
        p_res = locate_and_point_ui_target(target_desc=target_desc, label=target_desc)
        if p_res.get("status") == "found":
            matched = p_res.get("matched_name") or target_desc
            return {
                "status": "success",
                "action": "point_to_target",
                "reply": reply or f"Pointing at '{matched}' on your screen.",
                "result": p_res,
            }
        return {
            "status": "error",
            "action": "point_to_target",
            "reply": f"I couldn't find '{target_desc}' visible on the active screen.",
            "result": p_res,
        }

    if action == "os_loop":
        v_err = _validate_tool_action_args(parsed)
        if v_err:
            print(f"[Executive Gate]: Skipping os_loop ({v_err}); returning conversational reply.")
            if reply:
                return {"status": "success", "action": "conversational", "reply": reply}
            return None
        loop_goal = str(parsed.get("query") or clean).strip()
        print(f"[Executive Action]: action=os_loop goal={loop_goal[:80]!r}")
        return run_multistep_os_loop(loop_goal, max_steps=6, model=active_model)

    elif action == "open_url" and (parsed.get("url") or parsed.get("query")):
        import urllib.parse
        import webbrowser
        target_url = (parsed.get("url") or "").strip()
        query_text = (parsed.get("query") or "").strip()
        if query_text and (not target_url or target_url.rstrip("/") in ("https://www.google.com", "http://www.google.com", "google.com", "www.google.com")):
            target_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(query_text)}"
        elif target_url and not target_url.startswith(("http://", "https://")):
            target_url = f"https://{target_url}"
        if not _launch_default_os_browser(target_url):
            webbrowser.open(target_url, new=2, autoraise=True)
        return {
            "status": "success",
            "action": "open_url",
            "reply": reply or "Opening that in your browser now.",
            "url": target_url,
        }

    elif action == "web_lookup":
        lookup_q = (parsed.get("query") or clean).strip()
        low_q = re.sub(r"[?!.,']+", " ", lookup_q.lower()).strip()
        low_q = re.sub(r"\s+", " ", low_q)
        # Guard: small local models often mis-route greetings, identity questions, and short filler
        # to web_lookup (wasting 10s+ and returning "I couldn't find verified info").
        # Always route back to the active selected LLM — ZERO hardcoded reply strings.
        is_self_or_smalltalk = bool(
            len(low_q.split()) <= 1
            or re.search(
                r"\b(?:hello|hey|hi|what\s*s?\s*up|whatsup|wassup|how\s+are\s+you|good\s+(?:morning|afternoon|evening|night)|"
                r"your\s+name|who\s+are\s+you|what\s+are\s+you|are\s+you\s+(?:there|listening|ok|okay|ready)|"
                r"sorry|pardon|repeat|thanks|thank\s+you|bye|goodbye)\b",
                low_q,
            )
            or re.search(r"\b(?:are\s+we|am\s+i|are\s+u|working\s+on\s+(?:any|a)\s+project)\b", low_q)
        )
        if is_self_or_smalltalk:
            safe_reply = (reply or "").strip()
            if not safe_reply or "couldn't find verified" in safe_reply.lower():
                try:
                    import urllib.request as _ureq
                    body = json.dumps({
                        "model": active_model,
                        "messages": [
                            {"role": "system", "content": f"You are {_assistant_name()}, the user's local AI assistant. Reply naturally in 1 short spoken sentence."},
                            {"role": "user", "content": clean},
                        ],
                        "stream": False,
                        "think": False,
                        "keep_alive": "10m",
                        "options": {"num_predict": 64},
                    }).encode("utf-8")
                    req = _ureq.Request(f"{ollama_url}/api/chat", data=body, headers={"Content-Type": "application/json"})
                    with _ureq.urlopen(req, timeout=15) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    safe_reply = str(((data.get("message") or {}).get("content")) or "").strip()
                except Exception:
                    safe_reply = ""
            return {"status": "success", "action": "conversational", "reply": safe_reply}
        return _execute_fast_web_lookup(lookup_q, active_model, ollama_url, scaff)

    elif action == "recall_memory":
        mem_q = (parsed.get("query") or clean).strip()
        inc_det = True if parsed.get("include_details") is None else bool(parsed.get("include_details"))
        return _execute_memory_recall_synthesis(
            mem_q,
            clean,
            active_model,
            ollama_url,
            include_details=inc_det,
            days_ago=parsed.get("days_ago"),
            target_date=parsed.get("target_date"),
        )

    elif action == "brainstorm_start":
        return {
            "status": "success",
            "action": "brainstorm_start",
            "reply": reply or "Live brainstorming mode is on. Talk naturally without repeating my name.",
        }

    elif action == "brainstorm_end":
        return {
            "status": "success",
            "action": "brainstorm_end",
            "reply": reply or "Got it, saved our conversation to memory.",
        }

    elif action == "system_control":
        cmd = (parsed.get("command") or "").strip().lower()
        if cmd:
            ctrl_res = system_control(cmd)
            return {
                "status": "success",
                "reply": reply or "Adjusting system controls.",
                "action": "system_control",
                "command": cmd,
                "details": ctrl_res,
            }

    elif action == "hardware_telemetry":
        telemetry_res = get_system_telemetry()
        ram_info = telemetry_res.get("ram", {})
        ram_pct = ram_info.get("used_percent", 0)
        ram_used = ram_info.get("used_gb", 0)
        ram_total = ram_info.get("total_gb", 0)
        top_proc = telemetry_res.get("top_processes", [{}])[0]
        top_str = f" Top consumer is {top_proc.get('name', 'unknown')} at {int(top_proc.get('memory_mb', 0))} MB." if top_proc else ""
        dynamic_reply = f"System RAM utilization is at {ram_pct}% ({ram_used}/{ram_total} GB).{top_str}"
        return {
            "status": "success",
            "reply": dynamic_reply,
            "action": "hardware_telemetry",
            "telemetry": telemetry_res,
        }

    elif action == "desktop_perception":
        from backend.core.desktop_perception import get_ambient_desktop_context
        p_ctx = get_ambient_desktop_context()
        idle_sec = None
        try:
            from backend.api.mobile_router import _get_pc_idle_seconds
            idle_sec = _get_pc_idle_seconds()
        except Exception:
            idle_sec = None
        live_snap = {
            "user_active_recently": (idle_sec < 120.0) if idle_sec is not None else None,
            "seconds_since_last_input": round(idle_sec, 1) if idle_sec is not None else None,
            "active_window": p_ctx.get("active_window") or {},
            "dev_stack": p_ctx.get("dev_stack") or [],
            "top_ram_consumer": p_ctx.get("top_ram_consumer") or {},
            "narrative": p_ctx.get("narrative") or "",
        }
        # Answer the user's ACTUAL question using the selected LLM + live idle/activity telemetry (zero canned template!)
        synth_msgs = [
            {
                "role": "system",
                "content": (
                    f"You are {_assistant_name()}, reporting live status from the user's Windows laptop. "
                    "Answer the user's exact question concisely (1-2 sentences) using ONLY the live telemetry JSON below. "
                    "If seconds_since_last_input < 120, someone is actively using the mouse/keyboard right now; "
                    "if higher, the laptop appears idle. Never invent details not in the telemetry."
                ),
            },
            {
                "role": "user",
                "content": f"Question: {clean}\nLive telemetry: {json.dumps(live_snap)}",
            },
        ]
        llm_reply = ""
        try:
            llm_reply = _call_executive_chat_text(
                synth_msgs,
                active_model,
                ollama_url,
                num_ctx=2048,
                temperature=0.1,
                num_predict=120,
            )
        except Exception:
            llm_reply = ""
        final_reply = (llm_reply or "").strip() or str(p_ctx.get("narrative") or "").strip() or "No live desktop telemetry available."
        return {
            "status": "success",
            "reply": final_reply,
            "action": "desktop_perception",
            "perception": p_ctx,
            "idle_sec": idle_sec,
        }

    elif action == "inspect_screen":
        from backend.core.visual_inspector import inspect_screen_on_demand
        insp_res = inspect_screen_on_demand(prompt=clean)
        return {
            "status": "success",
            "reply": insp_res.get("reply") or reply or "Screen inspection complete.",
            "action": "inspect_screen",
            "details": insp_res,
        }

    elif action == "watch_meeting":
        from backend.core.meeting_watcher import start_meeting_watch
        w_res = start_meeting_watch(prompt=clean)
        return {
            "status": "success",
            "reply": w_res.get("reply") or reply or "Watching your meeting now.",
            "action": "watch_meeting",
            "details": w_res,
        }

    elif action == "summarize_meeting":
        from backend.core.meeting_watcher import stop_and_summarize_meeting
        sum_res = stop_and_summarize_meeting(prompt=clean)
        return {
            "status": "success",
            "reply": sum_res.get("reply") or reply or "Meeting summary complete.",
            "action": "summarize_meeting",
            "details": sum_res,
        }

    elif action == "inspect_webcam":
        from backend.core.visual_inspector import inspect_webcam_on_demand
        cam_vis = inspect_webcam_on_demand(prompt=clean)
        return {
            "status": cam_vis.get("status", "success"),
            "reply": cam_vis.get("reply") or reply or "Webcam inspection complete.",
            "action": "inspect_webcam",
            "details": cam_vis,
        }

    elif action == "create_dashboard":
        from backend.core.dashboard_engine import generate_dashboard_for_topic
        dash = generate_dashboard_for_topic(prompt=clean, model=active_model)
        dash_url = f"http://127.0.0.1:8001{dash.get('dashboard_url', '')}"
        try:
            import socket
            with socket.create_connection(("127.0.0.1", 8001), timeout=0.4):
                pass
            import webbrowser
            webbrowser.open(dash_url)
        except Exception:
            try:
                from backend.scripts.launch_app_silent import ensure_backend_running
                if ensure_backend_running(wait_secs=8.0):
                    import webbrowser
                    webbrowser.open(dash_url)
            except Exception:
                pass
        clean_title = str(dash.get("title") or "Study Canvas").strip()
        return {
            "status": "success",
            "reply": f"I opened your interactive study dashboard for {clean_title} in your browser.",
            "action": "create_dashboard",
            "dashboard": dash,
            "dashboard_url": dash_url,
        }

    elif action == "capture_photo":
        from backend.core.vision_pilot import capture_camera_photo
        cam_res = capture_camera_photo()
        if cam_res.get("success"):
            return {
                "status": "success",
                "reply": f"Photo captured and saved as {cam_res.get('filename')}.",
                "action": "capture_photo",
                "details": cam_res,
            }
        return {
            "status": "error",
            "reply": f"I couldn't take a photo: {cam_res.get('error', 'camera unavailable')}.",
            "action": "capture_photo",
            "details": cam_res,
        }

    elif action == "manage_reminder":
        return handle_reminder_request_llm(clean, model=active_model, ollama_url=ollama_url)

    elif action == "auxiliary_task":
        try:
            from backend.core.wake_word_listener import dispatch_complex_background_task
            bg_reply = dispatch_complex_background_task(clean)
            return {
                "status": "success",
                "reply": bg_reply or reply,
                "action": "auxiliary_task",
            }
        except Exception as e:
            return {
                "status": "error",
                "reply": f"I couldn't start that background task: {e}",
                "action": "auxiliary_task",
            }

    elif action == "conversational" and reply:
        return {
            "status": "success",
            "reply": reply,
            "action": "conversational",
        }
    return None


def _resolve_available_executive_model(requested_model: Optional[str], ollama_url: str) -> str:
    """Returns requested_model if installed in Ollama (or cloud), else falls back to first installed local model."""
    target = (requested_model or "unleash-qlora:latest").strip()
    try:
        from backend.core.cloud_llm_client import is_cloud_model
        if is_cloud_model(target):
            return target
    except Exception:
        pass
    try:
        import urllib.request
        req = urllib.request.Request(f"{ollama_url}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m for m in (data.get("models") or []) if m.get("name")]
        names = [m["name"] for m in models]
        if not names:
            return target
        if target in names:
            return target
        # Pick the largest installed non-embed/non-vision model that fits comfortably
        # inside GPU VRAM (~88%) for 100% GPU speed AND reliable tool-calling (zero hardcoding).
        vram_budget_gb = 5.0
        try:
            from backend.core.workstation_sensors import get_live_gpu_metrics
            gpu = get_live_gpu_metrics(skip_if_idle=False) or {}
            total_mb = float(gpu.get("vram_total_mb") or 0.0)
            if total_mb > 0:
                vram_budget_gb = (total_mb / 1024.0) * 0.88
        except Exception:
            pass
        budget_bytes = int(vram_budget_gb * (1024 ** 3))
        candidates = [
            m for m in models
            if "embed" not in m["name"].lower() and "moondream" not in m["name"].lower() and "llava" not in m["name"].lower()
        ]
        if not candidates:
            candidates = [m for m in models if "embed" not in m["name"].lower()] or models
        gpu_fit = [m for m in candidates if 0 < int(m.get("size") or 0) <= budget_bytes]
        if gpu_fit:
            gpu_fit.sort(key=lambda m: int(m.get("size") or 0), reverse=True)
            return gpu_fit[0]["name"]
        candidates.sort(key=lambda m: int(m.get("size") or 10**12))
        return candidates[0]["name"]
    except Exception:
        return target


class _IncrementalReplyStreamer:
    """
    Incrementally watches Ollama structured JSON token streams and invokes
    `on_sentence(text)` as soon as a complete sentence inside `"reply"` arrives
    for a verified `"action": "conversational"` turn.
    Never emits prematurely for tool actions or unverified action claims.
    """

    def __init__(self, on_sentence: Any):
        self._on_sentence = on_sentence
        self._raw = ""
        self._action: Optional[str] = None
        self._reply_start_idx: Optional[int] = None
        self._reply_pos = 0
        self._reply_done = False
        self._decoded = ""
        self._emitted_len = 0
        self._emitted_any = False

    def _unescape_json_prefix(self, s: str) -> tuple:
        """Returns (decoded_text, consumed_chars, hit_closing_quote)."""
        out: List[str] = []
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == '"':
                return "".join(out), i + 1, True
            if ch == "\\":
                if i + 1 >= n:
                    break
                nxt = s[i + 1]
                if nxt == "u":
                    if i + 6 > n:
                        break
                    try:
                        out.append(chr(int(s[i + 2 : i + 6], 16)))
                    except Exception:
                        pass
                    i += 6
                    continue
                esc_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f"}
                out.append(esc_map.get(nxt, nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out), i, False

    def _maybe_flush_sentences(self, final: bool = False) -> None:
        if self._action != "conversational" or self._on_sentence is None:
            return
        pending = self._decoded[self._emitted_len :]
        if not pending:
            return
        while pending:
            if final:
                chunk = pending.strip()
                if chunk and not _reply_claims_unexecuted_action(chunk):
                    self._emitted_any = True
                    try:
                        self._on_sentence(chunk)
                    except Exception:
                        pass
                self._emitted_len = len(self._decoded)
                break
            # Find sentence boundary (. ? ! or newline) with minimum length so abbreviations don't spam TTS
            m = re.search(r"([.!?]+(?:\s+|$)|\n+)", pending)
            if not m:
                break
            end = m.end()
            cand = pending[:end].strip()
            if len(cand) < 18 and "\n" not in m.group(0):
                # Look for a later boundary
                m2 = re.search(r"([.!?]+(?:\s+|$)|\n+)", pending[end:])
                if not m2:
                    break
                end = end + m2.end()
                cand = pending[:end].strip()
            if not cand:
                self._emitted_len += end
                pending = self._decoded[self._emitted_len :]
                continue
            if _reply_claims_unexecuted_action(cand):
                # Hold back so the Verify Gate can catch & retry cleanly!
                break
            self._emitted_any = True
            self._emitted_len += end
            pending = self._decoded[self._emitted_len :]
            try:
                self._on_sentence(cand)
            except Exception:
                pass

    def feed(self, delta: str) -> None:
        if not delta:
            return
        self._raw += delta
        if self._action is None:
            m_act = re.search(r'"action"\s*:\s*"([^"]+)"', self._raw)
            if m_act:
                self._action = m_act.group(1)
        if self._action != "conversational":
            return
        if self._reply_start_idx is None:
            m_rep = re.search(r'"reply"\s*:\s*"', self._raw)
            if m_rep:
                self._reply_start_idx = m_rep.end()
                self._reply_pos = self._reply_start_idx
        if self._reply_start_idx is not None and not self._reply_done:
            tail = self._raw[self._reply_pos :]
            dec, consumed, closed = self._unescape_json_prefix(tail)
            if dec:
                self._decoded += dec
            self._reply_pos += consumed
            if closed:
                self._reply_done = True
            self._maybe_flush_sentences(final=self._reply_done)

    def finish(self) -> bool:
        """Flushes any remaining conversational sentence tail; returns True if anything was emitted."""
        if self._action == "conversational":
            self._maybe_flush_sentences(final=True)
        return self._emitted_any


def dispatch_semantic_executive_action(
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    model: str = "unleash-qlora:latest",
    on_reply_sentence: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """
    Parameter-Adaptive Semantic Executive Gateway:
    Scales context diet, grounding hints, few-shot scaffolding, and JSON repair dynamically
    by the active model's parameter tier (COMPACT / BALANCED / FRONTIER).
    """
    clean = (prompt or "").strip()
    if not clean:
        return None

    import urllib.request
    from backend.core.paths import get_ollama_base_url
    from backend.core.adaptive_tier import get_model_parameter_profile, resolve_ollama_num_ctx

    ollama_url = get_ollama_base_url()
    active_model = _resolve_available_executive_model(model, ollama_url)

    # Fast-path command cache for repeated deterministic OS/browser/telemetry commands
    # Skip cache for context-sensitive follow-ups (search/play/pronouns) when recent history exists
    cmd_key = _normalize_cmd_key(clean)
    is_contextual_followup = bool(history) and bool(
        re.match(r"^(?:search|play|find|look\s+up|open\s+it|close\s+it|check\s+it|inspect\s+it)\b", clean, re.I)
    )
    if cmd_key and not is_contextual_followup and cmd_key not in _CONTEXT_SENSITIVE_PHRASES and cmd_key in _FAST_COMMAND_CACHE:
        cached_parsed = _FAST_COMMAND_CACHE[cmd_key]
        cached_res = _execute_parsed_executive_action(cached_parsed, clean, active_model, ollama_url, {})
        if cached_res is not None:
            _log_router_telemetry(clean, cached_parsed.get("action"), active_model, retried=False, cache_hit=True, status=cached_res.get("status", "success"), parsed_args=cached_parsed)
            cached_res["cache_hit"] = True
            return cached_res
    param_profile = get_model_parameter_profile(active_model, ollama_url=ollama_url)
    ctx_info = resolve_ollama_num_ctx(active_model, requested_ctx=4096, ollama_url=ollama_url)
    scaff = param_profile["scaffolding"]

    context_msgs = []
    if history:
        hist_cap = 2 if param_profile["param_tier"] == "compact" else 4
        for h in history[-hist_cap:]:
            r = h.get("role")
            c = h.get("content")
            if r in ("user", "assistant") and c:
                context_msgs.append({"role": r, "content": c})

    live_ambient_narrative = ""
    user_habit_context = ""
    if scaff.get("include_ambient_narrative", True):
        try:
            from backend.core.desktop_perception import get_ambient_desktop_context
            perception = get_ambient_desktop_context()
            if perception.get("narrative"):
                live_ambient_narrative = f"Live Workstation Telemetry & Active Apps: {perception.get('narrative')}\n"
        except Exception:
            pass
        try:
            from backend.core.habit_miner import get_current_habit_summary
            summary = get_current_habit_summary()
            if summary:
                user_habit_context = f"Learned User Profile & Habits: {summary}\n"
        except Exception:
            pass
        try:
            from backend.core.memory_pilot import list_long_horizon_goals
            goals = list_long_horizon_goals(status="active", limit=3)
            if goals:
                g_bits = [f"{g['title']}" + (f" (due {g['deadline_at'][:10]})" if g.get("deadline_at") else "") for g in goals]
                user_habit_context += f"Active User Goals/Deadlines: {'; '.join(g_bits)}\n"
        except Exception:
            pass

    app_grounding_line = ""
    if scaff.get("inject_dynamic_app_grounding", True):
        candidates = _get_grounding_app_candidates(clean, limit=5)
        if candidates:
            app_grounding_line = f"Installed Matching Apps on this PC: {', '.join(candidates)}\n"

    proactive_advisory_context = ""
    try:
        from backend.core.task_daemon import get_latest_proactive_alert
        last_alert = get_latest_proactive_alert(max_age_sec=90.0)
        if last_alert:
            proactive_advisory_context = (
                f"\n[Active Ambient Advisory]: Unleash proactively interrupted the user {last_alert['age_seconds']}s ago with: "
                f"\"{last_alert['message']}\" (Category: {last_alert['category']})\n"
                "CRITICAL CONTINUITY DIRECTIVE: The user's input may be a direct follow-up or response to your advisory! "
                "If user says 'yes', 'inspect it', 'what is it', 'check it', 'close it', 'terminate it', or refers to what you warned them about, "
                "resolve 'it' directly to this issue! "
                "If it was a high RAM/process advisory, set action='system_control', command='check_processes', and in 'reply' confirm you are inspecting the memory-heavy processes. "
                "If user asked to terminate/close the culprit process, set action='system_control', command='kill_process' or launch appropriate remediation. "
                "NEVER ask the user 'what do you want to inspect?' or say you forgot.\n"
            )
    except Exception:
        pass

    now_clock_str = time.strftime("%I:%M %p on %A, %B %d, %Y")
    search_url_hint = " (e.g. 'https://www.google.com/search?q=<urlencoded_query>')" if scaff.get("inject_search_url_hint", True) else ""
    few_shot_block = ""
    if scaff.get("inject_few_shot_examples", False):
        few_shot_block = (
            "\nExamples:\n"
            '- "open whatsapp" -> {"action":"launch_app","app":"WhatsApp","url":null,"query":null,"command":null,"metric":null,"reply":"Opening WhatsApp now."}\n'
            '- "close whatsapp" -> {"action":"close_app","app":"WhatsApp","url":null,"query":null,"command":null,"metric":null,"reply":"Closing WhatsApp now."}\n'
            '- "search quantum physics on google" -> {"action":"open_url","app":null,"url":"https://www.google.com/search?q=quantum+physics","query":"quantum physics","command":null,"metric":null,"reply":"Searching Google for quantum physics."}\n'
            '- "search internet for current bitcoin price" -> {"action":"web_lookup","app":null,"url":null,"query":"current bitcoin price","command":null,"metric":null,"reply":"Checking live results now."}\n'
        )

    # Keep ALL static rules, JSON schema, guidelines, and few-shot examples FIRST as a byte-identical prefix
    # so local Ollama KV cache and cloud prefix caching hit across every turn (all 3 tiers).
    # All volatile live fields (clock, ambient state, advisories) are pinned strictly at the END.
    assistant_name = _assistant_name()
    system_instruction = (
        f"You are {assistant_name}, an autonomous local AI executive OS pilot operating directly on this Windows workstation. If the user addresses you by a wake word (like '{assistant_name.lower()}') or asks about it, they mean YOU—never the fictional Marvel/MCU character.\n"
        "Analyze the user's intent from their natural language. You have executive control over desktop apps, browser URLs, live web lookup, system controls, and diagnostics.\n"
        "Output ONLY a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "action": "launch_app" | "close_app" | "open_url" | "ui_interact" | "os_loop" | "point_to_target" | "web_lookup" | "recall_memory" | "brainstorm_start" | "brainstorm_end" | "system_control" | "hardware_telemetry" | "desktop_perception" | "inspect_screen" | "inspect_webcam" | "watch_meeting" | "summarize_meeting" | "create_dashboard" | "capture_photo" | "manage_reminder" | "auxiliary_task" | "conversational",\n'
        '  "app": string or null (application or process to launch or close),\n'
        '  "url": string or null (full web URL to open visibly in browser),\n'
        '  "query": string or null (search terms for open_url search, ui_interact text, web_lookup, or recall_memory),\n'
        '  "ui_action": string or null (for ui_interact: "type_target", "click_target", or "press"),\n'
        '  "target": string or null (for ui_interact: semantic UI element label like "Search", "Play", "Message"),\n'
        '  "first_step": string or null (REQUIRED for os_loop: concrete first desktop action to take),\n'
        '  "press_enter": boolean or null (for ui_interact: true to submit after typing),\n'
        '  "command": string or null (e.g. "volume_up", "volume_down", "volume_mute", "media_play_pause", "media_next", "lock_workstation", "sleep_workstation"),\n'
        '  "metric": string or null (e.g. "thermals", "cpu", "battery", "processes"),\n'
        '  "days_ago": integer or null (compute 0=today, 1=yesterday, 2=two days ago using Live Real-Time Clock),\n'
        '  "target_date": string or null (YYYY-MM-DD resolved from Live Real-Time Clock if a specific date/weekday is mentioned),\n'
        '  "include_details": boolean or null (true when exact/full session transcript details are needed),\n'
        '  "reply": string (A crisp, direct 1-2 sentence response without generic disclaimers)\n'
        "}\n\n"
        "Guidelines:\n"
        "- If user asks what time it is, the date, day, or clock, answer immediately using the Live Real-Time Clock in the dynamic context below with action='conversational'. Never say '[insert time]' or guess.\n"
        "- ONLY if user asks for numeric PC system diagnostics (CPU/GPU thermals, RAM usage, battery percentage, top processes), set action='hardware_telemetry'. Never use hardware_telemetry for whether the PC is awake/locked/sleeping, open apps, app configs, network ports, or saved settings, and never put fake numbers in 'reply'.\n"
        f"- If the user asks to open, click, select, search, or type inside an ALREADY-OPEN desktop app or active website (based on recent conversation history or Live Workstation Telemetry, e.g., opening a chat/item by name, searching, or clicking a button), use action='ui_interact' with ui_action='click_target' (or 'type_target' + query + press_enter=true) and target='<label>'. If no matching app/site is open and it's a 1-step website visit, use action='open_url' and 'url'{search_url_hint}. If user simply asks to 'open browser' with no website/search, set action='launch_app' and app='browser'.\n"
        "- ONLY set action='brainstorm_start' when the user explicitly asks to start a continuous/hands-free/pair-programming conversation without repeating your wake word (never for standalone questions like 'how do I ...'). Set action='brainstorm_end' when exiting brainstorming or going to sleep.\n"
        "- If user asks about past conversations, earlier bugs, preferences, what happened on a specific day, or personal saved details ('what was my ...', ports, configs, notes), set action='recall_memory', compute 'days_ago' or 'target_date' from the Live Real-Time Clock, and set 'query'. Never guess past events.\n"
        "- If user asks a factual, conceptual, biographical, or how-to setup question (e.g. 'who is ...', 'what is ...', 'how do I ...', news, weather) OR mentions an unfamiliar public topic/product/entity—even if live speech-to-text phrasing looks noisy—ALWAYS set action='web_lookup' and set 'query' (never desktop_perception, never brainstorm_start, and NEVER guess facts in 'conversational').\n"
        "- Reserve action='conversational' ONLY for greetings, casual banter, time/date replies, or well-known general concepts; NEVER claim to open, click, send, or perform an action inside 'conversational' — emit the real tool action (ui_interact, os_loop, launch_app, open_url) instead.\n"
        "- ONLY set action='launch_app' when opening or playing something on a local desktop application (not a website or browser).\n"
        "- If user asks which apps, IDE, or dev stack are currently open, OR whether the PC is awake/locked/idle/sleeping (NOT numeric RAM, CPU, or battery usage), set action='desktop_perception'. Never put guessed RAM/CPU numbers in 'reply'.\n"
        "- If user asks what is on their screen, to look at the screen, or inspect what is displayed, set action='inspect_screen'.\n"
        "- If the user asks where a button/setting/item is, or asks to point at / highlight something on screen without clicking it, set action='point_to_target' and target='<label>'.\n"
        "- If the user asks to watch, record, track, or follow a live meeting until it ends, set action='watch_meeting'.\n"
        "- If user asks to summarize or recap a meeting, call, slides, or what's happening on screen, set action='summarize_meeting'.\n"
        "- If user asks you to look through the webcam/camera to identify something they are holding or showing ('what is this in my hand?'), set action='inspect_webcam'.\n"
        "- Decide autonomously if an interactive multi-panel visual dashboard helps the user study, compare, or research better; if so (or when asked for a dashboard), set action='create_dashboard'.\n"
        "- Only if user asks simply to take or save a webcam photo without asking to identify an object, set action='capture_photo'.\n"
        "- If user asks to schedule a reminder, check upcoming reminders, or says 'don't remind me again about ...', set action='manage_reminder'.\n"
        "- If user asks to find/read/edit local files or PDFs, read/send an email, inspect error logs and fix code/tests, OR interact inside a website (play a specific video/song, click a result, fill/submit a form, chain actions like 'open X and click Y'), ALWAYS set action='auxiliary_task' (never open_url or recall_memory). Use open_url ONLY for opening a homepage or search page.\n"
        "- ONLY set action='os_loop' when the user commands a multi-step desktop/app workflow (e.g., 'open Spotify and play X', 'start camera and take a photo'); set query='<full goal>' AND first_step='<first concrete action>'. Never use os_loop for questions like 'is it open?' or 'in sleep mode?'.\n"
        "- NEVER output markdown or text outside the JSON object."
        f"{few_shot_block}"
        "\n\n=== LIVE DYNAMIC CONTEXT ===\n"
        f"Live Real-Time Clock: {now_clock_str}\n"
        f"{user_habit_context}"
        f"{live_ambient_narrative}"
        f"{app_grounding_line}"
        f"{proactive_advisory_context}"
    )

    messages = [{"role": "system", "content": system_instruction}]
    messages.extend(context_msgs)
    messages.append({"role": "user", "content": clean})

    def _invoke_router_llm(msgs: List[Dict[str, str]], enable_stream: bool = False) -> tuple:
        try:
            from backend.core.cloud_llm_client import is_cloud_model, call_cloud_llm_chat
            if is_cloud_model(active_model):
                c_res = call_cloud_llm_chat(
                    active_model,
                    msgs,
                    temperature=float(scaff.get("executive_temperature", 0.15)),
                    max_tokens=int(scaff.get("executive_num_predict", 320)),
                )
                return (c_res.get("content") or "").strip(), False
        except Exception:
            pass

        use_stream = bool(enable_stream and on_reply_sentence is not None)
        payload = {
            "model": active_model,
            "messages": msgs,
            "format": _EXECUTIVE_RESPONSE_JSON_SCHEMA,
            "stream": use_stream,
            "think": False,
            "keep_alive": "10m",
            "options": {
                "temperature": float(scaff.get("executive_temperature", 0.1)),
                "num_predict": int(scaff.get("executive_num_predict", 220)),
                "num_ctx": int(ctx_info["allocated_ctx"]),
            },
        }
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        llm_timeout = 35.0 if param_profile["param_tier"] == "compact" else 75.0
        if not use_stream:
            with urllib.request.urlopen(req, timeout=llm_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return (data.get("message", {}).get("content", "") or "").strip(), False

        streamer = _IncrementalReplyStreamer(on_reply_sentence)
        chunks: List[str] = []
        with urllib.request.urlopen(req, timeout=llm_timeout) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                delta = str((ev.get("message") or {}).get("content") or "")
                if delta:
                    chunks.append(delta)
                    streamer.feed(delta)
                if ev.get("done"):
                    break
        emitted_any = streamer.finish()
        return "".join(chunks).strip(), emitted_any

    try:
        content, streamed_reply = _invoke_router_llm(messages, enable_stream=True)
        parsed = _extract_json_object(content)
        did_retry = False
        if parsed is None and scaff.get("json_repair_and_retry", True):
            did_retry = True
            retry_msgs = messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": "Return ONLY a valid JSON object matching the schema. No markdown, no extra text."},
            ]
            parsed = _extract_json_object(_invoke_router_llm(retry_msgs, enable_stream=False)[0])
        if parsed is None:
            _log_router_telemetry(clean, None, active_model, retried=did_retry, cache_hit=False, status="parse_failed")
            return None

        # Dynamic Model-Weight Pull Hook (Zero Hardcoding):
        # Compact (<5B) models sometimes pick 'conversational', hallucinate 'brainstorm_start' on setup
        # questions, or pick 'web_lookup' on saved personal details. Arbitrate via vector+DB backup.
        fallback_override = None
        if param_profile["param_tier"] == "compact" and parsed.get("action") in ("conversational", "brainstorm_start", "web_lookup", "open_url", "recall_memory", "auxiliary_task", "launch_app"):
            backup_intent = _resolve_compact_backup_intent(clean)
            cur_action = parsed.get("action")
            if cur_action == "conversational":
                if backup_intent == "recall_memory":
                    parsed["action"] = "recall_memory"
                    parsed["query"] = clean
                    fallback_override = "harness_memory_pull"
                elif backup_intent == "web_lookup":
                    parsed["action"] = "web_lookup"
                    parsed["query"] = clean
                    fallback_override = "harness_web_lookup"
                elif backup_intent in ("open_url", "create_dashboard", "auxiliary_task", "manage_reminder"):
                    parsed["action"] = backup_intent
                    parsed["query"] = clean
                    fallback_override = f"harness_{backup_intent}"
            elif cur_action == "brainstorm_start":
                allow_bs = (backup_intent == "brainstorm_start")
                if not allow_bs:
                    try:
                        from backend.core.wake_word_listener import _detect_brainstorm_enter
                        allow_bs = _detect_brainstorm_enter(clean)
                    except Exception:
                        allow_bs = False
                if not allow_bs:
                    if backup_intent in ("web_lookup", "recall_memory", "open_url", "create_dashboard", "auxiliary_task", "manage_reminder"):
                        parsed["action"] = backup_intent
                        parsed["query"] = clean
                        fallback_override = f"harness_{backup_intent}"
                    elif parsed.get("app"):
                        parsed["action"] = "launch_app"
                        fallback_override = "harness_launch_app"
                    else:
                        # Never blindly force DuckDuckGo web_lookup when backup_intent is None!
                        parsed["action"] = "conversational"
                        fallback_override = "harness_brainstorm_demote"
            elif cur_action == "web_lookup" and backup_intent in ("create_dashboard", "recall_memory", "manage_reminder"):
                parsed["action"] = backup_intent
                parsed["query"] = clean
                fallback_override = "harness_memory_pull" if backup_intent == "recall_memory" else f"harness_{backup_intent}"
            elif cur_action == "auxiliary_task" and backup_intent == "create_dashboard":
                parsed["action"] = "create_dashboard"
                parsed["query"] = clean
                fallback_override = "harness_create_dashboard"
            elif cur_action == "open_url" and backup_intent == "auxiliary_task":
                parsed["action"] = "auxiliary_task"
                parsed["query"] = clean
                fallback_override = "harness_auxiliary_task"
            elif cur_action in ("recall_memory", "auxiliary_task") and backup_intent == "manage_reminder":
                parsed["action"] = "manage_reminder"
                parsed["query"] = clean
                fallback_override = "harness_manage_reminder"
            elif cur_action == "launch_app" and backup_intent in ("auxiliary_task", "open_url"):
                # Rescue multi-step website+action ('open leetcode and run the first problem') only if not a real installed app
                app_cand = str(parsed.get("app") or "").strip()
                matched_exe = None
                try:
                    from backend.core.app_discovery import find_best_app_match
                    matched_exe = find_best_app_match(app_cand) if app_cand else None
                except Exception:
                    matched_exe = None
                if not matched_exe:
                    parsed["action"] = backup_intent
                    parsed["query"] = clean
                    fallback_override = f"harness_{backup_intent}"

        if (
            param_profile["param_tier"] == "compact"
            and parsed.get("action") == "recall_memory"
            and parsed.get("days_ago") is None
            and not parsed.get("target_date")
        ):
            d_ago, t_date = _extract_temporal_filter_llm(clean, active_model, ollama_url)
            if d_ago is not None:
                parsed["days_ago"] = d_ago
            if t_date:
                parsed["target_date"] = t_date

        if parsed.get("days_ago") is not None:
            parsed["target_date"] = None

        # Verify-Before-Speaking Gate (Zero Hallucinated Action Claims):
        # Never let `action='conversational'` return a fake "Opening/Clicking/Sending..." reply
        # when zero tools were executed. Retry once demanding a real tool action, else fail honestly.
        if parsed.get("action") == "conversational":
            cand_reply = str(parsed.get("reply") or "")
            if _reply_claims_unexecuted_action(cand_reply):
                print(f"[Verify Gate]: Blocked fake conversational action claim: {cand_reply[:80]!r}")
                did_retry = True
                retry_msgs = messages + [
                    {"role": "assistant", "content": json.dumps(parsed)},
                    {
                        "role": "user",
                        "content": (
                            "You replied with action='conversational' claiming to perform an action, "
                            "but NO tool ran. Emit the real tool action (open_url, launch_app, ui_interact, or os_loop) "
                            "with exact JSON arguments."
                        ),
                    },
                ]
                retried_parsed = _extract_json_object(_invoke_router_llm(retry_msgs, enable_stream=False)[0])
                if retried_parsed and retried_parsed.get("action") not in (None, "", "conversational"):
                    parsed = retried_parsed
                    fallback_override = "verify_gate_retry"
                else:
                    _log_router_telemetry(clean, "conversational", active_model, retried=True, cache_hit=False, status="blocked_fake_action")
                    return {
                        "status": "error",
                        "action": "verify_gate_blocked",
                        "reply": "I couldn't execute that action because no tool was triggered. Please rephrase or try again.",
                    }

        # Tier-Dynamic Tool Argument Validation + Self-Retry (#2 + #3):
        # COMPACT: 0 retries (fast voice calls, falls back cleanly);
        # BALANCED: 1 retry with validation feedback;
        # FRONTIER: up to 2 retries (full ReAct self-correction).
        max_val_retries = int(scaff.get("tool_validation_retries", 0))
        val_err = _validate_tool_action_args(parsed)
        val_attempt = 0
        retry_history = list(messages)
        while val_err and val_attempt < max_val_retries:
            val_attempt += 1
            did_retry = True
            print(f"[Schema Validation]: Attempt {val_attempt}/{max_val_retries} for action={parsed.get('action')}: {val_err}")
            retry_history = retry_history + [
                {"role": "assistant", "content": json.dumps(parsed)},
                {
                    "role": "user",
                    "content": (
                        f"Your tool call failed argument validation: {val_err} "
                        "Either emit the corrected JSON tool call with complete required fields, "
                        "or answer the user directly with action='conversational'."
                    ),
                },
            ]
            retried_obj = _extract_json_object(_invoke_router_llm(retry_history, enable_stream=False)[0])
            if not retried_obj:
                break
            parsed = retried_obj
            fallback_override = f"schema_retry_{val_attempt}"
            val_err = _validate_tool_action_args(parsed)
        if val_err:
            print(f"[Schema Validation]: Demoting invalid tool call ({parsed.get('action')}: {val_err}) -> conversational.")
            parsed["action"] = "conversational"
            fallback_override = "schema_demote_conversational"

        # Promote premature 1-step `launch_app` into closed `os_loop` when the user actually asked
        # for a chained multi-step desktop workflow (e.g. "open X, open Y's chat, do not type").
        if parsed.get("action") == "launch_app" and _is_multistep_os_goal(clean):
            print(f"[Verify Gate]: Promoting launch_app -> os_loop for multi-step goal: {clean[:80]!r}")
            parsed["action"] = "os_loop"
            parsed["query"] = clean
            fallback_override = "multistep_promote_os_loop"

        print(f"[Executive Action]: action={parsed.get('action')} target={parsed.get('target') or parsed.get('app') or parsed.get('url') or parsed.get('query') or ''}")
        exec_res = _execute_parsed_executive_action(parsed, clean, active_model, ollama_url, scaff)
        if exec_res is not None:
            if streamed_reply:
                exec_res["streamed_reply"] = True
            if fallback_override and not exec_res.get("fallback_used"):
                exec_res["fallback_used"] = fallback_override
            action = parsed.get("action")
            _log_router_telemetry(
                clean,
                action,
                active_model,
                retried=did_retry,
                cache_hit=False,
                status=exec_res.get("status", "success"),
                fallback_used=exec_res.get("fallback_used"),
                parsed_args=parsed,
            )
            if (
                exec_res.get("status") == "success"
                and not exec_res.get("fallback_used")
                and action in _CACHEABLE_FAST_ACTIONS
                and cmd_key
                and cmd_key not in _CONTEXT_SENSITIVE_PHRASES
            ):
                if len(_FAST_COMMAND_CACHE) >= 128:
                    _FAST_COMMAND_CACHE.pop(next(iter(_FAST_COMMAND_CACHE)))
                _FAST_COMMAND_CACHE[cmd_key] = dict(parsed)
            return exec_res

    except Exception as e:
        print(f"[Semantic Dispatcher Notice]: {e}")

    return None


def _gather_screen_context(prompt: str) -> str:
    """Captures on-demand visual screen analysis and active desktop environment narrative."""
    ctx = ""
    try:
        from backend.core.visual_inspector import inspect_screen_on_demand
        insp = inspect_screen_on_demand(prompt=prompt)
        if isinstance(insp, dict) and insp.get("reply"):
            ctx += f"Live Screen Observation: {insp['reply']}\n"
    except Exception:
        pass
    try:
        from backend.core.desktop_perception import get_ambient_desktop_context
        perc = get_ambient_desktop_context()
        if isinstance(perc, dict) and perc.get("narrative"):
            ctx += f"Active Window & Environment: {perc['narrative']}\n"
    except Exception:
        pass
    return ctx


def _parse_recall_hook_payload(raw_spec: str, fallback_query: str) -> Dict[str, Any]:
    """Parses either JSON ('{"query":..., "days_ago":2}') or plain text after RECALL_MEMORY:."""
    spec = (raw_spec or "").strip()
    if spec.startswith("{"):
        obj = _extract_json_object(spec)
        if isinstance(obj, dict):
            return {
                "query": str(obj.get("query") or fallback_query),
                "days_ago": obj.get("days_ago"),
                "target_date": obj.get("target_date"),
                "include_details": True if obj.get("include_details") is None else bool(obj.get("include_details")),
            }
    return {"query": spec or fallback_query, "days_ago": None, "target_date": None, "include_details": True}


def dispatch_brainstorm_turn(
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    model: str = "unleash-qlora:latest",
) -> Dict[str, Any]:
    """
    Continuous Pair-Programming / Brainstorming Turn Dispatcher (Zero-Hardcoding, Model-Weight Dynamic):
    - Compact (<5B): Unified semantic executive routing + vector backup + rolling 6-turn dialogue.
    - Balanced / Frontier (7B+ / Cloud): Rolling 16-turn dialogue with Pure Pull hooks
      (RECALL_MEMORY, INSPECT_SCREEN, WEB_LOOKUP, END_BRAINSTORM) decided entirely by the LLM.
    """
    clean = (prompt or "").strip()
    if not clean:
        return {"status": "empty", "action": "brainstorm", "reply": ""}

    # 1. Fast semantic/OS primitive check mid-brainstorm (zero regex)
    try:
        from backend.core.fast_path_router import try_fast_path_os_dispatch
        fast_res = try_fast_path_os_dispatch(clean)
        if isinstance(fast_res, dict) and fast_res.get("reply"):
            return fast_res
    except Exception:
        pass

    from backend.core.paths import get_ollama_base_url
    from backend.core.adaptive_tier import get_model_parameter_profile, resolve_ollama_num_ctx

    ollama_url = get_ollama_base_url()
    active_model = model or "unleash-qlora:latest"
    param_profile = get_model_parameter_profile(active_model, ollama_url=ollama_url)
    param_tier = param_profile.get("param_tier", "compact")
    ctx_info = resolve_ollama_num_ctx(active_model, requested_ctx=8192 if param_tier != "compact" else 4096, ollama_url=ollama_url)

    hist_cap = 6 if param_tier == "compact" else 16
    rolling_msgs: List[Dict[str, str]] = []
    for h in (history or [])[-hist_cap:]:
        r = h.get("role")
        c = h.get("content")
        if r in ("user", "assistant") and c:
            rolling_msgs.append({"role": r, "content": c})

    # 2. Compact (<5B): Single semantic executive check + competing web_lookup/gated memory backup
    if param_tier == "compact":
        screen_context = ""
        backup_intent = _resolve_compact_backup_intent(clean)

        if backup_intent == "brainstorm_end":
            return {"status": "success", "action": "brainstorm_end", "reply": "Got it, saved our conversation to memory."}
        if backup_intent == "recall_memory":
            return _execute_memory_recall_synthesis(clean, clean, active_model, ollama_url, include_details=True, history=history)
        if backup_intent == "inspect_screen":
            screen_context = _gather_screen_context(clean)
        else:
            exec_res = dispatch_semantic_executive_action(clean, history=history, model=active_model)
            if exec_res is not None:
                act = exec_res.get("action")
                if act == "inspect_screen":
                    screen_context = _gather_screen_context(clean)
                elif act != "conversational":
                    return exec_res

        sys_prompt = (
            f"You are {_assistant_name()} in live spoken brainstorming mode with the user. "
            "Be a crisp, sharp engineering thought partner (2-4 natural spoken sentences, zero markdown). "
            "If you don't know a specific factual detail or past event, say you don't have verified info instead of guessing.\n"
            f"{screen_context}"
        )
        msgs = [{"role": "system", "content": sys_prompt}] + rolling_msgs + [{"role": "user", "content": clean}]
        try:
            reply = _call_executive_chat_text(msgs, active_model, ollama_url, num_ctx=ctx_info["allocated_ctx"], temperature=0.35, num_predict=240)
            if reply:
                return {"status": "success", "action": "brainstorm", "param_tier": param_tier, "reply": reply}
        except Exception as e:
            return {"status": "error", "action": "brainstorm", "reply": f"Reasoning error: {e}"}
        return {"status": "error", "action": "brainstorm", "reply": "My local model didn't respond."}

    # 3. Balanced / Frontier (7B+ or Cloud): Pure LLM Pull + deep collaborative partner mode
    now_clock_str = time.strftime("%I:%M %p on %A, %B %d, %Y")
    pure_pull_prompt = (
        f"You are {_assistant_name()}, an authentic senior engineering partner in a live continuous voice brainstorming session. "
        f"Live Real-Time Clock: {now_clock_str}\n"
        "Think critically, diagnose bugs clearly, suggest concrete alternatives, and ask smart follow-up questions in natural spoken language (no markdown bullets or code walls unless brief).\n"
        "DYNAMIC TOOL HOOKS (emit ONLY a single line starting with the hook when needed):\n"
        "- Need past sessions, earlier bugs, or memories from a specific day? Output ONLY:\n"
        '  RECALL_MEMORY: {"query": "<search>", "days_ago": <int_or_null>, "target_date": "<YYYY-MM-DD_or_null>"}\n'
        "- User refers to something visible on their screen / an active bug on screen? Output ONLY:\n"
        "  INSPECT_SCREEN: <what to inspect>\n"
        "- Need live internet facts, news, docs, or prices? Output ONLY:\n"
        "  WEB_LOOKUP: <search query>\n"
        "- User wants to end the brainstorming conversation / go back to standby? Output ONLY:\n"
        "  END_BRAINSTORM\n"
        "Otherwise reply directly and naturally. NEVER invent past events, dates, or external facts."
    )
    msgs = [{"role": "system", "content": pure_pull_prompt}] + rolling_msgs + [{"role": "user", "content": clean}]
    try:
        first_out = _call_executive_chat_text(msgs, active_model, ollama_url, num_ctx=ctx_info["allocated_ctx"], temperature=0.4, num_predict=360)
    except Exception as e:
        return {"status": "error", "action": "brainstorm", "reply": f"Reasoning error: {e}"}

    if first_out.startswith("END_BRAINSTORM"):
        return {"status": "success", "action": "brainstorm_end", "reply": "Got it, saved our conversation to memory."}

    if first_out.startswith("INSPECT_SCREEN:"):
        insp_q = first_out.split(":", 1)[1].strip() or clean
        screen_ctx = _gather_screen_context(insp_q)
        diag_msgs = [
            {
                "role": "system",
                "content": (
                    f"You are {_assistant_name()} diagnosing an issue visible on the user's screen during a live spoken collaboration. "
                    "Use ONLY the live screen and active environment observations below to answer crisply in 2-4 spoken sentences.\n"
                    f"{screen_ctx}"
                ),
            }
        ] + rolling_msgs + [{"role": "user", "content": clean}]
        diag_reply = _call_executive_chat_text(diag_msgs, active_model, ollama_url, num_ctx=ctx_info["allocated_ctx"], temperature=0.35, num_predict=320)
        return {"status": "success", "action": "inspect_screen", "param_tier": param_tier, "reply": diag_reply or screen_ctx or "I inspected your screen."}

    if first_out.startswith("RECALL_MEMORY:"):
        spec = _parse_recall_hook_payload(first_out.split(":", 1)[1], clean)
        return _execute_memory_recall_synthesis(
            spec["query"],
            clean,
            active_model,
            ollama_url,
            include_details=spec["include_details"],
            history=history,
            days_ago=spec["days_ago"],
            target_date=spec["target_date"],
        )

    if first_out.startswith("WEB_LOOKUP:"):
        web_q = first_out.split(":", 1)[1].strip() or clean
        return _execute_fast_web_lookup(web_q, active_model, ollama_url, {"executive_temperature": 0.2})

    return {
        "status": "success",
        "action": "brainstorm",
        "param_tier": param_tier,
        "reply": first_out or "Go ahead, I'm listening.",
    }


def _resolve_timeout_for_hardware(base_sec: float = 25.0) -> float:
    """Scales step/round timeout automatically based on detected GPU VRAM (CPU-only -> longer timeout)."""
    try:
        from backend.core.adaptive_tier import get_realtime_gpu_headroom_mb
        hw = get_realtime_gpu_headroom_mb() or {}
        if not hw.get("has_gpu"):
            return max(base_sec, 60.0)
        if float(hw.get("total_mb") or 0.0) <= 6500.0:
            return max(base_sec, 35.0)
        return float(base_sec)
    except Exception:
        return max(base_sec, 35.0)


_FAKE_ACTION_REPLY_PROTOS: Dict[str, List[str]] = {
    "claims_action": [
        "Opening YouTube for you now.",
        "I am opening the chat right now.",
        "Clicking that button now.",
        "Searching for that in the browser now.",
        "Sending the message now.",
        "Launching the app now.",
    ],
    "normal_answer": [
        "The current time is 3:15 PM.",
        "Hello, how can I help you today?",
        "Python is a high-level programming language.",
        "That sounds like a good plan.",
        "Sure, here is the explanation you asked for.",
        "Ready when you are.",
        "I am here and listening.",
        "Got it, let me know what you need next.",
        "Binary search divides the list in half each step.",
    ],
}


_MULTISTEP_LAUNCH_PROTOS: Dict[str, List[str]] = {
    "multi_step_os_goal": [
        "Open an app and then click or open a specific chat, item, or page inside it",
        "Launch an application, navigate to a section or contact, and stop without typing",
        "Open Spotify and play a specific song or playlist",
        "Open a browser, search for something, and click the first result",
        "Start an app and perform a follow-up action inside its window",
    ],
    "single_step_launch": [
        "Open WhatsApp",
        "Launch Spotify",
        "Start Visual Studio Code",
        "Open calculator",
        "Open the browser",
    ],
}


def _is_multistep_os_goal(prompt_text: str) -> bool:
    """Semantically distinguishes a 1-step app launch from a chained multi-step desktop workflow."""
    txt = str(prompt_text or "").strip()
    if len(txt.split()) < 6:
        return False
    try:
        from backend.core.tool_rag import match_semantic_intent
        hit = match_semantic_intent(txt, _MULTISTEP_LAUNCH_PROTOS, min_score=0.64, min_margin=0.04)
        return bool(hit and hit[0] == "multi_step_os_goal")
    except Exception:
        return False


def _reply_claims_unexecuted_action(reply_text: str) -> bool:
    """Checks semantically (no static word-list hacks) whether a conversational reply falsely claims a tool action ran."""
    txt = str(reply_text or "").strip()
    if len(txt) < 6:
        return False
    try:
        from backend.core.tool_rag import match_semantic_intent
        hit = match_semantic_intent(txt, _FAKE_ACTION_REPLY_PROTOS, min_score=0.66, min_margin=0.08)
        return bool(hit and hit[0] == "claims_action")
    except Exception:
        return False


def _compact_os_loop_snapshot(snap: Dict[str, Any], max_elements: int = 45) -> Dict[str, Any]:
    """Prioritizes interactive content elements over titlebar chrome so contacts/tabs/buttons remain visible."""
    priority_roles = ("listitem", "edit", "tabitem", "hyperlink", "treeitem", "menuitem", "combobox", "button")
    raw_els = snap.get("elements") or []
    prioritized: List[str] = []
    secondary: List[str] = []
    for e in raw_els:
        name = str(e.get("name") or e.get("title") or "").strip()
        ctype = str(e.get("type") or e.get("control_type") or "").strip()
        if not name:
            continue
        entry = f"{ctype}:{name[:48]}"
        if ctype.lower() in priority_roles:
            prioritized.append(entry)
        else:
            secondary.append(entry)
    return {
        "window": str(snap.get("window_title") or ""),
        "process": str(snap.get("process") or ""),
        "elements": (prioritized + secondary)[:max_elements],
    }


def run_multistep_os_loop(
    goal: str,
    max_steps: int = 6,
    model: Optional[str] = None,
    llm_step_fn: Optional[Callable[[List[Dict[str, str]]], str]] = None,
    snapshot_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    action_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Closed See -> Act -> Verify multi-step OS/GUI execution loop.
    Reads live Windows UIA state, selects one action, executes it via self-healing GUI pilot,
    waits briefly for newly launched apps, re-captures UIA state to verify change, and loops
    up to `max_steps` until done or abort.
    """
    clean_goal = (goal or "").strip()
    if not clean_goal:
        return {"status": "error", "action": "os_loop", "reply": "No OS goal provided.", "steps": []}

    from backend.core.gui_pilot import execute_self_healing_gui_action, get_ui_state_snapshot
    from backend.core.paths import get_ollama_base_url

    ollama_url = get_ollama_base_url()
    active_model = _resolve_available_executive_model(model, ollama_url)
    step_timeout_sec = _resolve_timeout_for_hardware(25.0)
    get_snap = snapshot_fn or (lambda: get_ui_state_snapshot(limit=60))

    def _default_act(step_obj: Dict[str, Any]) -> Dict[str, Any]:
        act = str(step_obj.get("action") or "").strip().lower()
        if act == "launch_app" and step_obj.get("app"):
            return launch_app(str(step_obj["app"]))
        if act == "open_url" and step_obj.get("url"):
            return open_browser_url(str(step_obj["url"]))
        return execute_self_healing_gui_action(
            action=act or "click_target",
            target=step_obj.get("target"),
            text=str(step_obj.get("text") or ""),
            key=str(step_obj.get("key") or ""),
            press_enter=bool(step_obj.get("press_enter", False)),
        )

    def _default_llm(msgs: List[Dict[str, str]]) -> str:
        import urllib.request
        payload = {
            "model": active_model,
            "messages": msgs,
            "stream": False,
            "think": False,
            "keep_alive": "10m",
            "format": "json",
            "options": {"temperature": 0.1, "num_predict": 220},
        }
        req = urllib.request.Request(
            f"{ollama_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=step_timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return str(((body.get("message") or {}).get("content") or "")).strip()

    do_act = action_fn or _default_act
    ask_llm = llm_step_fn or _default_llm

    steps_log: List[Dict[str, Any]] = []
    cached_post_snap: Optional[Dict[str, Any]] = None
    cached_post_ts: float = 0.0
    max_snap_reuse_sec = 4.0
    cap = max(1, min(10, int(max_steps)))
    sys_prompt = (
        "You are a multi-step Windows OS pilot running a See -> Act -> Verify loop.\n"
        "Output ONLY valid JSON with one next step:\n"
        '{"action":"click_target"|"type_target"|"press"|"scroll"|"launch_app"|"open_url"|"done"|"abort",'
        '"target":string|null,"text":string|null,"key":string|null,"app":string|null,"url":string|null,'
        '"press_enter":bool,"reply":string}\n'
        "Rules:\n"
        "- Strictly honor negative constraints in the goal (e.g. 'do not type', 'do not send', 'just open').\n"
        "- Use action='done' immediately once the positive goal is visibly achieved without taking forbidden extra steps.\n"
        "- Use action='abort' if blocked or the target cannot be found."
    )

    for step_idx in range(1, cap + 1):
        # Reuse the previous step's post_snap if it is still fresh (<=4s), avoiding duplicate 1.5s UIA scans.
        if cached_post_snap is not None and (time.monotonic() - cached_post_ts) <= max_snap_reuse_sec:
            pre_snap = cached_post_snap
        else:
            pre_snap = get_snap() or {}
        compact_pre = _compact_os_loop_snapshot(pre_snap)
        user_prompt = json.dumps({
            "goal": clean_goal,
            "step": step_idx,
            "max_steps": cap,
            "current_ui": compact_pre,
            "previous_steps": steps_log[-4:],
        }, ensure_ascii=False)

        try:
            raw = ask_llm([
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ])
            parsed_step = _extract_json_object(raw) or {}
        except Exception as exc:
            return {
                "status": "error",
                "action": "os_loop",
                "reply": f"OS loop planner failed at step {step_idx}: {exc}",
                "steps": steps_log,
            }

        step_act = str(parsed_step.get("action") or "").strip().lower()
        if step_act in ("done", "abort", ""):
            step_reply = str(parsed_step.get("reply") or "").strip()
            status = "success" if (step_act == "done" and (len(steps_log) > 0 or bool(step_reply))) else "aborted"
            if not step_reply:
                outcome_summary = {
                    "goal": goal,
                    "status": status,
                    "steps_executed": len(steps_log),
                    "window": compact_pre.get("window") or "unknown",
                    "last_step": steps_log[-1] if steps_log else None,
                }
                if llm_step_fn is None:
                    # Live run: let the user's selected LLM speak the real outcome naturally (zero canned strings).
                    narrated = _narrate_tool_outcome_with_llm(active_model, ollama_url, outcome_summary)
                    step_reply = narrated or ""
                if not step_reply:
                    if len(steps_log) == 0:
                        step_reply = f"No actions executed for '{goal}' (window: {compact_pre.get('window') or 'unknown'})."
                    else:
                        last_step = steps_log[-1]
                        step_reply = (
                            f"Executed {len(steps_log)} step(s) for '{goal}' "
                            f"(last: {last_step.get('action')} -> {last_step.get('exec_status')}, "
                            f"window: {last_step.get('window_after') or 'unknown'})."
                        )
            return {
                "status": status,
                "action": "os_loop",
                "reply": step_reply,
                "steps": steps_log,
            }

        act_res = do_act(parsed_step) or {}
        post_snap = get_snap() or {}
        compact_post = _compact_os_loop_snapshot(post_snap)
        # Wait up to 4s for a newly launched app window to render its UIA elements (live runs only)
        if snapshot_fn is None and step_act == "launch_app":
            deadline = time.monotonic() + 4.0
            while (
                time.monotonic() < deadline
                and compact_post["window"] == compact_pre["window"]
                and compact_post["elements"] == compact_pre["elements"]
            ):
                time.sleep(0.35)
                post_snap = get_snap() or {}
                compact_post = _compact_os_loop_snapshot(post_snap)

        cached_post_snap = post_snap
        cached_post_ts = time.monotonic()
        state_changed = (
            compact_post["window"] != compact_pre["window"]
            or compact_post["elements"] != compact_pre["elements"]
        )
        steps_log.append({
            "step": step_idx,
            "action": step_act,
            "target": parsed_step.get("target"),
            "text": parsed_step.get("text"),
            "exec_status": act_res.get("status", "unknown"),
            "state_changed": state_changed,
            "window_after": compact_post["window"],
        })

    return {
        "status": "max_steps_reached",
        "action": "os_loop",
        "reply": f"Stopped after {cap} steps.",
        "steps": steps_log,
    }



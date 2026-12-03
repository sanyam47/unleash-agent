"""
OS-Kernel & Container Sandbox Process Launchers.

Provides Popen-compatible shell spawning with real OS-level confinement:
1. `DockerContainerPopen`: Air-gapped ephemeral Linux container (`--network none`,
   `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, workspace-only mount).
2. `AppContainerPopen`: Native Windows AppContainer (`CreateAppContainerProfile` +
   `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` with ZERO capabilities -> kernel blocks
   reads/writes outside granted workspace & blocks all outbound network sockets).
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import uuid
from ctypes import wintypes
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple

if os.name == "nt":
    import msvcrt

_AC_LOCK = threading.Lock()
_AC_PROFILE_NAME = "unleash_agent_sandbox_v1"
_AC_SID_STR: Optional[str] = None
_GRANTED_AC_PATHS: Set[str] = set()

_DOCKER_BIN_FALLBACK = r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"


def _init_windows_win32_apis():
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    userenv = ctypes.windll.userenv
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPCWSTR,
        wintypes.LPVOID,
        wintypes.LPVOID,
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    return kernel32, advapi32, userenv


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", wintypes.LPVOID),
        ("Capabilities", wintypes.LPVOID),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
        ("lpAttributeList", wintypes.LPVOID),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


def _get_or_create_appcontainer_sid() -> Tuple[Any, str]:
    """Derives/creates the persistent Windows AppContainer SID and returns `(sid_ptr, sid_str)`."""
    kernel32, advapi32, userenv = _init_windows_win32_apis()
    sid_ptr = wintypes.LPVOID()
    hr = userenv.CreateAppContainerProfile(
        _AC_PROFILE_NAME,
        _AC_PROFILE_NAME,
        "Unleash Agent Kernel Sandbox",
        None,
        0,
        ctypes.byref(sid_ptr),
    )
    if not sid_ptr or hr not in (0, -2147024713):
        hr2 = userenv.DeriveAppContainerSidFromAppContainerName(_AC_PROFILE_NAME, ctypes.byref(sid_ptr))
        if hr2 != 0 or not sid_ptr:
            raise OSError(f"Failed to acquire AppContainer SID (hr={hex(hr)}, hr2={hex(hr2)})")

    sid_wstr = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_wstr)):
        advapi32.FreeSid(sid_ptr)
        raise ctypes.WinError()
    sid_str = str(sid_wstr.value)
    kernel32.LocalFree(sid_wstr)
    return sid_ptr, sid_str


def grant_appcontainer_access(target_path: Path, sid_str: Optional[str] = None) -> None:
    """Grants the AppContainer SID read/write ACL strictly on an explicit workspace/temp folder."""
    if os.name != "nt" or target_path is None:
        return
    resolved = str(Path(target_path).resolve())
    norm_key = resolved.lower()
    with _AC_LOCK:
        if norm_key in _GRANTED_AC_PATHS:
            return
        if not sid_str:
            sid_ptr, sid_str = _get_or_create_appcontainer_sid()
            ctypes.windll.advapi32.FreeSid(sid_ptr)
        Path(resolved).mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["icacls", resolved, "/grant", f"*{sid_str}:(OI)(CI)F"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            _GRANTED_AC_PATHS.add(norm_key)


class AppContainerPopen:
    """
    Popen-compatible wrapper spawning a Windows process inside an isolated AppContainer
    with zero network/library capabilities (`Capabilities = None`).
    """

    def __init__(self, command_line: str, cwd: str, env: Dict[str, str], grant_paths: Optional[List[Path]] = None):
        if os.name != "nt":
            raise RuntimeError("AppContainerPopen is Windows-only.")

        kernel32, advapi32, _ = _init_windows_win32_apis()
        self._kernel32 = kernel32
        self._advapi32 = advapi32
        self._closed = False
        self.returncode: Optional[int] = None

        sid_ptr, sid_str = _get_or_create_appcontainer_sid()
        try:
            for gp in grant_paths or []:
                grant_appcontainer_access(gp, sid_str=sid_str)

            def _mk_pipe(read_inherit: bool, write_inherit: bool) -> Tuple[wintypes.HANDLE, wintypes.HANDLE]:
                sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
                rh, wh = wintypes.HANDLE(), wintypes.HANDLE()
                if not kernel32.CreatePipe(ctypes.byref(rh), ctypes.byref(wh), ctypes.byref(sa), 0):
                    raise ctypes.WinError()
                if not read_inherit:
                    kernel32.SetHandleInformation(rh, 1, 0)
                if not write_inherit:
                    kernel32.SetHandleInformation(wh, 1, 0)
                return rh, wh

            in_r, in_w = _mk_pipe(True, False)
            out_r, out_w = _mk_pipe(False, True)
            err_r, err_w = _mk_pipe(False, True)

            sec_caps = _SECURITY_CAPABILITIES(sid_ptr, None, 0, 0)
            attr_size = ctypes.c_size_t(0)
            kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
                for h in (in_r, in_w, out_r, out_w, err_r, err_w):
                    kernel32.CloseHandle(h)
                raise ctypes.WinError()

            ok_attr = kernel32.UpdateProcThreadAttribute(
                attr_buf,
                0,
                0x00020009,  # PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES
                ctypes.byref(sec_caps),
                ctypes.sizeof(sec_caps),
                None,
                None,
            )
            if not ok_attr:
                kernel32.DeleteProcThreadAttributeList(attr_buf)
                for h in (in_r, in_w, out_r, out_w, err_r, err_w):
                    kernel32.CloseHandle(h)
                raise ctypes.WinError()

            si = _STARTUPINFOEXW()
            si.cb = ctypes.sizeof(_STARTUPINFOEXW)
            si.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
            si.hStdInput = in_r
            si.hStdOutput = out_w
            si.hStdError = err_w
            si.lpAttributeList = ctypes.cast(attr_buf, wintypes.LPVOID)

            # Deduplicate case-insensitive keys and encode UTF-16LE Unicode environment block
            dedup_env: Dict[str, str] = {}
            for k, v in env.items():
                if not k or "=" in k or "\x00" in str(k) or "\x00" in str(v):
                    continue
                dedup_env[str(k)] = str(v)
            eb_str = "\0".join(f"{k}={v}" for k, v in sorted(dedup_env.items(), key=lambda kv: kv[0].upper())) + "\0\0"
            eb_bytes = eb_str.encode("utf-16-le")
            env_buf = (ctypes.c_byte * len(eb_bytes)).from_buffer_copy(eb_bytes)

            pi = _PROCESS_INFORMATION()
            cmd_buf = ctypes.create_unicode_buffer(command_line)
            creation_flags = 0x00080000 | 0x08000000 | 0x00000400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
            ok = kernel32.CreateProcessW(
                None,
                cmd_buf,
                None,
                None,
                True,
                creation_flags,
                ctypes.byref(env_buf),
                str(cwd),
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            for h in (in_r, out_w, err_w):
                kernel32.CloseHandle(h)
            kernel32.DeleteProcThreadAttributeList(attr_buf)
            if not ok:
                for h in (in_w, out_r, err_r):
                    kernel32.CloseHandle(h)
                raise ctypes.WinError()

            kernel32.CloseHandle(pi.hThread)
            self._h_process = pi.hProcess
            self._handle = int(pi.hProcess)
            self.pid = int(pi.dwProcessId)

            self.stdin = os.fdopen(msvcrt.open_osfhandle(in_w.value, 0), "wb", buffering=0)
            self.stdout = os.fdopen(msvcrt.open_osfhandle(out_r.value, os.O_RDONLY), "rb", buffering=0)
            self.stderr = os.fdopen(msvcrt.open_osfhandle(err_r.value, os.O_RDONLY), "rb", buffering=0)
        finally:
            advapi32.FreeSid(sid_ptr)

    def poll(self) -> Optional[int]:
        if self.returncode is not None:
            return self.returncode
        if not self._h_process:
            return 0
        exit_code = wintypes.DWORD()
        if self._kernel32.GetExitCodeProcess(self._h_process, ctypes.byref(exit_code)):
            if exit_code.value != 259:  # STILL_ACTIVE
                self.returncode = int(ctypes.c_int32(exit_code.value).value)
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.returncode is not None:
            return self.returncode
        ms = 0xFFFFFFFF if timeout is None else max(0, int(timeout * 1000))
        res = self._kernel32.WaitForSingleObject(self._h_process, ms)
        if res == 0x00000102:  # WAIT_TIMEOUT
            raise subprocess.TimeoutExpired("AppContainer", timeout or 0)
        rc = self.poll()
        return 0 if rc is None else rc

    def close_handle(self) -> None:
        if not self._closed and self._h_process:
            try:
                self._kernel32.CloseHandle(self._h_process)
            except Exception:
                pass
            self._h_process = None
            self._handle = None
            self._closed = True

    def __del__(self):
        self.close_handle()


class DockerContainerPopen:
    """
    Popen-compatible persistent container shell backed by `docker run -d --network none`
    and `docker exec -i <cid> sh`.
    """

    def __init__(
        self,
        docker_bin: str,
        workspace_root: Path,
        image: str = "python:3.11-alpine",
    ):
        self.workspace_root = Path(workspace_root).resolve()
        self.container_name = f"unleash_pty_{uuid.uuid4().hex[:12]}"
        self.docker_bin = docker_bin
        cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

        ws_mount = str(self.workspace_root).replace("\\", "/")
        start_proc = subprocess.run(
            [
                docker_bin, "run", "-d", "--rm",
                "--name", self.container_name,
                "--network", "none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--cpus", "1.0",
                "--memory", "1g",
                "--pids-limit", "32",
                "-v", f"{ws_mount}:/workspace",
                "-w", "/workspace",
                image,
                "tail", "-f", "/dev/null",
            ],
            capture_output=True,
            text=True,
            timeout=15.0,
            creationflags=cflags,
        )
        if start_proc.returncode != 0:
            raise RuntimeError(f"Docker container start failed: {start_proc.stderr.strip()}")

        self._exec_proc = subprocess.Popen(
            [docker_bin, "exec", "-i", "-w", "/workspace", self.container_name, "sh"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=cflags,
        )
        self.stdin = self._exec_proc.stdin
        self.stdout = self._exec_proc.stdout
        self.stderr = self._exec_proc.stderr
        self.pid = self._exec_proc.pid
        self._handle = getattr(self._exec_proc, "_handle", None)

    @property
    def returncode(self) -> Optional[int]:
        return self._exec_proc.returncode

    def poll(self) -> Optional[int]:
        return self._exec_proc.poll()

    def wait(self, timeout: Optional[float] = None) -> int:
        return self._exec_proc.wait(timeout=timeout)

    def cleanup_container(self) -> None:
        cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            subprocess.run(
                [self.docker_bin, "rm", "-f", self.container_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8.0,
                creationflags=cflags,
                check=False,
            )
        except Exception:
            pass


def resolve_posix_container_path(host_path: str, workspace_root: str) -> str:
    """Maps a host path inside `workspace_root` to `/workspace/...` inside Docker."""
    try:
        rel = Path(host_path).resolve().relative_to(Path(workspace_root).resolve())
        rel_str = rel.as_posix()
        return "/workspace" if rel_str in ("", ".") else str(PurePosixPath("/workspace") / rel_str)
    except Exception:
        return "/workspace"

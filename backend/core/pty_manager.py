"""
Persistent Stateful PTY / Shell Session Manager (Step 4).

Provides:
1. Per-project persistent shell sessions (`cd`, env vars, and venv activations persist across calls).
2. Threaded non-blocking stdout/stderr ring buffers with monotonic byte/char offsets.
3. Hardened sandbox integration (`validate_sandboxed_command`, `get_sandboxed_shell_env`,
   `WindowsJobManager` memory + process-count limits, and full process-tree termination on timeout/kill).
4. Interactive & background session lifecycle (`start_background`, `send_input`, `read_output`, `kill_session`).
"""

from __future__ import annotations

import atexit
import codecs
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from backend.core.kernel_sandbox import (
    AppContainerPopen,
    DockerContainerPopen,
    resolve_posix_container_path,
)
from backend.core.sandbox import (
    SANDBOX_BASE_DIR,
    _kill_process_tree,
    WindowsJobManager,
    get_docker_cmd,
    get_sandboxed_shell_env,
    is_docker_available,
    is_within_workspace,
    validate_sandboxed_command,
)

_DOCKER_PROBE_CACHE: Tuple[float, bool] = (0.0, False)


def _cached_docker_available() -> bool:
    global _DOCKER_PROBE_CACHE
    now = time.monotonic()
    if (now - _DOCKER_PROBE_CACHE[0]) < 15.0:
        return _DOCKER_PROBE_CACHE[1]
    avail = is_docker_available()
    _DOCKER_PROBE_CACHE = (now, avail)
    return avail

# Generous limits for real dev/test shells while blocking runaway leaks / fork-bombs
PTY_JOB_MEMORY_BYTES = 1024 * 1024 * 1024  # 1 GB
PTY_JOB_MAX_PROCESSES = 32
MAX_RING_CHARS = 512 * 1024  # 512 KB per stream buffer
MAX_RETURN_CHARS = 12000
DEFAULT_IDLE_TTL_SEC = 900.0  # 15 minutes


class _RingTextBuffer:
    """Thread-safe append-only character ring buffer with monotonic cumulative offsets."""

    def __init__(self, max_chars: int = MAX_RING_CHARS):
        self._max_chars = max_chars
        self._chunks: Deque[str] = deque()
        self._total_chars = 0
        self._dropped_chars = 0

    @property
    def total_chars(self) -> int:
        return self._total_chars

    def append(self, text: str) -> None:
        if not text:
            return
        self._chunks.append(text)
        self._total_chars += len(text)
        while (self._total_chars - self._dropped_chars) > self._max_chars and len(self._chunks) > 1:
            oldest = self._chunks.popleft()
            self._dropped_chars += len(oldest)

    def read_since(self, offset: int) -> str:
        full = "".join(self._chunks)
        if offset <= self._dropped_chars:
            return full
        rel = offset - self._dropped_chars
        if rel >= len(full):
            return ""
        return full[rel:]

    def read_tail(self, max_lines: int = 120) -> str:
        full = "".join(self._chunks)
        if not full:
            return ""
        if max_lines <= 0:
            return full[-MAX_RETURN_CHARS:]
        lines = full.splitlines(keepends=True)
        return "".join(lines[-max_lines:])[-MAX_RETURN_CHARS:]


class PersistentShellSession:
    """
    A long-lived shell session backed by `cmd.exe /Q /D /K @echo off` on Windows
    or `/bin/bash --noprofile --norc` (with fallback `/bin/sh`) on POSIX.
    """

    def __init__(
        self,
        project_name: str,
        session_id: str,
        cwd: str,
        workspace_root: Optional[str] = None,
        allow_host_escape: bool = False,
        env_overrides: Optional[Dict[str, str]] = None,
    ):
        self.project_name = project_name
        self.session_id = session_id
        self.cwd = str(Path(cwd).resolve())
        self.workspace_root = str(Path(workspace_root).resolve()) if workspace_root else None
        self.allow_host_escape = bool(allow_host_escape)
        self.env_overrides = dict(env_overrides or {})

        self._lock = threading.Lock()
        self._io_cond = threading.Condition()
        self._proc: Optional[subprocess.Popen] = None
        self._job_manager: Optional[WindowsJobManager] = None
        self._out_buf = _RingTextBuffer()
        self._err_buf = _RingTextBuffer()
        self._combined_buf = _RingTextBuffer()
        self._out_thread: Optional[threading.Thread] = None
        self._err_thread: Optional[threading.Thread] = None
        self._stdout_eof = False
        self._stderr_eof = False
        self._exit_code: Optional[int] = None
        self._is_background = False
        self.isolation_engine = "host_pty" if self.allow_host_escape else (
            "windows_appcontainer_pty" if os.name == "nt" else "posix_sandbox_pty"
        )
        self.created_at = time.time()
        self.last_active = time.time()

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _build_env(self) -> Dict[str, str]:
        if self.allow_host_escape:
            env = dict(os.environ)
            env.update(
                {
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONIOENCODING": "utf-8",
                }
            )
            for k, v in self.env_overrides.items():
                env[str(k)] = str(v)
            return env
        ws_dir = Path(self.workspace_root) if self.workspace_root else Path(self.cwd)
        return get_sandboxed_shell_env(workspace_dir=ws_dir, extra_env=self.env_overrides)

    def _use_posix_shell_syntax(self) -> bool:
        return (os.name != "nt") or (self.isolation_engine == "docker_airgap_pty")

    def _start_shell(self, idle_park: bool = True) -> None:
        self._terminate_locked(keep_buffers=False)
        env = self._build_env()
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        pty_tmp_dir = SANDBOX_BASE_DIR / "_pty_tmp"
        pty_tmp_dir.mkdir(parents=True, exist_ok=True)
        spawn_cwd = str(pty_tmp_dir) if (os.name == "nt" and idle_park) else self.cwd

        # Tier 1 Kernel Isolation: Persistent air-gapped Docker container when Docker is running
        if not self.allow_host_escape and self.workspace_root and _cached_docker_available():
            try:
                self._proc = DockerContainerPopen(
                    docker_bin=get_docker_cmd(),
                    workspace_root=Path(self.workspace_root),
                )
                self.isolation_engine = "docker_airgap_pty"
            except Exception:
                self._proc = None

        # Tier 2 Kernel Isolation: Windows AppContainer (zero network caps, workspace-only ACL)
        if self._proc is None and os.name == "nt" and not self.allow_host_escape:
            comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
            grant_list: List[Path] = [pty_tmp_dir]
            ws_grant = Path(self.workspace_root or self.cwd)
            if ws_grant.exists():
                grant_list.append(ws_grant)
            ac_spawn_cwd = self.cwd if Path(self.cwd).exists() else spawn_cwd
            try:
                self._base_ac_env = dict(env)
                self._proc = AppContainerPopen(
                    command_line=f'"{comspec}" /Q /D /K @echo off',
                    cwd=ac_spawn_cwd,
                    env=env,
                    grant_paths=grant_list,
                )
                self.isolation_engine = "windows_appcontainer_pty"
            except Exception as ac_err:
                print(f"[AppContainer Notice]: Falling back to host PTY with job limits: {ac_err}")
                self._proc = None

        # Host / Fallback subprocess spawn
        if self._proc is None:
            popen_kwargs: Dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "bufsize": 0,
                "cwd": spawn_cwd,
                "env": env,
                "creationflags": creationflags,
            }
            if os.name == "nt":
                shell_cmd = ["cmd.exe", "/Q", "/D", "/K", "@echo off"]
                self.isolation_engine = "host_pty" if self.allow_host_escape else "windows_job_pty"
            else:
                bash_bin = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
                shell_cmd = [bash_bin, "--noprofile", "--norc"] if "bash" in bash_bin else [bash_bin]
                popen_kwargs["start_new_session"] = True
                self.isolation_engine = "host_pty" if self.allow_host_escape else "posix_sandbox_pty"
            self._proc = subprocess.Popen(shell_cmd, **popen_kwargs)

        self._stdout_eof = False
        self._stderr_eof = False
        self._exit_code = None

        if os.name == "nt" and self.isolation_engine != "docker_airgap_pty":
            try:
                jm = WindowsJobManager(
                    memory_limit_bytes=PTY_JOB_MEMORY_BYTES,
                    max_processes=PTY_JOB_MAX_PROCESSES,
                )
                if jm.is_active and getattr(self._proc, "_handle", None):
                    jm.assign_process(int(self._proc._handle))
                    self._job_manager = jm
                else:
                    jm.close()
            except Exception:
                self._job_manager = None

        self._out_thread = threading.Thread(
            target=self._reader_loop,
            args=(self._proc.stdout, self._out_buf, "stdout"),
            daemon=True,
        )
        self._err_thread = threading.Thread(
            target=self._reader_loop,
            args=(self._proc.stderr, self._err_buf, "stderr"),
            daemon=True,
        )
        self._out_thread.start()
        self._err_thread.start()

        # Drain startup banner / prompt deterministically on Windows/POSIX
        self._flush_startup_sentinel()

    def _reader_loop(self, stream: Any, buf: _RingTextBuffer, kind: str) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while stream is not None:
                chunk = stream.read(4096)
                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        clean_tail = tail.replace("\r", "")
                        with self._io_cond:
                            buf.append(clean_tail)
                            self._combined_buf.append(clean_tail)
                            self._io_cond.notify_all()
                    break
                text = decoder.decode(chunk, final=False).replace("\r", "")
                if text:
                    with self._io_cond:
                        buf.append(text)
                        self._combined_buf.append(text)
                        self._io_cond.notify_all()
        except Exception:
            pass
        finally:
            with self._io_cond:
                if kind == "stdout":
                    self._stdout_eof = True
                else:
                    self._stderr_eof = True
                self._io_cond.notify_all()

    def _flush_startup_sentinel(self) -> None:
        if not self.is_alive() or self._proc.stdin is None:
            return
        uid = uuid.uuid4().hex[:10]
        marker = f"__PTY_READY_{uid}__"
        if not self._use_posix_shell_syntax():
            payload = f"@echo off\r\n@echo {marker}\r\n"
        else:
            payload = f"printf '{marker}\\n'\n"
        with self._io_cond:
            start_off = self._out_buf.total_chars
        self._proc.stdin.write(payload.encode("utf-8", errors="replace"))
        self._proc.stdin.flush()

        deadline = time.monotonic() + 3.0
        with self._io_cond:
            while time.monotonic() < deadline:
                chunk = self._out_buf.read_since(start_off)
                if marker in chunk or self._stdout_eof or not self.is_alive():
                    break
                self._io_cond.wait(timeout=max(0.05, deadline - time.monotonic()))

    def ensure_started(self) -> None:
        with self._lock:
            if not self.is_alive():
                self._start_shell(idle_park=True)

    def execute_sync(
        self,
        command: str,
        timeout: int = 30,
        cwd: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Executes a command synchronously inside this persistent shell and preserves state."""
        cmd_clean = str(command or "").strip()
        if not cmd_clean:
            return {"status": "error", "error": "Command cannot be empty."}

        timeout = max(1, min(int(timeout or 30), 300))

        with self._lock:
            self.last_active = time.time()
            # If caller explicitly requests a valid subdirectory/directory shift
            requested_cwd = str(Path(cwd).resolve()) if cwd else None

            # Check safety BEFORE spawning shell process
            effective_cwd = requested_cwd or self.cwd
            safety = validate_sandboxed_command(
                cmd_clean,
                cwd=effective_cwd,
                workspace_root=self.workspace_root,
                allow_host_escape=self.allow_host_escape,
            )
            if not safety.get("allowed"):
                return {
                    "status": safety.get("status", "error"),
                    "error": safety.get("error", "Command blocked by sandbox policy."),
                    "requires_confirmation": bool(safety.get("requires_confirmation", False)),
                    "risk_level": safety.get("risk_level", "HIGH"),
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                    "isolation": self.isolation_engine,
                    "mode": "pty_sandbox_gate",
                }

            if not self.is_alive():
                if requested_cwd and os.path.isdir(requested_cwd):
                    self.cwd = requested_cwd
                self._start_shell(idle_park=False)
            elif requested_cwd and os.path.normcase(requested_cwd) != os.path.normcase(self.cwd) and self.isolation_engine == "windows_appcontainer_pty":
                if os.path.isdir(requested_cwd):
                    self.cwd = requested_cwd
                self._start_shell(idle_park=False)

            # Sync shell into effective session directory before running command, then park idle outside workspace
            target_run_cwd = requested_cwd or self.cwd
            pty_tmp_dir = SANDBOX_BASE_DIR / "_pty_tmp"
            pty_tmp_dir.mkdir(parents=True, exist_ok=True)
            idle_park_dir = str(pty_tmp_dir)

            uid = uuid.uuid4().hex[:12]
            out_prefix = f"__PTY_OUT_{uid}__:"
            env_marker = f"__PTY_ENV_{uid}__"
            end_marker = f"__PTY_END_{uid}__"
            err_marker = f"__PTY_ERR_{uid}__"

            with self._io_cond:
                out_start = self._out_buf.total_chars
                err_start = self._err_buf.total_chars

            norm_cmd = cmd_clean.replace("\r\n", "\n")
            is_ac = self.isolation_engine == "windows_appcontainer_pty"
            if not self._use_posix_shell_syntax():
                norm_cmd_nl = norm_cmd.replace("\n", "\r\n")
                if is_ac:
                    # AppContainer starts directly in `self.cwd`, captures @cd + @set delta, and exits cleanly to avoid CWD handle locks
                    script = (
                        f"@ver >nul\r\n"
                        f"{norm_cmd_nl}\r\n"
                        f'@set "__PTY_RC__=%ERRORLEVEL%"\r\n'
                        f"@echo off\r\n"
                        f"@echo {out_prefix}%__PTY_RC__%\r\n"
                        f"@cd\r\n"
                        f"@echo {env_marker}\r\n"
                        f"@set\r\n"
                        f"@echo {end_marker}\r\n"
                        f"@echo {err_marker} 1>&2\r\n"
                        f"@exit\r\n"
                    )
                else:
                    script = (
                        f'@if exist "{target_run_cwd}" cd /d "{target_run_cwd}"\r\n'
                        f"@ver >nul\r\n"
                        f"{norm_cmd_nl}\r\n"
                        f'@set "__PTY_RC__=%ERRORLEVEL%"\r\n'
                        f"@echo off\r\n"
                        f"@echo {out_prefix}%__PTY_RC__%\r\n"
                        f"@cd\r\n"
                        f'@cd /d "{idle_park_dir}"\r\n'
                        f"@echo {end_marker}\r\n"
                        f"@echo {err_marker} 1>&2\r\n"
                    )
            else:
                if self.isolation_engine == "docker_airgap_pty" and self.workspace_root:
                    container_cwd = resolve_posix_container_path(target_run_cwd, self.workspace_root)
                    cd_prefix = f'cd "{container_cwd}"\n'
                else:
                    cd_prefix = f'cd "{target_run_cwd}"\n' if target_run_cwd else ""
                script = (
                    f"{cd_prefix}"
                    f"true\n"
                    f"{norm_cmd}\n"
                    f"__PTY_RC__=$?\n"
                    f"printf '{out_prefix}%s\\n' \"$__PTY_RC__\"\n"
                    f"pwd\n"
                    f"printf '{end_marker}\\n'\n"
                    f"printf '{err_marker}\\n' >&2\n"
                )

            start_t = time.perf_counter()
            try:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(script.encode("utf-8", errors="replace"))
                self._proc.stdin.flush()
            except Exception as e:
                self._terminate_locked(keep_buffers=False)
                return {
                    "status": "error",
                    "error": f"Failed to write command to PTY stdin: {e}",
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                }

            deadline = time.monotonic() + float(timeout)
            timed_out = False
            proc_exited = False
            raw_out = ""
            raw_err = ""

            with self._io_cond:
                while True:
                    raw_out = self._out_buf.read_since(out_start)
                    raw_err = self._err_buf.read_since(err_start)
                    out_done = end_marker in raw_out and out_prefix in raw_out
                    err_done = err_marker in raw_err
                    if out_done and err_done:
                        break
                    if self._proc is None or (self._proc.poll() is not None and self._stdout_eof and self._stderr_eof):
                        proc_exited = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        timed_out = True
                        break
                    self._io_cond.wait(timeout=min(0.2, rem))

            dur = round(time.perf_counter() - start_t, 3)

            if timed_out:
                partial_out = _strip_partial_markers(raw_out, out_prefix, end_marker)[:MAX_RETURN_CHARS]
                partial_err = _strip_partial_markers(raw_err, err_marker)[:MAX_RETURN_CHARS]
                # Kill runaway child tree cleanly while preserving last verified cwd for respawn
                self._terminate_locked(keep_buffers=False)
                return {
                    "status": "error",
                    "timed_out": True,
                    "exit_code": -1,
                    "command": cmd_clean,
                    "stdout": partial_out,
                    "stderr": partial_err,
                    "error": f"Command timed out after {timeout} seconds (process tree terminated).",
                    "execution_time_sec": dur,
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                    "mode": "persistent_pty",
                }

            if proc_exited and (end_marker not in raw_out or out_prefix not in raw_out):
                rc = self._proc.returncode if self._proc is not None and self._proc.returncode is not None else 0
                clean_out = _strip_partial_markers(raw_out, out_prefix, end_marker)[:MAX_RETURN_CHARS]
                clean_err = _strip_partial_markers(raw_err, err_marker)[:MAX_RETURN_CHARS]
                self._terminate_locked(keep_buffers=False)
                return {
                    "status": "success" if rc == 0 else "error",
                    "exit_code": rc,
                    "command": cmd_clean,
                    "stdout": clean_out,
                    "stderr": clean_err,
                    "execution_time_sec": dur,
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                    "shell_exited": True,
                    "mode": "persistent_pty",
                }

            # Parse sentinel output cleanly
            idx_out = raw_out.find(out_prefix)
            idx_end = raw_out.find(end_marker, idx_out)
            clean_stdout = raw_out[:idx_out]
            if clean_stdout.endswith("\n") and idx_out > 0:
                pass  # preserve user newline naturally

            meta_block = raw_out[idx_out + len(out_prefix):idx_end]
            env_section = ""
            if env_marker in meta_block:
                meta_head, env_section = meta_block.split(env_marker, 1)
            else:
                meta_head = meta_block
            meta_lines = [ln.strip() for ln in meta_head.splitlines() if ln.strip()]
            exit_code = 0
            if meta_lines:
                m_rc = re.search(r"(-?\d+)", meta_lines[0])
                if m_rc:
                    exit_code = int(m_rc.group(1))
            observed_cwd = meta_lines[1] if len(meta_lines) >= 2 else self.cwd

            if is_ac:
                # Persist modified/added env vars from @set and close AppContainer handle so workspace locks release cleanly
                if env_section:
                    base_ci = {str(k).upper(): str(v) for k, v in getattr(self, "_base_ac_env", {}).items()}
                    for eln in env_section.splitlines():
                        if "=" in eln and not eln.startswith("="):
                            ek, ev = eln.split("=", 1)
                            ek_clean = ek.strip()
                            if not ek_clean or ek_clean.upper() in ("__PTY_RC__", "PROMPT", "ERRORLEVEL"):
                                continue
                            if base_ci.get(ek_clean.upper()) != ev:
                                self.env_overrides[ek_clean] = ev
                try:
                    if self._proc is not None:
                        self._proc.wait(timeout=1.5)
                except Exception:
                    pass
                self._terminate_locked(keep_buffers=True)
            if self.isolation_engine == "docker_airgap_pty" and self.workspace_root and observed_cwd.startswith("/workspace"):
                rel_obs = observed_cwd[len("/workspace"):].lstrip("/")
                observed_cwd = str((Path(self.workspace_root) / rel_obs).resolve()) if rel_obs else str(Path(self.workspace_root).resolve())

            idx_err = raw_err.find(err_marker)
            clean_stderr = raw_err[:idx_err] if idx_err != -1 else raw_err

            # Runtime post-command CWD jail verification (catches env var cd bypasses)
            if self.workspace_root and not self.allow_host_escape and observed_cwd:
                if not is_within_workspace(Path(observed_cwd), Path(self.workspace_root)):
                    # Revert shell immediately by terminating escaped shell tree; restore prior cwd
                    self._terminate_locked(keep_buffers=False)
                    return {
                        "status": "error",
                        "exit_code": -1,
                        "command": cmd_clean,
                        "stdout": clean_stdout[:MAX_RETURN_CHARS],
                        "stderr": clean_stderr[:MAX_RETURN_CHARS],
                        "error": f"SECURITY BLOCK: Command attempted to change directory outside workspace jail ('{observed_cwd}'). Session reset.",
                        "execution_time_sec": dur,
                        "session_id": self.session_id,
                        "cwd": self.cwd,
                        "isolation": self.isolation_engine,
                        "mode": "pty_sandbox_gate",
                    }
            if observed_cwd and os.path.isdir(observed_cwd):
                self.cwd = str(Path(observed_cwd).resolve())

            if self.isolation_engine == "windows_appcontainer_pty":
                cmd_low = cmd_clean.lower()
                err_low = clean_stderr.lower()
                is_node_cmd = any(tok in cmd_low for tok in ("node ", "node.exe", "npm ", "npx ", "tsc ")) or cmd_low.strip() in ("node", "npm", "npx", "tsc")
                if is_node_cmd and (exit_code in (9009, -1073741502) or "access is denied" in err_low):
                    clean_stderr = (
                        clean_stderr.rstrip()
                        + "\n[Sandbox Note]: Node.js cannot initialize inside a zero-capability Windows AppContainer "
                        "(ACL Access Denied / 0xC0000142). Do NOT search for node.exe in a loop; either turn on Docker Desktop "
                        "(for air-gapped Node.js execution) or report that Node.js runtime verification requires Docker.\n"
                    ).lstrip("\n")

            return {
                "status": "success" if exit_code == 0 else "error",
                "command": cmd_clean,
                "exit_code": exit_code,
                "stdout": clean_stdout[:MAX_RETURN_CHARS],
                "stderr": clean_stderr[:MAX_RETURN_CHARS],
                "execution_time_sec": dur,
                "session_id": self.session_id,
                "cwd": self.cwd,
                "isolation": self.isolation_engine,
                "mode": "persistent_pty",
            }

    def start_background(self, command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        """Runs a command asynchronously inside this dedicated PTY session without blocking."""
        cmd_clean = str(command or "").strip()
        if not cmd_clean:
            return {"status": "error", "error": "Command cannot be empty."}

        with self._lock:
            self.last_active = time.time()
            self._is_background = True
            if cwd and os.path.isdir(str(Path(cwd).resolve())):
                self.cwd = str(Path(cwd).resolve())

            safety = validate_sandboxed_command(
                cmd_clean,
                cwd=self.cwd,
                workspace_root=self.workspace_root,
                allow_host_escape=self.allow_host_escape,
            )
            if not safety.get("allowed"):
                return {
                    "status": safety.get("status", "error"),
                    "error": safety.get("error", "Command blocked by sandbox policy."),
                    "requires_confirmation": bool(safety.get("requires_confirmation", False)),
                    "session_id": self.session_id,
                    "cwd": self.cwd,
                }

            if not self.is_alive():
                self._start_shell(idle_park=False)

            with self._io_cond:
                start_off = self._combined_buf.total_chars
                out_off = self._out_buf.total_chars
                err_off = self._err_buf.total_chars

            norm_cmd = cmd_clean.replace("\r\n", "\n")
            if not self._use_posix_shell_syntax():
                payload = norm_cmd.replace("\n", "\r\n") + "\r\n"
            else:
                payload = norm_cmd + "\n"

            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write(payload.encode("utf-8", errors="replace"))
            self._proc.stdin.flush()

            # Brief settle to catch immediate errors or banner output
            time.sleep(0.18)

            with self._io_cond:
                out_preview = self._out_buf.read_since(out_off)[:MAX_RETURN_CHARS]
                err_preview = self._err_buf.read_since(err_off)[:MAX_RETURN_CHARS]
                next_off = self._combined_buf.total_chars
                if start_off == next_off:
                    pass

            alive = self.is_alive()
            return {
                "status": "running" if alive else "exited",
                "session_id": self.session_id,
                "pid": self.pid,
                "alive": alive,
                "cwd": self.cwd,
                "stdout": out_preview,
                "stderr": err_preview,
                "next_offset": next_off,
                "mode": "interactive_pty",
            }

    def send_input(self, text: str, append_newline: bool = True, wait_ms: int = 250) -> Dict[str, Any]:
        """Writes stdin text to an active PTY session and returns newly produced output."""
        with self._lock:
            self.last_active = time.time()
            if not self.is_alive() or self._proc is None or self._proc.stdin is None:
                return {
                    "status": "error",
                    "error": f"PTY session '{self.session_id}' is not running.",
                    "session_id": self.session_id,
                    "alive": False,
                }

            with self._io_cond:
                before_comb = self._combined_buf.total_chars
                before_out = self._out_buf.total_chars
                before_err = self._err_buf.total_chars

            payload = str(text or "")
            if append_newline:
                payload += "\n" if self._use_posix_shell_syntax() else "\r\n"

            try:
                self._proc.stdin.write(payload.encode("utf-8", errors="replace"))
                self._proc.stdin.flush()
            except Exception as e:
                return {
                    "status": "error",
                    "error": f"Failed sending stdin to PTY '{self.session_id}': {e}",
                    "session_id": self.session_id,
                    "alive": self.is_alive(),
                }

            wait_sec = max(0.05, min(float(wait_ms or 250) / 1000.0, 2.0))
            deadline = time.monotonic() + wait_sec
            with self._io_cond:
                while time.monotonic() < deadline:
                    if self._combined_buf.total_chars > before_comb and (time.monotonic() + 0.05) >= deadline:
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._io_cond.wait(timeout=min(0.08, rem))

                delta_out = self._out_buf.read_since(before_out)[:MAX_RETURN_CHARS]
                delta_err = self._err_buf.read_since(before_err)[:MAX_RETURN_CHARS]
                delta_comb = self._combined_buf.read_since(before_comb)[:MAX_RETURN_CHARS]
                next_off = self._combined_buf.total_chars

            return {
                "status": "success",
                "session_id": self.session_id,
                "alive": self.is_alive(),
                "stdout": delta_out,
                "stderr": delta_err,
                "output": delta_comb,
                "next_offset": next_off,
                "cwd": self.cwd,
            }

    def read_output(self, since_offset: Optional[int] = None, tail_lines: int = 120) -> Dict[str, Any]:
        """Reads buffered stdout/stderr output from this PTY session without blocking."""
        with self._lock:
            self.last_active = time.time()
            with self._io_cond:
                if since_offset is not None:
                    comb = self._combined_buf.read_since(max(0, int(since_offset)))[:MAX_RETURN_CHARS]
                else:
                    comb = self._combined_buf.read_tail(max_lines=int(tail_lines or 120))
                out_tail = self._out_buf.read_tail(max_lines=int(tail_lines or 120))
                err_tail = self._err_buf.read_tail(max_lines=int(tail_lines or 120))
                next_off = self._combined_buf.total_chars

            alive = self.is_alive()
            rc = None if alive else (self._proc.returncode if self._proc is not None else self._exit_code)
            return {
                "status": "success",
                "session_id": self.session_id,
                "alive": alive,
                "exit_code": rc,
                "output": comb,
                "stdout": out_tail,
                "stderr": err_tail,
                "next_offset": next_off,
                "cwd": self.cwd,
            }

    def _terminate_locked(self, keep_buffers: bool = True) -> None:
        proc = self._proc
        jm = self._job_manager
        self._proc = None
        self._job_manager = None
        if proc is not None:
            self._exit_code = proc.poll()
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None and proc.pid:
                _kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            cleanup_fn = getattr(proc, "cleanup_container", None)
            if callable(cleanup_fn):
                cleanup_fn()
            close_fn = getattr(proc, "close_handle", None)
            if callable(close_fn):
                close_fn()
        if jm is not None:
            jm.close()
        if not keep_buffers:
            with self._io_cond:
                self._io_cond.notify_all()

    def terminate(self) -> Dict[str, Any]:
        with self._lock:
            was_alive = self.is_alive()
            pid = self.pid
            self._terminate_locked(keep_buffers=True)
            return {
                "status": "success",
                "session_id": self.session_id,
                "killed": was_alive,
                "pid": pid,
                "alive": False,
            }


def _strip_partial_markers(text: str, *markers: str) -> str:
    cleaned = text
    for m in markers:
        if m and m in cleaned:
            cleaned = cleaned.split(m, 1)[0]
    return cleaned


class PTYSessionManager:
    """Global thread-safe coordinator for persistent project PTY sessions."""

    def __init__(self, idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC):
        self._idle_ttl_sec = idle_ttl_sec
        self._registry_lock = threading.Lock()
        self._sessions: Dict[Tuple[str, str], PersistentShellSession] = {}

    def _prune_idle_locked(self) -> None:
        now = time.time()
        expired = [
            key
            for key, sess in self._sessions.items()
            if (now - sess.last_active) > self._idle_ttl_sec and not sess._is_background
        ]
        for key in expired:
            sess = self._sessions.pop(key, None)
            if sess is not None:
                sess.terminate()

    def get_or_create(
        self,
        project_name: str,
        session_id: str = "default",
        cwd: Optional[str] = None,
        workspace_root: Optional[str] = None,
        allow_host_escape: bool = False,
    ) -> PersistentShellSession:
        proj = str(project_name or "default").strip() or "default"
        sid = str(session_id or "default").strip() or "default"
        eff_ws = str(Path(workspace_root).resolve()) if workspace_root else None
        eff_cwd = str(Path(cwd).resolve()) if cwd else (eff_ws or os.getcwd())

        with self._registry_lock:
            self._prune_idle_locked()
            key = (proj, sid)
            sess = self._sessions.get(key)
            if sess is not None:
                # If workspace root changed for a project, reset cleanly inside new workspace
                if eff_ws and sess.workspace_root and os.path.normcase(eff_ws) != os.path.normcase(sess.workspace_root):
                    sess.terminate()
                    sess = None
            if sess is None:
                sess = PersistentShellSession(
                    project_name=proj,
                    session_id=sid,
                    cwd=eff_cwd,
                    workspace_root=eff_ws,
                    allow_host_escape=allow_host_escape,
                )
                self._sessions[key] = sess
            return sess

    def run_command(
        self,
        project_name: str,
        command: str,
        cwd: Optional[str] = None,
        workspace_root: Optional[str] = None,
        timeout: int = 30,
        session_id: Optional[str] = None,
        background: bool = False,
        allow_host_escape: bool = False,
    ) -> Dict[str, Any]:
        sid = (session_id or "").strip()
        if background and (not sid or sid == "default"):
            sid = f"bg_{uuid.uuid4().hex[:6]}"
        elif not sid:
            sid = "default"

        # Pre-check initial cwd against workspace_root before creating/reusing session
        if workspace_root and cwd and not allow_host_escape:
            if not is_within_workspace(Path(cwd), Path(workspace_root)):
                return {
                    "status": "error",
                    "risk_level": "HIGH",
                    "error": f"SECURITY BLOCK: Working directory '{cwd}' escapes workspace jail '{workspace_root}'.",
                    "session_id": sid,
                }

        sess = self.get_or_create(
            project_name=project_name,
            session_id=sid,
            cwd=cwd,
            workspace_root=workspace_root,
            allow_host_escape=allow_host_escape,
        )
        if background:
            return sess.start_background(command, cwd=cwd)
        return sess.execute_sync(command, timeout=timeout, cwd=cwd)

    def send_input(
        self,
        project_name: str,
        session_id: str,
        text: str,
        append_newline: bool = True,
        wait_ms: int = 250,
    ) -> Dict[str, Any]:
        proj = str(project_name or "default").strip() or "default"
        sid = str(session_id or "default").strip() or "default"
        with self._registry_lock:
            sess = self._sessions.get((proj, sid))
        if sess is None:
            return {"status": "error", "error": f"No active PTY session '{sid}' for project '{proj}'."}
        return sess.send_input(text=text, append_newline=append_newline, wait_ms=wait_ms)

    def read_output(
        self,
        project_name: str,
        session_id: str,
        since_offset: Optional[int] = None,
        tail_lines: int = 120,
    ) -> Dict[str, Any]:
        proj = str(project_name or "default").strip() or "default"
        sid = str(session_id or "default").strip() or "default"
        with self._registry_lock:
            sess = self._sessions.get((proj, sid))
        if sess is None:
            return {"status": "error", "error": f"No active PTY session '{sid}' for project '{proj}'."}
        return sess.read_output(since_offset=since_offset, tail_lines=tail_lines)

    def kill_session(self, project_name: str, session_id: str) -> Dict[str, Any]:
        proj = str(project_name or "default").strip() or "default"
        sid = str(session_id or "default").strip() or "default"
        with self._registry_lock:
            sess = self._sessions.pop((proj, sid), None)
        if sess is None:
            return {"status": "error", "error": f"No PTY session '{sid}' found for project '{proj}'."}
        return sess.terminate()

    def list_sessions(self, project_name: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._registry_lock:
            items = []
            for (proj, sid), sess in self._sessions.items():
                if project_name and proj != project_name:
                    continue
                items.append(
                    {
                        "project_name": proj,
                        "session_id": sid,
                        "alive": sess.is_alive(),
                        "pid": sess.pid,
                        "cwd": sess.cwd,
                        "isolation": sess.isolation_engine,
                        "background": sess._is_background,
                        "last_active": round(sess.last_active, 2),
                    }
                )
            return items

    def shutdown_all(self) -> None:
        with self._registry_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.terminate()
            except Exception:
                pass


_GLOBAL_PTY_MANAGER = PTYSessionManager()


def get_pty_manager() -> PTYSessionManager:
    return _GLOBAL_PTY_MANAGER


atexit.register(_GLOBAL_PTY_MANAGER.shutdown_all)

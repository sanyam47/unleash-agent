"""
Persistent JSON-RPC 2.0 Language Server Protocol (LSP) Client & Daemon Manager.

Maintains warm background LSP processes per `(workspace_root, server_kind)`:
- Python: `pyright-langserver --stdio`
- TypeScript / JavaScript: `typescript-language-server --stdio`

Provides sub-second incremental diagnostics, go-to-definition, hover type signatures,
and semantic cross-file references without cold-restarting compilers on every edit.
"""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_EXT_TO_LANG_ID = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascriptreact",
}

_EXT_TO_SERVER_KIND = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "ts_js",
    ".tsx": "ts_js",
    ".js": "ts_js",
    ".mjs": "ts_js",
    ".cjs": "ts_js",
    ".jsx": "ts_js",
}


def resolve_cli_executable(tool_name: str) -> Optional[List[str]]:
    """
    Resolves CLI executables across PATH, Python Scripts, Windows `--user` Scripts,
    and Windows `%APPDATA%\\npm` so installed LSP servers work cleanly.
    """
    direct = shutil.which(tool_name)
    if direct:
        return [direct]

    candidates: List[Path] = []
    if os.name == "nt":
        for ext in (".exe", ".cmd", ".bat"):
            candidates.append(Path(sys.executable).parent / "Scripts" / f"{tool_name}{ext}")
            candidates.append(Path(sys.executable).parent / f"{tool_name}{ext}")
        for scheme in ("nt_user", "nt"):
            try:
                sp = sysconfig.get_path("scripts", scheme)
                if sp:
                    for ext in (".exe", ".cmd", ".bat"):
                        candidates.append(Path(sp) / f"{tool_name}{ext}")
            except Exception:
                pass
        appdata = os.environ.get("APPDATA")
        if appdata:
            for ext in (".cmd", ".exe", ".ps1"):
                candidates.append(Path(appdata) / "npm" / f"{tool_name}{ext}")
    else:
        candidates.append(Path(sys.executable).parent / tool_name)

    for c in candidates:
        if c.exists() and c.is_file():
            return [str(c)]

    if importlib.util.find_spec(tool_name.replace("-", "_")) is not None:
        return [sys.executable, "-m", tool_name.replace("-", "_")]
    return None


def resolve_tsserver_lib_path() -> Optional[str]:
    """Finds global or local `typescript/lib/tsserver.js` for `typescript-language-server`."""
    candidates: List[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "npm" / "node_modules" / "typescript" / "lib" / "tsserver.js")
    npm_cmd = shutil.which("tsc")
    if npm_cmd:
        p = Path(npm_cmd).resolve()
        candidates.append(p.parent / "node_modules" / "typescript" / "lib" / "tsserver.js")
    if os.name != "nt":
        for prefix in (Path("/usr/local/lib"), Path("/usr/lib"), Path.home() / ".npm-global" / "lib"):
            candidates.append(prefix / "node_modules" / "typescript" / "lib" / "tsserver.js")
    for c in candidates:
        if c.exists() and c.is_file():
            return str(c)
    return None


def _norm_uri(uri: str) -> str:
    if not uri:
        return ""
    if os.name == "nt":
        return urllib.parse.unquote(uri).lower()
    return urllib.parse.unquote(uri)


def _path_to_uri(path: Path) -> str:
    return Path(path).resolve().as_uri()


def _uri_to_path(uri: str) -> Optional[Path]:
    if not uri or not uri.startswith("file://"):
        return None
    try:
        parsed = urllib.parse.urlparse(uri)
        decoded_path = urllib.parse.unquote(parsed.path)
        if os.name == "nt":
            if len(decoded_path) >= 3 and decoded_path[0] == "/" and decoded_path[2] == ":":
                decoded_path = decoded_path[1:]
            p_str = decoded_path.replace("/", "\\")
        else:
            p_str = urllib.request.url2pathname(decoded_path)
        return Path(p_str).resolve()
    except Exception:
        return None


def _normalize_lsp_severity(sev: Optional[int]) -> str:
    if sev == 1:
        return "error"
    if sev == 2:
        return "warning"
    return "info"


class LSPServerClient:
    """Single JSON-RPC 2.0 stdio LSP server instance bound to a workspace root."""

    def __init__(self, workspace_root: Path, server_kind: str, server_cmd: List[str]):
        self.workspace_root = Path(workspace_root).resolve()
        self.server_kind = server_kind
        self.server_cmd = list(server_cmd)

        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._diag_cond = threading.Condition()
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None

        self._next_id = 1
        self._pending: Dict[int, Dict[str, Any]] = {}
        self._doc_versions: Dict[str, int] = {}
        self._doc_hashes: Dict[str, str] = {}
        self._diagnostics: Dict[str, List[Dict[str, Any]]] = {}
        self._diag_seq: Dict[str, int] = {}
        self._initialized = False
        self.last_used = time.time()

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, init_timeout: float = 10.0) -> bool:
        with self._lock:
            if self.is_alive() and self._initialized:
                return True
            self._stop_locked()

            cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            # Spawn with neutral cwd (`parent` or repo) while passing rootUri in initialize so OS never holds CWD handle lock on workspace
            neutral_cwd = str(Path(__file__).resolve().parent)
            try:
                self._proc = subprocess.Popen(
                    self.server_cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    cwd=neutral_cwd,
                    bufsize=0,
                    creationflags=cflags,
                )
            except Exception:
                self._proc = None
                return False

            self._initialized = False
            self._doc_versions.clear()
            self._doc_hashes.clear()
            self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
            self._reader_thread.start()

        root_uri = _path_to_uri(self.workspace_root)
        init_params: Dict[str, Any] = {
            "processId": os.getpid(),
            "rootUri": root_uri,
            "workspaceFolders": [{"uri": root_uri, "name": self.workspace_root.name}],
            "capabilities": {
                "textDocument": {
                    "synchronization": {"dynamicRegistration": False, "didSave": True},
                    "publishDiagnostics": {"relatedInformation": False},
                    "hover": {"contentFormat": ["plaintext", "markdown"]},
                    "definition": {"linkSupport": True},
                    "references": {},
                },
                "workspace": {"workspaceFolders": True},
            },
        }
        if self.server_kind == "ts_js":
            ts_lib = resolve_tsserver_lib_path()
            if ts_lib:
                init_params["initializationOptions"] = {"tsserver": {"path": ts_lib}}
        resp = self.send_request("initialize", init_params, timeout=init_timeout)
        if not isinstance(resp, dict) or "result" not in resp:
            self.stop()
            return False

        self.send_notification("initialized", {})
        self._initialized = True
        self.last_used = time.time()
        return True

    def _write_frame(self, payload: Dict[str, Any]) -> None:
        if not self.is_alive() or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("LSP server is not running.")
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            self._proc.stdin.write(header + body)
            self._proc.stdin.flush()

    def send_notification(self, method: str, params: Any) -> None:
        self._write_frame({"jsonrpc": "2.0", "method": method, "params": params})

    def send_request(self, method: str, params: Any, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
        if not self.is_alive():
            return None
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            ev = threading.Event()
            box: Dict[str, Any] = {"event": ev, "response": None}
            self._pending[req_id] = box

        try:
            self._write_frame({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            if not ev.wait(timeout=timeout):
                return None
            return box.get("response")
        except Exception:
            return None
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def _reader_loop(self) -> None:
        stdout = self._proc.stdout if self._proc else None
        try:
            while stdout is not None:
                headers: Dict[str, str] = {}
                while True:
                    raw_ln = stdout.readline()
                    if not raw_ln:
                        return
                    line = raw_ln.decode("ascii", errors="replace").strip()
                    if not line:
                        break
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                cl_str = headers.get("content-length")
                if not cl_str:
                    continue
                length = int(cl_str)
                body = b""
                while len(body) < length:
                    chunk = stdout.read(length - len(body))
                    if not chunk:
                        return
                    body += chunk

                try:
                    msg = json.loads(body.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and "method" not in msg:
                    req_id = msg["id"]
                    with self._lock:
                        box = self._pending.get(req_id)
                        if box is not None:
                            box["response"] = msg
                            box["event"].set()
                elif "id" in msg and "method" in msg:
                    # Reply cleanly to server-initiated requests so servers never block
                    meth = msg.get("method", "")
                    res_val: Any = [{}] if meth == "workspace/configuration" else None
                    try:
                        self._write_frame({"jsonrpc": "2.0", "id": msg["id"], "result": res_val})
                    except Exception:
                        pass
                elif msg.get("method") == "textDocument/publishDiagnostics":
                    params = msg.get("params") or {}
                    uri_key = _norm_uri(str(params.get("uri") or ""))
                    diags: List[Dict[str, Any]] = []
                    for d in params.get("diagnostics") or []:
                        rng = (d.get("range") or {}).get("start") or {}
                        code_val = d.get("code")
                        src_val = d.get("source") or self.server_kind
                        diags.append(
                            {
                                "line": int(rng.get("line", 0) or 0) + 1,
                                "col": int(rng.get("character", 0) or 0) + 1,
                                "severity": _normalize_lsp_severity(d.get("severity")),
                                "code": str(code_val) if code_val is not None else str(src_val),
                                "message": str(d.get("message") or ""),
                                "source": "lsp",
                            }
                        )
                    with self._diag_cond:
                        self._diagnostics[uri_key] = diags
                        self._diag_seq[uri_key] = self._diag_seq.get(uri_key, 0) + 1
                        self._diag_cond.notify_all()
        except Exception:
            pass

    def sync_document(self, file_path: Path, text: Optional[str] = None) -> Tuple[str, str, bool]:
        """Synchronizes document text via `didOpen` / `didChange`. Returns `(uri, uri_key, changed)`."""
        self.last_used = time.time()
        resolved = Path(file_path).resolve()
        if text is None:
            text = resolved.read_text(encoding="utf-8", errors="replace")

        uri = _path_to_uri(resolved)
        uri_key = _norm_uri(uri)
        text_hash = hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()
        lang_id = _EXT_TO_LANG_ID.get(resolved.suffix.lower(), "plaintext")

        if self._doc_hashes.get(uri_key) == text_hash and uri_key in self._doc_versions:
            return uri, uri_key, False

        ver = self._doc_versions.get(uri_key, 0) + 1
        self._doc_versions[uri_key] = ver
        self._doc_hashes[uri_key] = text_hash

        if ver == 1:
            self.send_notification(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": lang_id,
                        "version": ver,
                        "text": text,
                    }
                },
            )
        else:
            self.send_notification(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": ver},
                    "contentChanges": [{"text": text}],
                },
            )
        return uri, uri_key, True

    def get_diagnostics(self, file_path: Path, text: Optional[str] = None, wait_sec: float = 2.0) -> Optional[List[Dict[str, Any]]]:
        if not self.start():
            return None
        with self._diag_cond:
            resolved = Path(file_path).resolve()
            uri_key = _norm_uri(_path_to_uri(resolved))
            prev_seq = self._diag_seq.get(uri_key, 0)

        _, uri_key, changed = self.sync_document(file_path, text=text)
        if not changed and uri_key in self._diagnostics:
            return list(self._diagnostics.get(uri_key) or [])

        # Cold open (`ver <= 1`) loads workspace/stdlib/tsconfig after emitting an initial empty syntax packet,
        # so give ver == 1 a wider budget; warm edits settle sub-second.
        is_cold_open = self._doc_versions.get(uri_key, 0) <= 1
        effective_wait = max(wait_sec, 8.0 if (is_cold_open and self.server_kind == "ts_js") else (7.0 if is_cold_open else wait_sec))
        settle_after_empty = (2.5 if is_cold_open else 0.45) if self.server_kind == "ts_js" else (1.5 if is_cold_open else 0.35)
        deadline = time.monotonic() + max(0.3, effective_wait)
        first_empty_at: Optional[float] = None
        last_seen_seq = prev_seq

        with self._diag_cond:
            while True:
                now = time.monotonic()
                if now >= deadline:
                    break
                cur_seq = self._diag_seq.get(uri_key, 0)
                if cur_seq > last_seen_seq:
                    last_seen_seq = cur_seq
                    cur_diags = self._diagnostics.get(uri_key) or []
                    if cur_diags:
                        break
                    if first_empty_at is None:
                        first_empty_at = now
                if first_empty_at is not None and (now - first_empty_at) >= settle_after_empty:
                    break
                step_wait = 0.08 if first_empty_at is not None else 0.15
                self._diag_cond.wait(timeout=min(step_wait, max(0.02, deadline - now)))
            if last_seen_seq == prev_seq and uri_key not in self._diagnostics:
                return None
            return list(self._diagnostics.get(uri_key) or [])

    def _format_locations(self, result: Any) -> List[Dict[str, Any]]:
        if not result:
            return []
        items = result if isinstance(result, list) else [result]
        out: List[Dict[str, Any]] = []
        for it in items[:25]:
            if not isinstance(it, dict):
                continue
            target_uri = it.get("targetUri") or it.get("uri")
            rng = it.get("targetSelectionRange") or it.get("range") or {}
            start = rng.get("start") or {}
            p = _uri_to_path(str(target_uri or ""))
            if p is None:
                continue
            try:
                rel = p.relative_to(self.workspace_root).as_posix()
            except ValueError:
                rel = str(p)
            line_1 = int(start.get("line", 0) or 0) + 1
            col_1 = int(start.get("character", 0) or 0) + 1
            preview = ""
            try:
                if p.exists() and p.is_file():
                    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                    if 1 <= line_1 <= len(lines):
                        preview = lines[line_1 - 1].strip()[:140]
            except Exception:
                pass
            out.append({"file": rel, "line": line_1, "col": col_1, "preview": preview})
        return out

    def goto_definition(self, file_path: Path, line_1based: int, col_1based: int) -> List[Dict[str, Any]]:
        if not self.start():
            return []
        uri, _, _ = self.sync_document(file_path)
        resp = self.send_request(
            "textDocument/definition",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line_1based - 1), "character": max(0, col_1based - 1)},
            },
        )
        return self._format_locations((resp or {}).get("result"))

    def find_references(self, file_path: Path, line_1based: int, col_1based: int) -> List[Dict[str, Any]]:
        if not self.start():
            return []
        uri, _, _ = self.sync_document(file_path)
        resp = self.send_request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line_1based - 1), "character": max(0, col_1based - 1)},
                "context": {"includeDeclaration": True},
            },
        )
        return self._format_locations((resp or {}).get("result"))

    def hover(self, file_path: Path, line_1based: int, col_1based: int) -> Dict[str, Any]:
        if not self.start():
            return {}
        uri, _, _ = self.sync_document(file_path)
        resp = self.send_request(
            "textDocument/hover",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line_1based - 1), "character": max(0, col_1based - 1)},
            },
        )
        res = (resp or {}).get("result")
        if not isinstance(res, dict):
            return {}
        contents = res.get("contents")
        if isinstance(contents, dict):
            txt = str(contents.get("value") or "")
        elif isinstance(contents, list):
            parts = [str(c.get("value") if isinstance(c, dict) else c) for c in contents]
            txt = "\n".join(parts)
        else:
            txt = str(contents or "")
        return {"contents": txt.strip()[:1200]}

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                if os.name == "nt":
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    except Exception:
                        pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


class LSPManager:
    """Thread-safe pool of persistent per-workspace LSP servers."""

    def __init__(self, idle_ttl_sec: float = 600.0):
        self._idle_ttl_sec = idle_ttl_sec
        self._lock = threading.Lock()
        self._clients: Dict[Tuple[str, str], LSPServerClient] = {}

    def _server_command(self, server_kind: str) -> Optional[List[str]]:
        if server_kind == "python":
            cmd = resolve_cli_executable("pyright-langserver")
            return (cmd + ["--stdio"]) if cmd else None
        if server_kind == "ts_js":
            cmd = resolve_cli_executable("typescript-language-server")
            return (cmd + ["--stdio"]) if cmd else None
        return None

    def get_client(self, workspace_root: Path, file_ext: str) -> Optional[LSPServerClient]:
        kind = _EXT_TO_SERVER_KIND.get(file_ext.lower())
        if not kind:
            return None
        ws = Path(workspace_root).resolve()
        ws_key = str(ws).lower() if os.name == "nt" else str(ws)

        with self._lock:
            now = time.time()
            stale = [k for k, c in self._clients.items() if (now - c.last_used) > self._idle_ttl_sec]
            for k in stale:
                c = self._clients.pop(k, None)
                if c:
                    c.stop()

            client = self._clients.get((ws_key, kind))
            if client is not None and not client.is_alive():
                client = None
                self._clients.pop((ws_key, kind), None)
            if client is None:
                cmd = self._server_command(kind)
                if not cmd:
                    return None
                client = LSPServerClient(ws, kind, cmd)
                self._clients[(ws_key, kind)] = client
            return client

    def get_diagnostics(
        self,
        workspace_root: Path,
        file_path: Path,
        content: Optional[str] = None,
        wait_sec: float = 2.0,
    ) -> Optional[List[Dict[str, Any]]]:
        client = self.get_client(workspace_root, Path(file_path).suffix)
        if client is None:
            return None
        return client.get_diagnostics(file_path, text=content, wait_sec=wait_sec)

    def lsp_query(
        self,
        workspace_root: Path,
        file_path: Path,
        action: str,
        line: int = 1,
        col: int = 1,
    ) -> Dict[str, Any]:
        client = self.get_client(workspace_root, Path(file_path).suffix)
        if client is None:
            return {"status": "error", "error": f"No LSP server available for '{Path(file_path).suffix}'."}
        act = str(action or "definition").strip().lower()
        if act in ("definition", "goto", "goto_definition"):
            locs = client.goto_definition(file_path, line, col)
            return {"status": "success", "action": "definition", "server": client.server_kind, "locations": locs}
        if act in ("references", "find_references", "refs"):
            locs = client.find_references(file_path, line, col)
            return {"status": "success", "action": "references", "server": client.server_kind, "locations": locs}
        if act == "hover":
            hv = client.hover(file_path, line, col)
            return {"status": "success", "action": "hover", "server": client.server_kind, **hv}
        return {"status": "error", "error": f"Unknown LSP action '{action}'. Use 'definition', 'references', or 'hover'."}

    def active_servers(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "workspace": str(c.workspace_root),
                    "server": c.server_kind,
                    "alive": c.is_alive(),
                    "pid": c._proc.pid if c._proc else None,
                }
                for c in self._clients.values()
            ]

    def shutdown_workspace(self, workspace_root: Path) -> None:
        ws = str(Path(workspace_root).resolve())
        ws_key = ws.lower() if os.name == "nt" else ws
        with self._lock:
            keys = [k for k in self._clients if k[0] == ws_key]
            clients = [self._clients.pop(k) for k in keys]
        for c in clients:
            c.stop()

    def shutdown_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            c.stop()


_GLOBAL_LSP_MANAGER = LSPManager()


def get_lsp_manager() -> LSPManager:
    return _GLOBAL_LSP_MANAGER


atexit.register(_GLOBAL_LSP_MANAGER.shutdown_all)

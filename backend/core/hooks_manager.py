"""
Declarative Lifecycle Hooks Manager (Step 5).

Supports project-level `.unleash/hooks.json` with:
- PreToolUse: matcher regex + optional block_patterns / shell command (exit != 0 blocks tool)
- PostToolUse: matcher regex + optional file_extensions + formatter/check command ([HOOK] feedback)
- Stop: final verification command run before Final Answer concludes (exit != 0 re-prompts agent)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core.sandbox import get_sandboxed_shell_env, validate_sandboxed_command

_HOOK_CACHE_LOCK = threading.Lock()
_HOOK_CACHE: Dict[str, Tuple[float, Dict[str, List[Dict[str, Any]]]]] = {}

DEFAULT_HOOK_TIMEOUT_SEC = 15
MAX_HOOK_TIMEOUT_SEC = 60
MAX_HOOK_OUTPUT_CHARS = 1500


def _resolve_hooks_file(workspace_dir: Optional[Path]) -> Optional[Path]:
    env_path = str(os.environ.get("UNLEASH_HOOKS_CONFIG") or "").strip()
    if env_path:
        p = Path(env_path)
        if p.exists() and p.is_file():
            return p
    if workspace_dir is None:
        return None
    cand = Path(workspace_dir) / ".unleash" / "hooks.json"
    if cand.exists() and cand.is_file():
        return cand
    return None


def load_project_hooks(workspace_dir: Optional[Path]) -> Dict[str, List[Dict[str, Any]]]:
    """Loads `.unleash/hooks.json` with mtime caching for near-zero overhead when absent."""
    hooks_file = _resolve_hooks_file(workspace_dir)
    if hooks_file is None:
        return {}
    key = str(hooks_file.resolve())
    try:
        mtime = hooks_file.stat().st_mtime
    except Exception:
        return {}

    with _HOOK_CACHE_LOCK:
        cached = _HOOK_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]

    try:
        raw = json.loads(hooks_file.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return {}
        normalized: Dict[str, List[Dict[str, Any]]] = {}
        for phase in ("PreToolUse", "PostToolUse", "Stop"):
            items = raw.get(phase)
            if isinstance(items, list):
                normalized[phase] = [dict(it) for it in items if isinstance(it, dict)]
        with _HOOK_CACHE_LOCK:
            _HOOK_CACHE[key] = (mtime, normalized)
        return normalized
    except Exception:
        return {}


def _extract_target_file(args: Optional[Dict[str, Any]]) -> str:
    if not isinstance(args, dict):
        return ""
    return str(args.get("file_path") or args.get("path") or args.get("filename") or "").strip()


def _hook_matches(spec: Dict[str, Any], tool_name: str, args: Optional[Dict[str, Any]]) -> bool:
    matcher = str(spec.get("matcher") or ".*").strip()
    try:
        if not re.search(matcher, tool_name or "", re.IGNORECASE):
            return False
    except re.error:
        if matcher != tool_name:
            return False

    exts = spec.get("file_extensions")
    if isinstance(exts, list) and exts:
        target = _extract_target_file(args).lower()
        if not target:
            return False
        norm_exts = {str(e).lower() if str(e).startswith(".") else f".{str(e).lower()}" for e in exts}
        if not any(target.endswith(ext) for ext in norm_exts):
            return False
    return True


def _run_hook_command(
    spec: Dict[str, Any],
    phase: str,
    workspace_dir: Path,
    tool_name: str = "",
    args: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    raw_cmd = str(spec.get("command") or "").strip()
    if not raw_cmd:
        return {"exit_code": 0, "stdout": "", "stderr": "", "skipped": True}

    ws_resolved = Path(workspace_dir).resolve()
    target_file = _extract_target_file(args)
    cmd = (
        raw_cmd.replace("{tool}", tool_name)
        .replace("{file_path}", target_file)
        .replace("{workspace}", str(ws_resolved))
    )

    safety = validate_sandboxed_command(
        cmd,
        cwd=str(ws_resolved),
        workspace_root=str(ws_resolved),
        allow_host_escape=False,
    )
    if not safety.get("allowed"):
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": safety.get("error") or "Hook command rejected by sandbox gate.",
            "sandbox_blocked": True,
        }

    timeout = max(1, min(int(spec.get("timeout") or DEFAULT_HOOK_TIMEOUT_SEC), MAX_HOOK_TIMEOUT_SEC))
    env = get_sandboxed_shell_env(
        workspace_dir=ws_resolved,
        extra_env={
            "UNLEASH_HOOK_EVENT": phase,
            "UNLEASH_HOOK_TOOL": tool_name,
            "UNLEASH_HOOK_FILE": target_file,
            "UNLEASH_HOOK_WORKSPACE": str(ws_resolved),
            "UNLEASH_HOOK_ARGS_JSON": json.dumps(args or {}, ensure_ascii=False)[:2000],
        },
    )

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(ws_resolved),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
        )
        return {
            "exit_code": proc.returncode,
            "stdout": (proc.stdout or "")[:MAX_HOOK_OUTPUT_CHARS],
            "stderr": (proc.stderr or "")[:MAX_HOOK_OUTPUT_CHARS],
        }
    except subprocess.TimeoutExpired:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Hook timed out after {timeout}s.",
            "timed_out": True,
        }
    except Exception as exc:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": str(exc),
        }


def run_pre_tool_hooks(
    workspace_dir: Optional[Path],
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Runs matching `PreToolUse` hooks.
    Returns `{"allowed": True}` or `{"allowed": False, "hook_name": str, "reason": str}`.
    """
    if workspace_dir is None:
        return {"allowed": True}
    hooks = load_project_hooks(workspace_dir).get("PreToolUse") or []
    if not hooks:
        return {"allowed": True}

    args_blob = json.dumps(args or {}, ensure_ascii=False)
    for idx, spec in enumerate(hooks):
        if not _hook_matches(spec, tool_name, args):
            continue
        label = str(spec.get("name") or f"PreToolUse#{idx + 1}")

        # Fast inline regex block patterns against tool args
        for pat in spec.get("block_patterns") or []:
            try:
                if re.search(str(pat), args_blob, re.IGNORECASE):
                    return {
                        "allowed": False,
                        "hook_name": label,
                        "reason": str(spec.get("reason") or f"Matched block pattern '{pat}'."),
                    }
            except re.error:
                continue

        res = _run_hook_command(spec, "PreToolUse", Path(workspace_dir), tool_name=tool_name, args=args)
        out_txt = (res.get("stdout") or "").strip()
        if out_txt.startswith("{"):
            try:
                parsed = json.loads(out_txt)
                if isinstance(parsed, dict) and parsed.get("allow") is False:
                    return {
                        "allowed": False,
                        "hook_name": label,
                        "reason": str(parsed.get("reason") or f"Blocked by hook {label}."),
                    }
            except Exception:
                pass
        if res.get("exit_code", 0) != 0:
            detail = (res.get("stderr") or out_txt or f"exit_code={res.get('exit_code')}").strip()
            return {
                "allowed": False,
                "hook_name": label,
                "reason": detail[:400],
            }
    return {"allowed": True}


def run_post_tool_hooks(
    workspace_dir: Optional[Path],
    tool_name: str,
    args: Optional[Dict[str, Any]],
    tool_result: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Runs matching `PostToolUse` hooks after tool execution.
    Returns `{"notes": [...], "hook_errors": [...]}`.
    """
    if workspace_dir is None:
        return {"notes": [], "hook_errors": []}
    hooks = load_project_hooks(workspace_dir).get("PostToolUse") or []
    if not hooks:
        return {"notes": [], "hook_errors": []}

    is_tool_err = isinstance(tool_result, dict) and tool_result.get("status") == "error"
    notes: List[str] = []
    hook_errors: List[str] = []

    for idx, spec in enumerate(hooks):
        if is_tool_err and not bool(spec.get("run_on_error", False)):
            continue
        if not _hook_matches(spec, tool_name, args):
            continue
        label = str(spec.get("name") or f"PostToolUse#{idx + 1}")
        res = _run_hook_command(spec, "PostToolUse", Path(workspace_dir), tool_name=tool_name, args=args)
        if res.get("skipped"):
            continue
        out_msg = (res.get("stdout") or "").strip()
        err_msg = (res.get("stderr") or "").strip()
        if res.get("exit_code", 0) == 0:
            if out_msg:
                notes.append(f"[HOOK:{label}] {out_msg[:400]}")
        else:
            detail = (err_msg or out_msg or f"exit_code={res.get('exit_code')}").strip()
            hook_errors.append(f"[HOOK:{label} FAILED] {detail[:400]}")

    return {"notes": notes, "hook_errors": hook_errors}


def run_stop_hooks(
    workspace_dir: Optional[Path],
    modified_files: Optional[List[str]] = None,
    steps: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Runs `Stop` hooks prior to finalizing the agent's Final Answer.
    Returns `{"allowed": True, "notes": [...]}` or `{"allowed": False, "hook_name": str, "reason": str}`.
    """
    if workspace_dir is None:
        return {"allowed": True, "notes": []}
    hooks = load_project_hooks(workspace_dir).get("Stop") or []
    if not hooks:
        return {"allowed": True, "notes": []}

    notes: List[str] = []
    meta_args = {
        "modified_files": list(modified_files or [])[:25],
        "step_count": len(steps or []),
    }
    for idx, spec in enumerate(hooks):
        label = str(spec.get("name") or f"Stop#{idx + 1}")
        res = _run_hook_command(spec, "Stop", Path(workspace_dir), tool_name="Stop", args=meta_args)
        if res.get("skipped"):
            continue
        out_msg = (res.get("stdout") or "").strip()
        err_msg = (res.get("stderr") or "").strip()
        if res.get("exit_code", 0) != 0:
            detail = (err_msg or out_msg or f"exit_code={res.get('exit_code')}").strip()
            return {
                "allowed": False,
                "hook_name": label,
                "reason": detail[:600],
            }
        if out_msg:
            notes.append(f"[STOP HOOK:{label}] {out_msg[:300]}")

    return {"allowed": True, "notes": notes}

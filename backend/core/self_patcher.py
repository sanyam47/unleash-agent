"""
Sandboxed Self-Patching Orchestrator & Trajectory Harvester.

Allows Unleash-Agent to propose surgical improvements to its own non-critical source modules
WITHOUT ever risking live app corruption or allowing a small model to weaken safety checks:

  1. Immutable Core Protection: blocks edits to security_scanner, self_patcher, sandbox guards,
     and existing backend/tests/.
  2. Isolated Sandbox Workspace: every attempt runs inside backend/data/self_patches/<patch_id>/.
  3. Blast-Radius Limit: rejects oversized diffs (default max_diff_lines=120).
  4. Deterministic Gates: AST/syntax check + security_scanner.audit_workspace_security() +
     isolated regression test execution + baseline verification callback.
  5. Model Escalation: retries with a stronger/fallback model after `escalate_after_round`.
  6. Safe Rollout & Auto-Rollback: backs up original file (+ git HEAD ref), applies only `verified`
     patches, runs post-apply healthcheck, and auto-reverts immediately on failure.
  7. Trajectory Harvesting: appends verified patches as JSONL to trajectories.jsonl for Model Forge
     QLoRA weight-level self-improvement.
"""

from __future__ import annotations

import ast
import difflib
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.core.paths import BASE_DIR, get_ollama_base_url
from backend.core.security_scanner import audit_workspace_security

REPO_ROOT = Path(BASE_DIR).resolve()
SELF_PATCH_ROOT = Path(__file__).resolve().parent.parent / "data" / "self_patches"
SELF_PATCH_ROOT.mkdir(parents=True, exist_ok=True)
TRAJECTORIES_PATH = SELF_PATCH_ROOT / "trajectories.jsonl"

_PATCH_LOCK = threading.RLock()
_ACTIVE_PATCH_THREADS: Dict[str, threading.Thread] = {}

# Safety-critical files that self-modification may NEVER alter
PROTECTED_EXACT = {
    "backend/core/security_scanner.py",
    "backend/core/self_patcher.py",
    "backend/core/sandbox.py",
    "backend/core/kernel_sandbox.py",
    "backend/core/permission_controller.py",
    "backend/core/prompt_injection_guard.py",
    "backend/core/secret_scrubber.py",
    "backend/core/workspace_validator.py",
    "backend/tests/run_ci_gate.py",
}
PROTECTED_PREFIXES = (
    "backend/tests/",
    ".git/",
    "venv/",
    "backend/data/",
)
ALLOWED_PREFIXES = (
    "backend/core/",
    "backend/api/",
    "backend/scripts/",
    "frontend/js/",
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_patch_id(patch_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "", str(patch_id or "")).strip()
    return cleaned or f"patch_{int(time.time() * 1000)}"


def _patch_dir(patch_id: str) -> Path:
    d = SELF_PATCH_ROOT / _sanitize_patch_id(patch_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _normalize_rel_path(target_rel_path: str) -> str:
    import posixpath
    raw = str(target_rel_path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm == "." else norm


def validate_patch_target(target_rel_path: str) -> Tuple[bool, str, Optional[Path]]:
    """Checks that target is a safe, existing, non-protected source file inside the repo."""
    raw = str(target_rel_path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
        return False, f"Invalid or absolute path: '{target_rel_path}'", None
    rel = _normalize_rel_path(raw)
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return False, f"Invalid or traversing path: '{target_rel_path}'", None

    # Resolve real filesystem path and re-derive canonical repo-relative path
    full = (REPO_ROOT / rel).resolve()
    try:
        canonical_rel = full.relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return False, f"Resolved path escapes repository root: '{rel}'", None

    # Case-insensitive checks close Windows casing bypasses (e.g. SELF_PATCHER.py)
    canon_l = canonical_rel.lower()
    protected_exact_l = {p.lower() for p in PROTECTED_EXACT}
    protected_prefs_l = tuple(p.lower() for p in PROTECTED_PREFIXES)
    allowed_prefs_l = tuple(p.lower() for p in ALLOWED_PREFIXES)

    if canon_l in protected_exact_l or any(canon_l.startswith(pref) for pref in protected_prefs_l):
        return False, f"Protected safety/test path cannot be self-modified: '{canonical_rel}'", None
    if not any(canon_l.startswith(pref) for pref in allowed_prefs_l):
        return False, f"Target '{canonical_rel}' is outside allowed self-patch directories {ALLOWED_PREFIXES}", None

    if not full.exists() or not full.is_file():
        return False, f"Target file does not exist: '{canonical_rel}'", None
    if full.suffix.lower() not in (".py", ".js"):
        return False, f"Only .py and .js files are supported for self-patching (got '{full.suffix}')", None
    return True, "ok", full


def compute_unified_diff(old_text: str, new_text: str, rel_path: str) -> Tuple[str, int]:
    """Returns `(unified_diff_text, changed_line_count)` excluding diff header lines."""
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    )
    changed = sum(
        1 for ln in diff_lines
        if (ln.startswith("+") and not ln.startswith("+++"))
        or (ln.startswith("-") and not ln.startswith("---"))
    )
    return "".join(diff_lines), changed


def _save_patch_state(patch_id: str, state: Dict[str, Any]) -> None:
    pdir = _patch_dir(patch_id)
    state["updated_at"] = _utc_iso()
    (pdir / "state.json").write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def load_patch_state(patch_id: str) -> Optional[Dict[str, Any]]:
    p = SELF_PATCH_ROOT / _sanitize_patch_id(patch_id) / "state.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_self_patches(limit: int = 20) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    if not SELF_PATCH_ROOT.exists():
        return runs
    for sub in SELF_PATCH_ROOT.iterdir():
        st_path = sub / "state.json"
        if sub.is_dir() and st_path.exists():
            try:
                runs.append(json.loads(st_path.read_text(encoding="utf-8")))
            except Exception:
                continue
    runs.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return runs[: max(1, min(100, limit))]


def _parse_patch_bundle(raw_text: str) -> Dict[str, str]:
    text = (raw_text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if not match:
        raise ValueError("Model response did not contain a JSON object.")
    obj = json.loads(match.group(0))
    if not isinstance(obj, dict):
        raise ValueError("Model JSON root must be an object.")
    patched = obj.get("patched_source")
    test_src = obj.get("regression_test")
    if not isinstance(patched, str) or not patched.strip():
        raise ValueError("Missing non-empty 'patched_source' string.")
    if not isinstance(test_src, str) or not test_src.strip():
        raise ValueError("Missing non-empty 'regression_test' string.")
    return {
        "patched_source": patched,
        "regression_test": test_src,
        "summary": str(obj.get("summary") or "Self-patch attempt").strip()[:300],
    }


def _call_ollama_patch(prompt: str, model: str, timeout_sec: float = 90.0) -> str:
    ollama_url = get_ollama_base_url()
    resolved = model
    try:
        from backend.core.unleash_executive import _resolve_available_executive_model
        resolved = _resolve_available_executive_model(model, ollama_url)
    except Exception:
        pass
    body = json.dumps({
        "model": resolved,
        "prompt": prompt,
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": 2048},
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{ollama_url}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return str(data.get("response") or "")


def _check_syntax(file_path: Path) -> Tuple[bool, str]:
    if file_path.suffix.lower() == ".py":
        try:
            source = file_path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(file_path))
            py_compile.compile(str(file_path), doraise=True)
            return True, "py_compile ok"
        except Exception as exc:
            return False, f"Python syntax error: {exc}"
    if file_path.suffix.lower() == ".js":
        node = shutil.which("node")
        if not node:
            return True, "node unavailable (skipped)"
        proc = subprocess.run([node, "--check", str(file_path)], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return False, f"JS syntax error: {proc.stderr or proc.stdout}"
        return True, "node --check ok"
    return True, "ok"


def _run_regression_test(workspace_dir: Path, test_file: Path, timeout_sec: int = 30) -> Tuple[bool, str]:
    """Runs the candidate regression test in a subprocess with workspace_dir ahead on PYTHONPATH."""
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{workspace_dir}{os.pathsep}{REPO_ROOT}" + (f"{os.pathsep}{existing}" if existing else "")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", str(test_file)],
        cwd=str(workspace_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
    )
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1500:]
    return proc.returncode == 0, out


def record_training_trajectory(
    source: str,
    prompt_text: str,
    completion_text: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Appends a clean verified/corrected training example as JSONL to trajectories.jsonl
    for Model Forge Kaggle Dual-T4 QLoRA weight-level self-improvement.
    """
    record = {
        "timestamp": _utc_iso(),
        "source": str(source or "self_patch").strip()[:48],
        "instruction": str(prompt_text or "").strip(),
        "response": str(completion_text or "").strip(),
        "metadata": metadata or {},
    }
    if not record["instruction"] or not record["response"]:
        return {"status": "skipped", "reason": "empty_instruction_or_response"}
    with _PATCH_LOCK:
        SELF_PATCH_ROOT.mkdir(parents=True, exist_ok=True)
        with TRAJECTORIES_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"status": "recorded", "source": record["source"], "path": str(TRAJECTORIES_PATH)}


def list_trajectories(limit: int = 50) -> List[Dict[str, Any]]:
    if not TRAJECTORIES_PATH.exists():
        return []
    lines = [ln for ln in TRAJECTORIES_PATH.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    out: List[Dict[str, Any]] = []
    for ln in reversed(lines[-max(1, min(500, limit)):]):
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def export_trajectories_for_forge(output_name: str = "self_improvement_sft.jsonl") -> Dict[str, Any]:
    """
    Exports harvested trajectories (self-patches, passed Sim Lab runs, user corrections)
    into Model Forge's dataset directory in Alpaca/SFT JSONL format ready for Kaggle Dual-T4 QLoRA.
    """
    safe_name = re.sub(r"[^a-zA-Z0-9_.\-]", "", str(output_name or "self_improvement_sft.jsonl")) or "self_improvement_sft.jsonl"
    if not safe_name.endswith(".jsonl"):
        safe_name += ".jsonl"
    forge_dir = Path(__file__).resolve().parent.parent / "data" / "llm_studio"
    forge_dir.mkdir(parents=True, exist_ok=True)
    out_path = forge_dir / safe_name

    records = list_trajectories(limit=500)
    exported = 0
    with out_path.open("w", encoding="utf-8") as f:
        for r in reversed(records):
            if "instruction" in r and "response" in r:
                inst = str(r["instruction"])
                resp = str(r["response"])
            else:
                inst = f"Fix `{r.get('target_rel_path', '')}`: {r.get('issue', '')}".strip()
                resp = f"{r.get('summary', '')}\n\n```diff\n{r.get('diff', '')}\n```".strip()
            if inst and resp:
                f.write(json.dumps({
                    "instruction": inst,
                    "input": "",
                    "output": resp,
                    "source": r.get("source", "self_patch"),
                    "timestamp": r.get("timestamp", _utc_iso()),
                }, ensure_ascii=False) + "\n")
                exported += 1
    return {
        "status": "success",
        "exported_count": exported,
        "output_path": str(out_path),
    }


def _record_trajectory(state: Dict[str, Any], diff_text: str) -> None:
    """Appends verified patch trajectory as JSONL for Model Forge QLoRA training."""
    record_training_trajectory(
        source="self_patch",
        prompt_text=f"Fix `{state['target_rel_path']}`: {state['issue']}",
        completion_text=f"{state.get('summary', '')}\n\n```diff\n{diff_text}\n```",
        metadata={
            "patch_id": state["patch_id"],
            "target_rel_path": state["target_rel_path"],
            "diff_lines": state.get("diff_lines", 0),
            "model_used": state.get("model_used", ""),
            "status": state["status"],
        },
    )


_CORRECTION_INTENT_PROTOS: Dict[str, List[str]] = {
    "user_correction": [
        "No that is wrong, please do this instead",
        "You misunderstood my request, I actually meant something else",
        "Incorrect answer, fix your mistake and follow this correction",
        "Stop doing that, the right way is this",
    ],
    "normal_turn": [
        "Thanks, that looks great, now continue with the next task",
        "Can you explain how this function works or open an app",
        "What is the weather, time, or status of my system",
    ],
}


def maybe_capture_user_correction_trajectory(
    user_message: str,
    history: List[Dict[str, Any]],
    *,
    source: str = "chat_correction",
    min_confidence: float = 0.62,
    classifier_fn: Optional[Callable[[str], Tuple[Optional[str], float]]] = None,
) -> Dict[str, Any]:
    """
    Semantically detects when the user corrects a prior assistant response (no regex lists)
    and automatically records `(prior prompt + bad reply -> correction)` into trajectories.jsonl
    plus a `corrected` lesson in unleash_habits.db for behavioral & QLoRA self-improvement.
    """
    clean_msg = str(user_message or "").strip()
    if len(clean_msg) < 6 or not history:
        return {"status": "skipped", "reason": "insufficient_context"}

    # Locate the most recent (user, assistant) pair before the current message
    prev_user = ""
    prev_assistant = ""
    for item in reversed(history):
        role = str(item.get("role") or "").lower()
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if not prev_assistant and role == "assistant":
            prev_assistant = content
        elif prev_assistant and not prev_user and role == "user":
            prev_user = content
            break
    if not prev_user or not prev_assistant:
        return {"status": "skipped", "reason": "no_prior_pair"}

    intent: Optional[str] = None
    conf = 0.0
    try:
        if classifier_fn is not None:
            intent, conf = classifier_fn(clean_msg)
        else:
            from backend.core.tool_rag import match_semantic_intent
            matched = match_semantic_intent(clean_msg, _CORRECTION_INTENT_PROTOS)
            if isinstance(matched, tuple) and len(matched) >= 2:
                intent, conf = str(matched[0] or ""), float(matched[1] or 0.0)
            elif isinstance(matched, dict):
                intent = str(matched.get("intent") or "")
                conf = float(matched.get("confidence") or matched.get("score") or 0.0)
    except Exception:
        return {"status": "skipped", "reason": "classifier_unavailable"}

    if intent != "user_correction" or conf < min_confidence:
        return {"status": "skipped", "reason": "not_correction", "intent": intent, "confidence": round(conf, 3)}

    prompt_txt = f"User asked: {prev_user[:400]}\nPrevious assistant reply (had mistake): {prev_assistant[:400]}\nUser correction: {clean_msg[:400]}"
    rec = record_training_trajectory(
        source=source,
        prompt_text=prompt_txt,
        completion_text=clean_msg[:800],
        metadata={"confidence": round(conf, 3), "prev_user": prev_user[:200]},
    )
    try:
        from backend.core.habit_miner import record_strategy_outcome
        record_strategy_outcome(
            domain="conversation_correction",
            task_summary=prev_user[:160],
            strategy=source,
            outcome="corrected",
            lesson=clean_msg[:240],
        )
    except Exception:
        pass
    return {"status": "captured", "confidence": round(conf, 3), "trajectory": rec}


def _default_baseline_check(workspace_dir: Path, timeout_sec: int = 180) -> Tuple[bool, str]:
    """
    Runs the real repository CI gate (`backend/tests/run_ci_gate.py`) with `workspace_dir`
    overlaid ahead of REPO_ROOT on PYTHONPATH so any regression rejects the patch immediately.
    """
    gate_script = REPO_ROOT / "backend" / "tests" / "run_ci_gate.py"
    if not gate_script.exists():
        return False, "run_ci_gate.py not found"
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{workspace_dir}{os.pathsep}{REPO_ROOT}" + (f"{os.pathsep}{existing}" if existing else "")
    proc = subprocess.run(
        [sys.executable, str(gate_script)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
    )
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1500:]
    return proc.returncode == 0, out


def _git_head_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def run_self_patch(
    target_rel_path: str,
    issue: str,
    *,
    max_rounds: int = 3,
    max_diff_lines: int = 120,
    models: Optional[List[str]] = None,
    escalate_after_round: int = 2,
    patch_id: Optional[str] = None,
    llm_fn: Optional[Callable[[str, str], str]] = None,
    baseline_check_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None,
    run_baseline_ci: bool = True,
) -> Dict[str, Any]:
    """
    Runs a sandboxed, blast-radius-limited self-patch loop on `target_rel_path`.
    Never modifies the live repository; produces either status='verified' or status='discarded'.
    """
    ok, reason, live_path = validate_patch_target(target_rel_path)
    rel = _normalize_rel_path(target_rel_path)
    if not ok or live_path is None:
        return {"status": "blocked", "error": reason, "target_rel_path": rel}

    pid = _sanitize_patch_id(patch_id or f"patch_{int(time.time() * 1000)}")
    pdir = _patch_dir(pid)
    ws_dir = pdir / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)

    original_text = live_path.read_text(encoding="utf-8")
    model_chain = [m for m in (models or ["unleash-qlora:latest"]) if m]

    state: Dict[str, Any] = {
        "patch_id": pid,
        "target_rel_path": rel,
        "issue": str(issue or "").strip(),
        "status": "running",
        "created_at": _utc_iso(),
        "updated_at": _utc_iso(),
        "max_rounds": max(1, min(10, int(max_rounds))),
        "max_diff_lines": max(10, min(500, int(max_diff_lines))),
        "rounds": [],
        "workspace_dir": str(ws_dir),
        "best_patch_file": "",
        "regression_test_file": "",
        "diff_lines": 0,
        "summary": "",
        "model_used": "",
        "git_base_sha": _git_head_sha(),
    }
    _save_patch_state(pid, state)

    last_feedback = ""
    for round_idx in range(1, state["max_rounds"] + 1):
        # Escalate to stronger model after escalate_after_round if multiple models configured
        m_idx = 0 if round_idx <= escalate_after_round else min(len(model_chain) - 1, 1)
        active_model = model_chain[m_idx]

        prompt = (
            f"You are performing a surgical, minimal self-patch on `{rel}`.\n"
            f"Issue to fix: {state['issue']}\n"
            f"Constraints:\n"
            f"- Keep diff <= {state['max_diff_lines']} changed lines.\n"
            f"- Do NOT weaken security or use eval/exec/shell=True/f-string SQL.\n"
            f"- Provide a standalone Python unittest in `regression_test` that verifies the fix.\n"
            f"Return STRICT JSON ONLY: "
            '{"summary":"...","patched_source":"<full file text>","regression_test":"<unittest file text>"}\n\n'
        )
        if last_feedback:
            prompt += f"Previous round failed with:\n{last_feedback}\nFix every reported issue.\n\n"
        prompt += f"Current `{rel}`:\n```\n{original_text}\n```"

        round_rec: Dict[str, Any] = {
            "round": round_idx,
            "model": active_model,
            "status": "failed",
            "reason": "",
            "diff_lines": 0,
            "security_valid": False,
            "test_passed": False,
            "baseline_passed": False,
        }

        try:
            raw = llm_fn(prompt, active_model) if llm_fn is not None else _call_ollama_patch(prompt, active_model)
            bundle = _parse_patch_bundle(raw)
        except Exception as exc:
            round_rec["reason"] = f"llm_or_parse_error: {exc}"
            last_feedback = round_rec["reason"]
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        diff_text, changed_lines = compute_unified_diff(original_text, bundle["patched_source"], rel)
        round_rec["diff_lines"] = changed_lines

        if changed_lines == 0:
            round_rec["reason"] = "no_op_patch"
            last_feedback = "Patch produced zero changes from the original file."
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        if changed_lines > state["max_diff_lines"]:
            round_rec["reason"] = f"blast_radius_exceeded ({changed_lines} > {state['max_diff_lines']} lines)"
            last_feedback = f"Patch changed {changed_lines} lines, exceeding max {state['max_diff_lines']}. Make a smaller surgical edit."
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        # Write candidate module & test strictly inside sandbox workspace
        cand_file = ws_dir / rel
        cand_file.parent.mkdir(parents=True, exist_ok=True)
        cand_file.write_text(bundle["patched_source"], encoding="utf-8")

        test_file = ws_dir / f"test_patch_{pid}.py"
        test_file.write_text(bundle["regression_test"], encoding="utf-8")

        # Ensure package __init__.py markers exist in overlay so imports work cleanly
        if cand_file.suffix.lower() == ".py":
            cur = cand_file.parent
            while cur != ws_dir and cur.is_relative_to(ws_dir):
                init_p = cur / "__init__.py"
                if not init_p.exists():
                    init_p.write_text("", encoding="utf-8")
                cur = cur.parent

        # Gate 1: Syntax
        syn_ok, syn_msg = _check_syntax(cand_file)
        if not syn_ok:
            round_rec["reason"] = syn_msg
            last_feedback = syn_msg
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue
        test_syn_ok, test_syn_msg = _check_syntax(test_file)
        if not test_syn_ok:
            round_rec["reason"] = f"Regression test syntax error: {test_syn_msg}"
            last_feedback = round_rec["reason"]
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        # Gate 2: AppSec AST Scanner
        sec_report = audit_workspace_security(ws_dir)
        round_rec["security_valid"] = bool(sec_report.get("valid", False))
        if not round_rec["security_valid"]:
            findings_txt = "; ".join(f.get("title", "issue") for f in (sec_report.get("findings") or [])[:5])
            round_rec["reason"] = f"security_gate_failed: {findings_txt}"
            last_feedback = f"Security scanner rejected patch: {findings_txt}"
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        # Gate 3: Regression Test
        test_ok, test_out = _run_regression_test(ws_dir, test_file)
        round_rec["test_passed"] = test_ok
        if not test_ok:
            round_rec["reason"] = f"regression_test_failed: {test_out[-400:]}"
            last_feedback = f"Regression test failed:\n{test_out[-800:]}"
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        # Gate 4: Baseline verification callback (defaults to real run_ci_gate.py overlay)
        if baseline_check_fn is not None:
            base_ok, base_msg = baseline_check_fn(ws_dir)
        elif run_baseline_ci:
            base_ok, base_msg = _default_baseline_check(ws_dir)
        else:
            base_ok, base_msg = True, "skipped_by_flag"
        round_rec["baseline_passed"] = base_ok
        if not base_ok:
            round_rec["reason"] = f"baseline_check_failed: {base_msg[-400:]}"
            last_feedback = f"Baseline check failed (regression detected):\n{base_msg[-800:]}"
            state["rounds"].append(round_rec)
            _save_patch_state(pid, state)
            continue

        # All gates passed!
        round_rec["status"] = "passed"
        round_rec["reason"] = "all_gates_passed"
        state["rounds"].append(round_rec)
        state["status"] = "verified"
        state["best_patch_file"] = str(cand_file)
        state["regression_test_file"] = str(test_file)
        state["diff_lines"] = changed_lines
        state["summary"] = bundle["summary"]
        state["model_used"] = active_model
        (pdir / "patch.diff").write_text(diff_text, encoding="utf-8")
        _save_patch_state(pid, state)
        _record_trajectory(state, diff_text)
        try:
            from backend.core.habit_miner import record_strategy_outcome
            record_strategy_outcome(
                domain="self_patch",
                task_summary=f"{rel}: {state['issue'][:120]}",
                strategy=f"model={active_model},rounds={round_idx},diff={changed_lines}",
                outcome="verified",
                lesson=bundle["summary"],
            )
        except Exception:
            pass
        return state

    state["status"] = "discarded"
    state["summary"] = f"Discarded after {state['max_rounds']} rounds without passing all verification gates."
    _save_patch_state(pid, state)
    try:
        from backend.core.habit_miner import record_strategy_outcome
        record_strategy_outcome(
            domain="self_patch",
            task_summary=f"{rel}: {state['issue'][:120]}",
            strategy=f"rounds={state['max_rounds']},models={model_chain}",
            outcome="discarded",
            lesson=last_feedback[:240],
        )
    except Exception:
        pass
    return state


def apply_verified_patch(
    patch_id: str,
    *,
    healthcheck_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None,
) -> Dict[str, Any]:
    """
    Applies a `verified` patch to the live repository with automatic backup & rollback
    if the post-apply healthcheck fails.
    """
    state = load_patch_state(patch_id)
    if not state:
        return {"status": "error", "error": f"Patch '{patch_id}' not found."}
    if state.get("status") != "verified":
        return {"status": "error", "error": f"Only verified patches can be applied (current status: {state.get('status')})."}

    ok, reason, live_path = validate_patch_target(state["target_rel_path"])
    if not ok or live_path is None:
        return {"status": "blocked", "error": reason}

    pdir = _patch_dir(patch_id)
    cand_file = Path(str(state.get("best_patch_file") or ""))
    if not cand_file.exists():
        return {"status": "error", "error": "Verified patch artifact is missing."}

    # Save backup for deterministic rollback
    backup_dir = pdir / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file = backup_dir / live_path.name
    shutil.copy2(str(live_path), str(backup_file))

    try:
        shutil.copy2(str(cand_file), str(live_path))
        if healthcheck_fn is not None:
            hc_ok, hc_msg = healthcheck_fn(live_path)
        else:
            hc_ok, hc_msg = _check_syntax(live_path)
        if not hc_ok:
            shutil.copy2(str(backup_file), str(live_path))
            state["status"] = "rolled_back"
            state["rollback_reason"] = hc_msg
            _save_patch_state(patch_id, state)
            return {"status": "rolled_back", "patch_id": patch_id, "reason": hc_msg}
    except Exception as exc:
        if backup_file.exists():
            shutil.copy2(str(backup_file), str(live_path))
        state["status"] = "rolled_back"
        state["rollback_reason"] = str(exc)
        _save_patch_state(patch_id, state)
        return {"status": "rolled_back", "patch_id": patch_id, "reason": str(exc)}

    state["status"] = "applied"
    state["backup_file"] = str(backup_file)
    state["applied_at"] = _utc_iso()
    _save_patch_state(patch_id, state)
    return {"status": "applied", "patch_id": patch_id, "target_rel_path": state["target_rel_path"]}


def rollback_patch(patch_id: str) -> Dict[str, Any]:
    """Restores the original backed-up file for a previously applied patch."""
    state = load_patch_state(patch_id)
    if not state:
        return {"status": "error", "error": f"Patch '{patch_id}' not found."}
    backup_file = Path(str(state.get("backup_file") or ""))
    if not backup_file.exists():
        return {"status": "error", "error": "Backup file not found for rollback."}
    ok, reason, live_path = validate_patch_target(state["target_rel_path"])
    if not ok or live_path is None:
        return {"status": "blocked", "error": reason}
    shutil.copy2(str(backup_file), str(live_path))
    state["status"] = "rolled_back"
    state["rolled_back_at"] = _utc_iso()
    _save_patch_state(patch_id, state)
    return {"status": "rolled_back", "patch_id": patch_id, "target_rel_path": state["target_rel_path"]}


def start_self_patch_async(
    target_rel_path: str,
    issue: str,
    max_rounds: int = 3,
    max_diff_lines: int = 120,
    models: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Launches a sandboxed self-patch run on a daemon background thread."""
    ok, reason, _ = validate_patch_target(target_rel_path)
    if not ok:
        return {"status": "blocked", "error": reason}

    pid = _sanitize_patch_id(f"patch_{int(time.time() * 1000)}_{threading.get_ident() % 1000}")

    def _worker() -> None:
        try:
            run_self_patch(
                target_rel_path=target_rel_path,
                issue=issue,
                max_rounds=max_rounds,
                max_diff_lines=max_diff_lines,
                models=models,
                patch_id=pid,
            )
        finally:
            _ACTIVE_PATCH_THREADS.pop(pid, None)

    t = threading.Thread(target=_worker, daemon=True, name=f"SelfPatch-{pid}")
    _ACTIVE_PATCH_THREADS[pid] = t
    t.start()
    return {"status": "running", "patch_id": pid, "target_rel_path": _normalize_rel_path(target_rel_path)}

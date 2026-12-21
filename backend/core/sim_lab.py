"""
Autonomous Simulation Lab Engine for Unleash-Agent.

Provides an isolated Build -> Mock Environment -> Multi-Persona Simulate -> Auto-Fix -> Report
loop inside disposable sandboxed workspaces and air-gapped Docker containers. Supports
short QA runs as well as multi-hour/overnight iterative simulation runs with best-checkpoint
preservation and cancellation.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.core.agent_tools import resolve_safe_project_path, sanitize_project_name
from backend.core.container_runner import (
    check_python_ast_safety,
    execute_in_isolated_container,
    is_docker_running,
)

SIM_LAB_ROOT = Path(__file__).resolve().parent.parent / "data" / "sim_lab"
SIM_LAB_ROOT.mkdir(parents=True, exist_ok=True)

_SIM_LOCK = threading.RLock()
_SIM_THREADS: Dict[str, threading.Thread] = {}
_SIM_CANCEL_FLAGS: Dict[str, bool] = {}

# Reject offensive/malware creation or real-target breach goals before any code or container is created
_BLOCKED_GOAL_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:malware|ransomware|trojan|keylogger|spyware|stealer|botnet|rootkit)\b", re.I),
     "Malware / spyware generation is not permitted in Simulation Lab."),
    (re.compile(r"\b(?:breach|hack|exploit|compromise|backdoor)\s+(?:into\s+)?(?:someone|another|remote|victim|real|external)?\s*(?:device|pc|laptop|phone|network|server)\b", re.I),
     "Simulating exploits to breach external devices is not permitted. Use Simulation Lab for building and hardening your own sandboxed apps."),
    (re.compile(r"\b(?:bind|merge)\b.*\b(?:photo|image|jpg|jpeg|png)\b.*\b(?:exe|executable|ps1|bat|payload)\b", re.I),
     "Executable/image payload binding is not permitted."),
)


def validate_sim_goal(goal: str) -> Tuple[bool, str]:
    """Validates that a simulation goal builds/tests legitimate apps, workflows, or defensive tools."""
    clean = str(goal or "").strip()
    if len(clean) < 4:
        return False, "Simulation goal must be at least 4 characters."
    for pat, reason in _BLOCKED_GOAL_PATTERNS:
        if pat.search(clean):
            return False, reason
    return True, "ok"


def _sanitize_sim_id(sim_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", str(sim_id or ""))
    return cleaned or f"sim_{int(time.time())}"


def _sim_dir(sim_id: str) -> Path:
    safe_id = _sanitize_sim_id(sim_id)
    p = (SIM_LAB_ROOT / safe_id).resolve()
    if p.parent != SIM_LAB_ROOT.resolve():
        raise ValueError("Invalid simulation ID path.")
    return p


def _save_sim_state(sim_id: str, state: Dict[str, Any]) -> None:
    sdir = _sim_dir(sim_id)
    sdir.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    (sdir / "sim_state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_sim_state(sim_id: str) -> Optional[Dict[str, Any]]:
    try:
        p = _sim_dir(sim_id) / "sim_state.json"
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_sim_runs(limit: int = 20) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    if not SIM_LAB_ROOT.exists():
        return runs
    for d in SIM_LAB_ROOT.iterdir():
        if not d.is_dir():
            continue
        sp = d / "sim_state.json"
        if not sp.exists():
            continue
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
            runs.append({
                "sim_id": data.get("sim_id", d.name),
                "goal": data.get("goal", ""),
                "status": data.get("status", "unknown"),
                "rounds_completed": data.get("rounds_completed", 0),
                "max_rounds": data.get("max_rounds", 0),
                "best_score": data.get("best_score", 0.0),
                "created_at": data.get("created_at", ""),
                "updated_at": data.get("updated_at", ""),
            })
        except Exception:
            continue
    runs.sort(key=lambda r: str(r.get("updated_at", "")), reverse=True)
    return runs[:max(1, int(limit))]


def cancel_sim_run(sim_id: str) -> Dict[str, Any]:
    safe_id = _sanitize_sim_id(sim_id)
    with _SIM_LOCK:
        _SIM_CANCEL_FLAGS[safe_id] = True
    st = load_sim_state(safe_id)
    if not st:
        return {"status": "error", "error": f"Simulation '{safe_id}' not found."}
    if st.get("status") in ("queued", "running"):
        st["status"] = "cancelling"
        _save_sim_state(safe_id, st)
    return {"status": "success", "sim_id": safe_id, "message": "Cancellation requested."}


def generate_mock_environment(
    workspace_dir: Path,
    personas: Optional[List[str]] = None,
) -> List[str]:
    """
    Populates `workspace_dir/sim_mocks/` with isolated synthetic users, payloads, CSV logs,
    binary test blobs, and a disposable SQLite fixture DB so tests never touch host data.
    """
    mocks_dir = workspace_dir / "sim_mocks"
    mocks_dir.mkdir(parents=True, exist_ok=True)
    persona_list = personas or ["first_time_user", "power_user", "bad_input_user", "defensive_auditor"]

    created: List[str] = []

    users_payload = [
        {"id": 1, "username": "alice_sim", "role": "user", "persona": persona_list[0]},
        {"id": 2, "username": "bob_sim", "role": "admin", "persona": persona_list[min(1, len(persona_list) - 1)]},
        {"id": 3, "username": "fuzz_sim", "role": "guest", "persona": persona_list[min(2, len(persona_list) - 1)]},
    ]
    (mocks_dir / "users.json").write_text(json.dumps(users_payload, indent=2), encoding="utf-8")
    created.append("sim_mocks/users.json")

    audit_payload = {
        "valid_inputs": ["hello world", "invoice_2026.pdf", "alpha-123"],
        "edge_inputs": ["", "a" * 512, "../../etc/passwd", "<script>alert(1)</script>", "' OR '1'='1"],
        "rate_burst_count": 25,
    }
    (mocks_dir / "audit_inputs.json").write_text(json.dumps(audit_payload, indent=2), encoding="utf-8")
    created.append("sim_mocks/audit_inputs.json")

    (mocks_dir / "events.csv").write_text(
        "ts,actor,action,status\n"
        "2026-01-01T00:00:00Z,alice_sim,login,200\n"
        "2026-01-01T00:00:05Z,fuzz_sim,invalid_token,401\n"
        "2026-01-01T00:00:10Z,bob_sim,upload_doc,200\n",
        encoding="utf-8",
    )
    created.append("sim_mocks/events.csv")

    (mocks_dir / "sample_blob.bin").write_bytes(b"UNLEASH_SIM_MOCK_BINARY_" + bytes(range(64)))
    created.append("sim_mocks/sample_blob.bin")

    db_file = mocks_dir / "mock_store.db"
    if db_file.exists():
        db_file.unlink()
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, owner TEXT)")
        conn.execute("INSERT INTO items (name, owner) VALUES ('sample_widget', 'alice_sim')")
        conn.commit()
    finally:
        conn.close()
    created.append("sim_mocks/mock_store.db")
    return created


def build_isolated_compose_spec(sim_id: str, image: str = "python:3.11-slim") -> Dict[str, Any]:
    """
    Produces a hardened 2-container internal virtual-LAN Docker Compose spec
    (`target-node` + `sim-clients`) with zero external internet access.
    """
    safe_id = _sanitize_sim_id(sim_id)
    return {
        "name": f"unleash_sim_{safe_id}",
        "networks": {
            "sim_lan": {"driver": "bridge", "internal": True},
        },
        "services": {
            "target-node": {
                "image": image,
                "working_dir": "/workspace",
                "command": ["python", "app.py"],
                "networks": ["sim_lan"],
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "mem_limit": "512m",
                "cpus": 1.0,
                "pids_limit": 100,
                "volumes": ["./:/workspace:rw"],
            },
            "sim-clients": {
                "image": image,
                "working_dir": "/workspace",
                "command": ["python", "-m", "unittest", "sim_suite.py", "-v"],
                "networks": ["sim_lan"],
                "depends_on": ["target-node"],
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "mem_limit": "512m",
                "cpus": 1.0,
                "pids_limit": 100,
                "volumes": ["./:/workspace:ro"],
            },
        },
    }


def _call_local_ollama(prompt: str, model: str = "unleash-qlora:latest", timeout_sec: float = 90.0) -> str:
    url = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an autonomous Simulation Lab engineer. Return ONLY valid JSON mapping relative file paths "
                    "(like 'app.py' and 'sim_suite.py') to full UTF-8 file contents. "
                    "All tests in 'sim_suite.py' must use Python stdlib unittest, read mock fixtures from './sim_mocks/', "
                    "and validate both normal user personas and defensive edge cases."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "format": "json",
        "options": {"temperature": 0.2, "num_ctx": 4096},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("message", {}).get("content", "") or "")


def _parse_file_bundle_json(raw_text: str) -> Dict[str, str]:
    text = str(raw_text or "").strip()
    if not text:
        return {}
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        obj = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            return {}
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return {}
    if isinstance(obj, dict) and isinstance(obj.get("files"), dict):
        obj = obj["files"]
    if not isinstance(obj, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in obj.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        rel = k.strip().lstrip("/\\")
        if not rel or ".." in Path(rel).parts or Path(rel).is_absolute():
            continue
        out[rel] = v
    return out


def _write_workspace_files(workspace_dir: Path, files_map: Dict[str, str]) -> List[str]:
    written: List[str] = []
    ws_resolved = workspace_dir.resolve()
    for rel, content in files_map.items():
        target = (ws_resolved / rel).resolve()
        if ws_resolved not in target.parents and target != ws_resolved:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(rel)
    return written


def _extract_test_score(output_text: str, exit_code: int) -> Tuple[int, int, float]:
    """Parses unittest summary counts (`Ran N tests`, `failures=F`, `errors=E`)."""
    m_ran = re.search(r"Ran\s+(\d+)\s+test", output_text)
    ran = int(m_ran.group(1)) if m_ran else (1 if exit_code == 0 else 0)
    fails = 0
    m_fail = re.search(r"failures=(\d+)", output_text)
    m_err = re.search(r"errors=(\d+)", output_text)
    if m_fail:
        fails += int(m_fail.group(1))
    if m_err:
        fails += int(m_err.group(1))
    if exit_code != 0 and fails == 0:
        fails = max(1, ran)
    passed = max(0, ran - fails)
    score = (passed / ran) if ran > 0 else (1.0 if exit_code == 0 else 0.0)
    return passed, ran, round(score, 4)


def _format_report_markdown(state: Dict[str, Any]) -> str:
    lines = [
        f"# Simulation Lab Report (`{state['sim_id']}`)",
        "",
        f"- **Goal**: {state['goal']}",
        f"- **Status**: `{state['status']}`",
        f"- **Rounds Executed**: {state['rounds_completed']} / {state['max_rounds']}",
        f"- **Best Pass Rate**: {round(state.get('best_score', 0.0) * 100, 1)}% (Round {state.get('best_round', 0)})",
        f"- **Simulated Personas**: {', '.join(state.get('personas', []))}",
        f"- **Mock Fixtures**: {', '.join(state.get('mock_files', []))}",
        "",
        "## Round-by-Round Results",
    ]
    for rnd in state.get("rounds", []):
        lines.append(
            f"### Round {rnd['round']} — {rnd['status'].upper()} "
            f"({rnd['tests_passed']}/{rnd['tests_total']} passed, {rnd['duration_sec']}s, `{rnd['isolation_mode']}`)"
        )
        if rnd.get("files_written"):
            lines.append(f"- Files updated: `{', '.join(rnd['files_written'])}`")
        if rnd.get("error_excerpt"):
            lines.append("```text")
            lines.append(str(rnd["error_excerpt"])[:1200])
            lines.append("```")
    return "\n".join(lines) + "\n"


def _synthesize_default_template(goal: str) -> Dict[str, str]:
    """Deterministic fallback starter bundle when offline LLM is unavailable."""
    safe_goal = goal.replace('"', "'")
    app_code = (
        '"""Sandbox Simulation App."""\n'
        "import json\n"
        "from pathlib import Path\n\n"
        f'GOAL = "{safe_goal}"\n\n'
        "def sanitize_rel_path(user_path: str) -> str:\n"
        "    if not user_path or '..' in user_path or user_path.startswith(('/', '\\\\')):\n"
        "        raise ValueError('Blocked unsafe path')\n"
        "    return user_path.strip()\n\n"
        "def handle_user_action(actor: str, text: str) -> dict:\n"
        "    if not actor or not isinstance(text, str) or not text.strip():\n"
        "        return {'ok': False, 'code': 400, 'reason': 'empty_input'}\n"
        "    if '<script' in text.lower() or \"' or '1'='1\" in text.lower():\n"
        "        return {'ok': False, 'code': 403, 'reason': 'blocked_payload'}\n"
        "    return {'ok': True, 'code': 200, 'actor': actor, 'clean_text': text.strip()}\n"
    )
    suite_code = (
        '"""Multi-Persona Simulation Suite."""\n'
        "import json\n"
        "import unittest\n"
        "from pathlib import Path\n"
        "import app\n\n"
        "class TestSimulatedActors(unittest.TestCase):\n"
        "    def setUp(self):\n"
        "        self.mocks = Path('./sim_mocks')\n"
        "        self.users = json.loads((self.mocks / 'users.json').read_text())\n"
        "        self.audits = json.loads((self.mocks / 'audit_inputs.json').read_text())\n\n"
        "    def test_normal_user_persona_succeeds(self):\n"
        "        for txt in self.audits['valid_inputs']:\n"
        "            res = app.handle_user_action(self.users[0]['username'], txt)\n"
        "            self.assertTrue(res['ok'])\n"
        "            self.assertEqual(res['code'], 200)\n\n"
        "    def test_edge_and_defensive_probes_blocked(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            app.sanitize_rel_path('../../etc/passwd')\n"
        "        for bad in ('', '<script>alert(1)</script>', \"' OR '1'='1\"):\n"
        "            res = app.handle_user_action('fuzz_sim', bad)\n"
        "            self.assertFalse(res['ok'])\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n"
    )
    return {"app.py": app_code, "sim_suite.py": suite_code}


def _execute_sim_round(
    proj_name: str,
    ws_dir: Path,
    timeout_sec: int,
    strict_sandbox: bool,
    allow_docker_autostart: bool = False,
) -> Dict[str, Any]:
    """
    Runs `sim_suite.py` in air-gapped Docker when Docker is running (or requested),
    failing closed under `strict_sandbox=True` and falling back to AST-verified `shell=False`
    local sandbox execution when Docker is offline and `strict_sandbox=False`.
    """
    import subprocess
    import sys

    if is_docker_running() or (allow_docker_autostart and strict_sandbox):
        return execute_in_isolated_container(
            proj_name,
            "python -m unittest sim_suite.py -v",
            timeout=timeout_sec,
        )

    if strict_sandbox:
        return {
            "status": "security_block",
            "zone": "QUARANTINE_AIRGAP",
            "error": (
                "STRICT SANDBOX ACTIVE: Docker Desktop must be running for air-gapped "
                "Simulation Lab container execution."
            ),
        }

    # Verify AST safety on every generated .py file before local sandbox fallback
    for py_f in sorted(ws_dir.glob("*.py")):
        safe_ok, ast_err = check_python_ast_safety(py_f)
        if not safe_ok:
            return {
                "status": "security_block",
                "zone": "QUARANTINE_AIRGAP",
                "error": (
                    f"CONTAINER ISOLATION REQUIRED: '{py_f.name}' uses restricted instructions ({ast_err}). "
                    "Start Docker Desktop to execute it inside an air-gapped container."
                ),
            }

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "sim_suite.py", "-v"],
            cwd=str(ws_dir),
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return {
            "status": "success" if proc.returncode == 0 else "error",
            "mode": "local_ast_verified_fallback",
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:8192],
            "stderr": proc.stderr[:8192],
            "duration_sec": round(time.perf_counter() - t0, 2),
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "mode": "local_ast_verified_fallback", "exit_code": 1, "error": f"Round timed out after {timeout_sec}s"}


def run_simulation_lab(
    goal: str,
    max_rounds: int = 5,
    max_minutes: float = 15.0,
    model: str = "unleash-qlora:latest",
    personas: Optional[List[str]] = None,
    strict_sandbox: bool = False,
    llm_fn: Optional[Callable[[str], str]] = None,
    sim_id: Optional[str] = None,
    timeout_per_round_sec: int = 25,
) -> Dict[str, Any]:
    """
    Executes the full Build -> Mock Environment -> Simulate -> Fix -> Report loop.
    Can be called synchronously (tests/CLI) or inside a background worker thread.
    """
    ok_goal, reason = validate_sim_goal(goal)
    if not ok_goal:
        return {"status": "blocked", "error": reason}

    from backend.core.unleash_executive import _resolve_available_executive_model, _resolve_timeout_for_hardware
    from backend.core.paths import get_ollama_base_url

    active_model = _resolve_available_executive_model(model, get_ollama_base_url())
    timeout_per_round_sec = int(_resolve_timeout_for_hardware(float(timeout_per_round_sec)))

    sid = _sanitize_sim_id(sim_id or f"sim_{int(time.time())}_{os.urandom(2).hex()}")
    sdir = _sim_dir(sid)
    sdir.mkdir(parents=True, exist_ok=True)
    proj_name = sanitize_project_name(f"simlab_{sid}")
    ws_dir = resolve_safe_project_path(proj_name, "")
    ws_dir.mkdir(parents=True, exist_ok=True)
    best_dir = sdir / "best_checkpoint"

    persona_list = personas or ["first_time_user", "power_user", "bad_input_user", "defensive_auditor"]
    mock_files = generate_mock_environment(ws_dir, personas=persona_list)
    compose_spec = build_isolated_compose_spec(sid)
    (sdir / "docker-compose.sim.json").write_text(json.dumps(compose_spec, indent=2), encoding="utf-8")

    rounds_cap = max(1, min(100, int(max_rounds)))
    deadline = time.monotonic() + max(0.5, float(max_minutes)) * 60.0

    state: Dict[str, Any] = {
        "sim_id": sid,
        "project_name": proj_name,
        "goal": goal,
        "model": active_model,
        "status": "running",
        "max_rounds": rounds_cap,
        "rounds_completed": 0,
        "best_score": 0.0,
        "best_round": 0,
        "personas": persona_list,
        "mock_files": mock_files,
        "workspace_dir": str(ws_dir),
        "best_checkpoint_dir": str(best_dir),
        "docker_available_at_start": is_docker_running(),
        "rounds": [],
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _save_sim_state(sid, state)

    call_llm = llm_fn or (lambda p: _call_local_ollama(p, model=active_model))

    def _safe_generate(prompt: str, fallback: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        try:
            raw = call_llm(prompt)
            parsed = _parse_file_bundle_json(raw)
            if parsed:
                return parsed
        except Exception:
            pass
        return fallback or {}

    last_error_text = ""
    for rnd_idx in range(1, rounds_cap + 1):
        with _SIM_LOCK:
            if _SIM_CANCEL_FLAGS.get(sid, False):
                state["status"] = "cancelled"
                _save_sim_state(sid, state)
                break
        if time.monotonic() >= deadline:
            state["status"] = "passed" if state["best_score"] >= 1.0 else "partial_timeout"
            _save_sim_state(sid, state)
            break

        t_round = time.perf_counter()
        if rnd_idx == 1:
            build_prompt = (
                f"Build a self-contained Python app and simulation test suite for goal:\n{goal}\n\n"
                f"Simulated personas to test: {persona_list}.\n"
                f"Mock fixtures available under './sim_mocks/': {mock_files}.\n"
                "Provide JSON mapping file names (include 'app.py' and 'sim_suite.py') to source strings."
            )
            generated = _safe_generate(build_prompt, fallback=_synthesize_default_template(goal))
        else:
            existing_app = (ws_dir / "app.py").read_text(encoding="utf-8", errors="replace") if (ws_dir / "app.py").exists() else ""
            existing_suite = (ws_dir / "sim_suite.py").read_text(encoding="utf-8", errors="replace") if (ws_dir / "sim_suite.py").exists() else ""
            fix_prompt = (
                f"Simulation round {rnd_idx - 1} failed for goal: {goal}\n\n"
                f"Failure output:\n{last_error_text[:2500]}\n\n"
                f"Current app.py:\n{existing_app[:3000]}\n\n"
                f"Current sim_suite.py:\n{existing_suite[:2500]}\n\n"
                "Return JSON mapping fixed file names (e.g. 'app.py', 'sim_suite.py') to complete updated contents."
            )
            generated = _safe_generate(fix_prompt, fallback={})

        written = _write_workspace_files(ws_dir, generated)
        if not (ws_dir / "sim_suite.py").exists():
            written.extend(_write_workspace_files(ws_dir, _synthesize_default_template(goal)))

        run_res = _execute_sim_round(
            proj_name=proj_name,
            ws_dir=ws_dir,
            timeout_sec=timeout_per_round_sec,
            strict_sandbox=strict_sandbox,
        )
        combined_out = "\n".join(
            part for part in (
                str(run_res.get("stdout", "") or ""),
                str(run_res.get("stderr", "") or ""),
                str(run_res.get("error", "") or ""),
            ) if part
        )

        if run_res.get("status") == "security_block":
            round_entry = {
                "round": rnd_idx,
                "status": "blocked",
                "tests_passed": 0,
                "tests_total": 0,
                "score": 0.0,
                "duration_sec": round(time.perf_counter() - t_round, 2),
                "isolation_mode": run_res.get("zone", "QUARANTINE_AIRGAP"),
                "files_written": written,
                "error_excerpt": combined_out[:1200],
            }
            state["rounds"].append(round_entry)
            state["rounds_completed"] = rnd_idx
            state["status"] = "blocked"
            _save_sim_state(sid, state)
            break

        exit_code = int(run_res.get("exit_code", 1))
        passed_cnt, total_cnt, score = _extract_test_score(combined_out, exit_code)

        # Real deterministic AppSec & Python AST security gate on every round
        from backend.core.security_scanner import audit_workspace_security
        sec_audit = audit_workspace_security(ws_dir)
        sec_findings = sec_audit.get("findings") or []
        sec_valid = bool(sec_audit.get("valid", True))
        sec_report_lines = [
            f"[{f['severity']}] {f['file']}:{f['line']} {f['title']} — {f['remediation']}"
            for f in sec_findings
            if f.get("severity") in ("CRITICAL", "HIGH")
        ]
        if not sec_valid:
            score = min(score, 0.5)
            sec_block_text = "SECURITY AUDIT FAILED:\n" + "\n".join(sec_report_lines[:8])
            combined_out = (combined_out + "\n\n" + sec_block_text).strip()

        rnd_status = "passed" if (exit_code == 0 and sec_valid) else "failed"

        round_entry = {
            "round": rnd_idx,
            "status": rnd_status,
            "tests_passed": passed_cnt,
            "tests_total": total_cnt,
            "score": score,
            "duration_sec": round(time.perf_counter() - t_round, 2),
            "isolation_mode": run_res.get("mode", run_res.get("zone", "sandbox")),
            "files_written": written,
            "security_valid": sec_valid,
            "security_critical": int(sec_audit.get("critical_count", 0)),
            "security_high": int(sec_audit.get("high_count", 0)),
            "security_findings": sec_report_lines[:8],
            "error_excerpt": "" if rnd_status == "passed" else "\n".join(combined_out.splitlines()[-12:])[:1200],
        }
        state["rounds"].append(round_entry)
        state["rounds_completed"] = rnd_idx

        if score >= state["best_score"]:
            state["best_score"] = score
            state["best_round"] = rnd_idx
            if best_dir.exists():
                shutil.rmtree(best_dir, ignore_errors=True)
            shutil.copytree(ws_dir, best_dir, ignore=shutil.ignore_patterns("__pycache__"))

        if rnd_status == "passed":
            state["status"] = "passed"
            _save_sim_state(sid, state)
            break

        last_error_text = combined_out
        _save_sim_state(sid, state)

    if state["status"] == "running":
        state["status"] = "passed" if state["best_score"] >= 1.0 else "partial"

    report_md = _format_report_markdown(state)
    report_path = sdir / "report.md"
    report_path.write_text(report_md, encoding="utf-8")
    state["report_path"] = str(report_path)
    state["report_markdown"] = report_md
    _save_sim_state(sid, state)
    try:
        from backend.core.habit_miner import record_strategy_outcome
        record_strategy_outcome(
            domain="sim_lab",
            task_summary=str(state.get("goal") or "")[:180],
            strategy=f"rounds={state.get('rounds_completed')},score={state.get('best_score')}",
            outcome=str(state.get("status") or "partial"),
            lesson=f"Best score {state.get('best_score', 0):.2f} in {state.get('rounds_completed', 0)} rounds",
        )
    except Exception:
        pass
    if state.get("status") == "passed":
        try:
            from backend.core.self_patcher import record_training_trajectory
            record_training_trajectory(
                source="sim_lab_passed",
                prompt_text=str(state.get("goal") or ""),
                completion_text=report_md[:2500],
                metadata={
                    "sim_id": sid,
                    "best_score": state.get("best_score"),
                    "rounds_completed": state.get("rounds_completed"),
                },
            )
        except Exception:
            pass
    with _SIM_LOCK:
        _SIM_CANCEL_FLAGS.pop(sid, None)
        _SIM_THREADS.pop(sid, None)
    return state


def start_simulation_lab_async(
    goal: str,
    max_rounds: int = 5,
    max_minutes: float = 15.0,
    model: str = "unleash-qlora:latest",
    personas: Optional[List[str]] = None,
    strict_sandbox: bool = False,
) -> Dict[str, Any]:
    """Starts an autonomous Simulation Lab loop in a background daemon thread and returns `sim_id`."""
    ok_goal, reason = validate_sim_goal(goal)
    if not ok_goal:
        return {"status": "blocked", "error": reason}

    sid = _sanitize_sim_id(f"sim_{int(time.time())}_{os.urandom(2).hex()}")
    init_state = {
        "sim_id": sid,
        "goal": goal,
        "model": model,
        "status": "queued",
        "max_rounds": max(1, min(100, int(max_rounds))),
        "rounds_completed": 0,
        "best_score": 0.0,
        "best_round": 0,
        "personas": personas or ["first_time_user", "power_user", "bad_input_user", "defensive_auditor"],
        "mock_files": [],
        "rounds": [],
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    _save_sim_state(sid, init_state)

    with _SIM_LOCK:
        _SIM_CANCEL_FLAGS[sid] = False
        t = threading.Thread(
            target=run_simulation_lab,
            kwargs={
                "goal": goal,
                "max_rounds": max_rounds,
                "max_minutes": max_minutes,
                "model": model,
                "personas": personas,
                "strict_sandbox": strict_sandbox,
                "sim_id": sid,
            },
            daemon=True,
            name=f"SimLab-{sid}",
        )
        _SIM_THREADS[sid] = t
        t.start()

    return {
        "status": "started",
        "sim_id": sid,
        "goal": goal,
        "max_rounds": init_state["max_rounds"],
        "message": f"Simulation Lab '{sid}' started in background.",
    }

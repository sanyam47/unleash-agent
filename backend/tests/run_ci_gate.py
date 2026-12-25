"""
One-command verification & CI gate for Unleash Studio (`ai-trainer`).

Checks:
1. Python syntax (`py_compile`) across backend/api, backend/core, and backend/scripts.
2. JavaScript syntax (`node --check`, if Node is available) on frontend/script*.js.
3. Short-term voice history continuity & ephemeral memory entity guard.
4. Core offline verification suites (Simulation Lab, Wake Word, Dynamic Island HUD, Strict Sandbox).
"""

from __future__ import annotations

import py_compile
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def check_python_syntax() -> None:
    targets = []
    for sub in ("backend/api", "backend/core", "backend/scripts"):
        d = ROOT / sub
        if d.exists():
            targets.extend(sorted(d.glob("*.py")))
    for path in targets:
        py_compile.compile(str(path), doraise=True)


def check_js_syntax() -> str:
    node = shutil.which("node")
    if not node:
        return "SKIP (node not installed)"
    checked = 0
    targets = [ROOT / "frontend/script_v2.js", ROOT / "frontend/script.js"]
    js_dir = ROOT / "frontend/js"
    if js_dir.exists():
        targets.extend(sorted(js_dir.glob("*.js")))
    for p in targets:
        if p.exists():
            rel = p.relative_to(ROOT).as_posix()
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True)
            if proc.returncode != 0:
                raise AssertionError(f"JS syntax error in {rel}:\n{proc.stderr or proc.stdout}")
            checked += 1
    return f"OK ({checked} files)"


def check_voice_history_and_memory_guard() -> None:
    from backend.core import unleash_executive as je
    from backend.core.memory_pilot import is_ephemeral_test_entity

    # 1. Ephemeral test entity guard
    for junk in ("eval_code_fix_123", "proj_chat_179620", "project_179584", "batch_test_ws", "simlab_sim_1"):
        assert is_ephemeral_test_entity(junk), f"Expected ephemeral test entity to be blocked: {junk}"
    for real in ("User", "Unleash-Agent", "RTX 3050", "FastAPI"):
        assert not is_ephemeral_test_entity(real), f"Real entity falsely blocked: {real}"

    # 2. Voice short-term history continuity
    je._VOICE_HISTORY.clear()
    with patch.object(
        je,
        "dispatch_semantic_executive_action",
        side_effect=[
            {"status": "success", "action": "open_url", "reply": "Opened YouTube."},
            {"status": "success", "action": "open_url", "reply": "Searching YouTube for bb ki vines."},
        ],
    ) as mocked:
        je.dispatch_unleash_executive_action("open yt")
        je.dispatch_unleash_executive_action("search for bb ki vines")
        assert mocked.call_count == 2
        second_hist = mocked.call_args_list[1].kwargs["history"]
        assert len(second_hist) == 2 and second_hist[0]["content"] == "open yt"

    # 3. Generic UIA ui_interact dispatch
    from backend.core import gui_pilot as gp
    with patch.object(gp, "execute_self_healing_gui_action", return_value={"status": "success", "strategy": "uia"}) as uia_mock:
        ui_res = je._execute_parsed_executive_action(
            {"action": "ui_interact", "ui_action": "type_target", "target": "Search", "query": "bb ki vines", "press_enter": True, "reply": "Searching inside active window."},
            "search for bb ki vines",
            "unleash-qlora:latest",
            "http://127.0.0.1:11434",
            {},
        )
        assert ui_res is not None and ui_res["status"] == "success" and ui_res["action"] == "ui_interact"
        assert uia_mock.call_count == 1
        assert uia_mock.call_args.kwargs["target"] == "Search"
        assert uia_mock.call_args.kwargs["text"] == "bb ki vines"
        assert uia_mock.call_args.kwargs["press_enter"] is True

    # 4. Multi-step See -> Act -> Verify OS loop (verifies fresh post_snap reuse avoids duplicate scans)
    snap_calls = []
    snaps = iter([
        {"window_title": "YouTube", "process": "brave.exe", "elements": [{"type": "Edit", "name": "Search"}]},
        {"window_title": "YouTube - bb ki vines", "process": "brave.exe", "elements": [{"type": "Link", "name": "Latest Video"}]},
    ])
    def _counting_snap():
        snap_calls.append(1)
        return next(snaps)
    plans = iter([
        '{"action":"type_target","target":"Search","text":"bb ki vines","press_enter":true,"reply":"Searching YouTube"}',
        '{"action":"done","reply":"YouTube search results are open."}',
    ])
    loop_res = je.run_multistep_os_loop(
        "search bb ki vines on youtube",
        max_steps=4,
        llm_step_fn=lambda _msgs: next(plans),
        snapshot_fn=_counting_snap,
        action_fn=lambda _step: {"status": "success"},
    )
    assert loop_res["status"] == "success" and len(loop_res["steps"]) == 1
    assert loop_res["steps"][0]["state_changed"] is True
    assert len(snap_calls) == 2, f"Expected 2 snapshots with reuse, got {len(snap_calls)}"

    # 5. CDP attach probe helper exists & returns bool cleanly when unreachable
    from backend.core.browser_pilot import BrowserSessionManager
    mgr = BrowserSessionManager.get_instance()
    assert mgr._probe_cdp_endpoint("http://127.0.0.1:59999", timeout=0.2) is False


def check_security_scanner_ast() -> None:
    import tempfile
    from backend.core.security_scanner import audit_workspace_security

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        (p / "vuln.py").write_text(
            "import subprocess\n"
            "def bad(cur, name):\n"
            "    subprocess.run('echo ' + name, shell=True)\n"
            "    cur.execute(f'SELECT * FROM users WHERE name={name}')\n",
            encoding="utf-8",
        )
        res = audit_workspace_security(p)
        assert not res["valid"], "Expected vulnerable Python file to fail security audit"
        cats = {f["category"] for f in res["findings"]}
        assert "command_injection" in cats and "sql_injection" in cats, f"Missing expected categories: {cats}"

    # Verify Simulation Lab enforces security_scanner gate even when unittest passes
    import json
    from backend.core import sim_lab as sl
    vuln_bundle = json.dumps({
        "app.py": "def query(cur, name):\n    return cur.execute(f'SELECT * FROM t WHERE n={name}')\n",
        "sim_suite.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
    })
    clean_bundle = json.dumps({
        "app.py": "def query(cur, name):\n    return cur.execute('SELECT * FROM t WHERE n=?', (name,))\n",
        "sim_suite.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
    })
    bundles = iter([vuln_bundle, clean_bundle])
    res_sim = sl.run_simulation_lab(
        "Build a safe query helper",
        max_rounds=2,
        max_minutes=1.0,
        llm_fn=lambda _p: next(bundles),
        sim_id="sim_sec_gate_test",
    )
    assert res_sim["rounds"][0]["status"] == "failed" and not res_sim["rounds"][0]["security_valid"]
    assert res_sim["rounds"][0]["security_critical"] >= 1
    assert res_sim["status"] == "passed" and res_sim["rounds"][1]["security_valid"]
    assert res_sim["rounds_completed"] == 2
    import shutil
    for d in (sl._sim_dir("sim_sec_gate_test"), Path(res_sim["workspace_dir"])):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)


def run_script(rel_path: str) -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / rel_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f"{rel_path} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}")


def main() -> int:
    checks = [
        ("Python syntax (api/core/scripts)", check_python_syntax),
        ("JavaScript syntax (frontend/*.js)", check_js_syntax),
        ("Voice history + memory guard", check_voice_history_and_memory_guard),
        ("Python AST security scanner", check_security_scanner_ast),
        ("Simulation Lab suite", lambda: run_script("backend/tests/verify_sim_lab.py")),
        ("OS Pilot Hardening suite", lambda: run_script("backend/tests/verify_os_pilot_hardening.py")),
        ("Fast OS Layer (UIA Cache + CDP)", lambda: run_script("backend/tests/verify_fast_os_layer.py")),
        ("Screen Pointer Overlay suite", lambda: run_script("backend/tests/verify_pointer_overlay.py")),
        ("Mobile PWA suite", lambda: run_script("backend/tests/verify_mobile_pwa.py")),
        ("Cognitive & Self-Patch suite", lambda: run_script("backend/tests/verify_cognitive_and_self_patch.py")),
        ("Wake-word & study routing", lambda: run_script("backend/tests/verify_wake_word_and_study_routing.py")),
        ("Dynamic Island HUD", lambda: run_script("backend/tests/verify_dynamic_island_hud.py")),
        ("Strict Sandbox", lambda: run_script("backend/tests/verify_strict_sandbox.py")),
    ]

    passed = 0
    failed = 0
    t_total = time.perf_counter()
    for name, fn in checks:
        t0 = time.perf_counter()
        try:
            detail = fn()
            dt = time.perf_counter() - t0
            suffix = f" ({detail})" if isinstance(detail, str) else ""
            print(f"[PASS] {name}{suffix} - {dt:.2f}s")
            passed += 1
        except Exception as exc:
            dt = time.perf_counter() - t0
            print(f"[FAIL] {name} - {dt:.2f}s\n{exc}")
            failed += 1

    total_dt = time.perf_counter() - t_total
    print(f"\nCI Gate Summary: {passed} passed, {failed} failed ({total_dt:.2f}s)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

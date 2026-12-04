"""Verification suite for Upgrade #4 (Frontend IDE & Terminal UX):
- Live uvicorn FastAPI server on an ephemeral localhost port
- Headless Chromium E2E test via Playwright:
  * Loads index.html & offline xterm.js vendor bundle cleanly with zero page errors
  * Navigates Agent Studio / Model Forge / Skills & MCP / Traces & PTY tabs
  * Opens live xterm.js WebSocket PTY connected to PTYSessionManager, types interactively, verifies real shell output & sandbox block
  * Inspects inline Side-by-Side & Unified diffs, clicks Accept & Rollback, and verifies on-disk file restoration
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_diff_trace(ws: Path, proj_name: str, trace_dir: Path) -> str:
    from backend.core.run_tracer import RunTracer

    target = ws / "app.py"
    target.write_text("def calc():\n    return 1\n", encoding="utf-8")

    tracer = RunTracer(
        model="mock-frontier",
        harness_tier="frontier",
        project_name=proj_name,
        user_prompt="Update calc() return value to 42",
        trace_dir=trace_dir,
    )
    tracer.capture_file_before(ws, "edit_file", {"file_path": "app.py"})
    target.write_text("def calc():\n    return 42\n", encoding="utf-8")
    tracer.record_tool_call(1, "edit_file", {"file_path": "app.py"})
    tracer.record_tool_result(
        1,
        "edit_file",
        {"status": "success"},
        latency_ms=12.5,
        proj_dir=ws,
        args={"file_path": "app.py"},
    )
    tracer.finish_run("completed", step_count=1, eval_tokens=42)
    return tracer.run_id


def run_playwright_e2e() -> None:
    import uvicorn
    from playwright.sync_api import sync_playwright
    from backend.api.main import app
    from backend.core.agent_tools import register_custom_workspace
    from backend.core.pty_manager import get_pty_manager

    # Syntax sanity check on script_v2.js first
    js_chk = subprocess.run(["node", "-c", str(ROOT_DIR / "frontend" / "script_v2.js")], capture_output=True, text=True, timeout=10)
    assert js_chk.returncode == 0, f"script_v2.js syntax error: {js_chk.stderr}"

    port = _free_port()
    with tempfile.TemporaryDirectory() as td_ws, tempfile.TemporaryDirectory() as td_trace:
        ws = Path(td_ws).resolve()
        trace_dir = Path(td_trace).resolve()
        proj = "pw_ui_ws"
        register_custom_workspace(proj, ws)

        os.environ["UNLEASH_TRACE_DIR"] = str(trace_dir)
        run_id = _seed_diff_trace(ws, proj, trace_dir)

        cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
        server = uvicorn.Server(cfg)
        srv_thread = threading.Thread(target=server.run, daemon=True)
        srv_thread.start()

        deadline = time.time() + 15.0
        while not getattr(server, "started", False):
            if time.time() > deadline:
                raise RuntimeError("Uvicorn test server failed to start within 15s")
            time.sleep(0.05)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1400, "height": 900})
                page = context.new_page()

                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                base_url = f"http://127.0.0.1:{port}/"
                page.goto(base_url, wait_until="domcontentloaded", timeout=20000)

                assert page.locator("#btn-chat").is_visible(), "#btn-chat not visible"
                assert page.locator("#chat-section").is_visible(), "#chat-section not visible"
                has_xterm = page.evaluate("() => typeof window.Terminal === 'function'")
                assert has_xterm, "xterm.js failed to load from /static/vendor/xterm.js"
                print("[OK] Chat UI & offline xterm.js vendor loaded in Chromium")

                # Navigate through Model Forge, Skills & MCP, and Traces & PTY tabs
                page.click("#btn-forge")
                page.wait_for_selector("#train-section", state="visible", timeout=5000)
                page.click("#btn-skills")
                page.wait_for_selector("#skills-section", state="visible", timeout=5000)
                page.click("#btn-traces")
                page.wait_for_selector("#traces-section", state="visible", timeout=5000)
                print("[OK] Navbar navigation across Chat, Forge, Skills, and Traces & PTY verified")

                # Inspect seeded diff run, toggle Side-by-Side <-> Unified, Accept & Rollback
                page.wait_for_selector("#tracesRunsList", state="visible", timeout=5000)
                run_row = page.locator(f"#tracesRunsList [onclick*='{run_id}']").first
                run_row.wait_for(state="visible", timeout=8000)
                run_row.click()

                diff_card = page.locator(".inline-diff-card").first
                diff_card.wait_for(state="visible", timeout=8000)
                assert page.locator(".inline-diff-card table").count() >= 1, "Expected Side-by-Side table in diff card"

                page.click("#diffViewModeBtn")
                assert "Unified" in page.locator("#diffViewModeBtn").inner_text()
                assert page.locator(".inline-diff-card table").count() == 0, "Expected Unified view without table"

                page.locator(".diff-accept-btn").first.click()
                page.wait_for_function(
                    "() => document.querySelector('.inline-diff-card')?.innerText.includes('ACCEPTED')",
                    timeout=5000,
                )
                page.locator(".diff-rollback-btn").first.click()
                page.wait_for_function(
                    "() => document.querySelector('.inline-diff-card')?.innerText.includes('ROLLED BACK')",
                    timeout=5000,
                )
                reverted_txt = (ws / "app.py").read_text(encoding="utf-8")
                assert "return 1" in reverted_txt and "return 42" not in reverted_txt, f"File did not rollback on disk: {reverted_txt!r}"
                print("[OK] Inline Side-by-Side & Unified Diff Viewer + Accept & disk Rollback verified")

                # Live xterm.js + WebSocket interactive PTY session test
                page.fill("#ptyProjectInput", proj)
                page.fill("#ptySessionInput", "pw_term")
                page.click("#ptyStartBtn")
                page.wait_for_function(
                    "() => document.getElementById('ptyWsStatus')?.textContent === 'CONNECTED'",
                    timeout=10000,
                )

                # Type directly into xterm.js hidden textarea
                xterm_ta = page.locator("#livePtyTerminal .xterm-helper-textarea")
                xterm_ta.focus()
                page.keyboard.type("echo PW_XTERM_WS_OK")
                page.keyboard.press("Enter")
                page.wait_for_function(
                    "() => (document.getElementById('livePtyTerminal')?.innerText || '').includes('PW_XTERM_WS_OK')",
                    timeout=10000,
                )

                # Verify quick command bar executes inside workspace & respects sandbox block
                page.fill("#ptyQuickCmdInput", "python -c \"print(6*7)\"")
                page.click("#ptySendCmdBtn")
                page.wait_for_function(
                    "() => (document.getElementById('livePtyTerminal')?.innerText || '').includes('42')",
                    timeout=10000,
                )

                page.fill("#ptyQuickCmdInput", "cd ..")
                page.click("#ptySendCmdBtn")
                page.wait_for_function(
                    "() => (document.getElementById('livePtyTerminal')?.innerText || '').includes('SANDBOX BLOCK')",
                    timeout=8000,
                )

                page.click("#ptyKillBtn")
                page.wait_for_function(
                    "() => document.getElementById('ptyWsStatus')?.textContent === 'KILLED'",
                    timeout=5000,
                )
                assert not page_errors, f"Uncaught JS page errors: {page_errors}"
                print("[OK] Live xterm.js WebSocket PTY typing, output streaming, sandbox block, and kill verified")

                browser.close()
        finally:
            os.environ.pop("UNLEASH_TRACE_DIR", None)
            try:
                get_pty_manager().kill_session(proj, "pw_term")
            except Exception:
                pass
            server.should_exit = True
            srv_thread.join(timeout=5.0)


if __name__ == "__main__":
    run_playwright_e2e()
    print("\nALL UPGRADE #4 PLAYWRIGHT E2E UI CHECKS PASSED!")

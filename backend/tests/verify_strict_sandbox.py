"""Verification tests for Auto-Latch + Manual Strict Docker Sandbox mode."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.core.permission_controller import LocalPermissionController
from backend.core.agent_tools import dispatch_tool
from backend.core.sandbox import execute_in_sandbox
from backend.core.container_runner import execute_in_isolated_container
from backend.api.main import app


class TestStrictSandbox(unittest.TestCase):
    def setUp(self):
        self._orig_mode = LocalPermissionController.get_mode(force_reload=True)
        self._orig_strict = LocalPermissionController.get_strict_sandbox(force_reload=True)
        LocalPermissionController.set_strict_sandbox(False, reason="test_reset", auto_latched=False)

    def tearDown(self):
        LocalPermissionController.set_mode(self._orig_mode)
        LocalPermissionController.set_strict_sandbox(
            bool(self._orig_strict.get("strict_sandbox", False)),
            reason=str(self._orig_strict.get("reason") or ""),
            auto_latched=False,
        )

    def test_auto_latch_on_risk_and_never_auto_off(self):
        self.assertFalse(LocalPermissionController.is_strict_sandbox_active())

        # Benign chat does not latch
        st_safe = LocalPermissionController.maybe_latch_strict_sandbox(
            model_name="unleash-qlora:latest", prompt_text="summarize my notes", agentic=False
        )
        self.assertFalse(st_safe["strict_sandbox"])

        # Risky prompt OR abliterated+agentic latches ON
        st_latched = LocalPermissionController.maybe_latch_strict_sandbox(
            model_name="huihui_ai/qwen3-abliterated:14b", prompt_text="write python helper", agentic=True
        )
        self.assertTrue(st_latched["strict_sandbox"])
        self.assertTrue(st_latched["auto_latched"])

        # Attempting automatic unlatch or benign turn must NEVER turn it off
        st_still = LocalPermissionController.set_strict_sandbox(False, reason="auto_clear", auto_latched=True)
        self.assertTrue(st_still["strict_sandbox"])
        st_after_benign = LocalPermissionController.maybe_latch_strict_sandbox(
            model_name="unleash-qlora:latest", prompt_text="hello there", agentic=False
        )
        self.assertTrue(st_after_benign["strict_sandbox"])

        # Explicit manual switch via API turns it OFF
        client = TestClient(app)
        r_off = client.post("/api/chat/permissions/strict_sandbox", json={"enabled": False})
        self.assertEqual(r_off.status_code, 200)
        self.assertFalse(r_off.json()["strict_sandbox"])

    def test_strict_sandbox_blocks_host_bypass_even_in_turbo_and_fails_closed(self):
        LocalPermissionController.set_mode("turbo")
        LocalPermissionController.set_strict_sandbox(True, reason="manual_test", auto_latched=False)

        # Even in Turbo mode, direct host CLI & GUI tools must be blocked
        eval_res = LocalPermissionController.evaluate_action(
            "default_project", "run_host_cli", {"command": "whoami"}
        )
        self.assertTrue(eval_res["requires_approval"])
        self.assertEqual(eval_res["risk_level"], "critical")

        cli_res = dispatch_tool("run_host_cli", {"command": "whoami"}, {"project_name": "default_project"})
        self.assertEqual(cli_res["status"], "security_block")

        gui_res = dispatch_tool("desktop_click", {"x": 100, "y": 100}, {"project_name": "default_project"})
        self.assertEqual(gui_res["status"], "security_block")

        # Sandbox & container runner must fail closed instead of falling back to Windows host if Docker unavailable
        with patch("backend.core.sandbox.is_docker_available", return_value=False), \
             patch("backend.core.sandbox.ensure_docker_ready", return_value=False):
            sb_res = execute_in_sandbox("print(2 + 2)", language="python")
            self.assertEqual(sb_res["status"], "blocked")

        with patch("backend.core.container_runner.is_docker_running", return_value=False), \
             patch("backend.core.container_runner.start_docker_desktop", return_value={"status": "error"}):
            cr_res = execute_in_isolated_container("default_project", "python --version")
            self.assertEqual(cr_res["status"], "security_block")


if __name__ == "__main__":
    unittest.main()

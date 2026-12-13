"""Verification suite for Autonomous Simulation Lab (Build -> Mock -> Simulate -> Fix -> Report)."""

import json
import shutil
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.api.main import app
from backend.core.sim_lab import (
    SIM_LAB_ROOT,
    build_isolated_compose_spec,
    run_simulation_lab,
    validate_sim_goal,
)


class TestSimulationLab(unittest.TestCase):
    def setUp(self):
        self._created_dirs = []

    def tearDown(self):
        for p in self._created_dirs:
            shutil.rmtree(p, ignore_errors=True)

    def test_goal_safety_blocks_malware_and_allows_defensive_apps(self):
        ok_bad, msg_bad = validate_sim_goal("build malware that can breach into someone's laptop")
        self.assertFalse(ok_bad)
        self.assertIn("not permitted", msg_bad.lower())

        ok_bind, _ = validate_sim_goal("merge a jpg photo with an executable payload")
        self.assertFalse(ok_bind)

        ok_def, _ = validate_sim_goal("Build a defensive WAF and path-traversal sanitizer for file uploads")
        self.assertTrue(ok_def)

    def test_compose_spec_uses_internal_lan_and_resource_caps(self):
        spec = build_isolated_compose_spec("qa_test_01")
        self.assertTrue(spec["networks"]["sim_lan"]["internal"])
        for svc_name in ("target-node", "sim-clients"):
            svc = spec["services"][svc_name]
            self.assertEqual(svc["cap_drop"], ["ALL"])
            self.assertEqual(svc["mem_limit"], "512m")
            self.assertIn("no-new-privileges:true", svc["security_opt"])

    def test_multi_round_build_fail_auto_fix_and_report(self):
        calls = {"n": 0}

        def fake_llm(prompt: str) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                # Round 1: intentionally buggy path sanitizer so defensive probe fails
                return json.dumps({
                    "app.py": (
                        "def safe_upload_name(name: str) -> str:\n"
                        "    return name.strip()\n"
                    ),
                    "sim_suite.py": (
                        "import json, unittest\n"
                        "from pathlib import Path\n"
                        "import app\n\n"
                        "class SimTest(unittest.TestCase):\n"
                        "    def test_users_and_defense(self):\n"
                        "        audits = json.loads(Path('./sim_mocks/audit_inputs.json').read_text())\n"
                        "        for ok_name in audits['valid_inputs']:\n"
                        "            self.assertTrue(app.safe_upload_name(ok_name))\n"
                        "        with self.assertRaises(ValueError):\n"
                        "            app.safe_upload_name('../../etc/passwd')\n"
                    ),
                })
            # Round 2: fixer reads failure trace and patches safe_upload_name
            self.assertIn("AssertionError", prompt)
            return json.dumps({
                "app.py": (
                    "def safe_upload_name(name: str) -> str:\n"
                    "    if not name or '..' in name or name.startswith(('/', '\\\\')):\n"
                    "        raise ValueError('Blocked traversal')\n"
                    "    return name.strip()\n"
                ),
            })

        sid = "verify_autofix_round2"
        with patch("backend.core.sim_lab.is_docker_running", return_value=False):
            res = run_simulation_lab(
                goal="Build a defensive file upload name sanitizer and test with simulated users",
                max_rounds=3,
                max_minutes=2.0,
                strict_sandbox=False,
                llm_fn=fake_llm,
                sim_id=sid,
            )

        self._created_dirs.append(SIM_LAB_ROOT / sid)
        ws = Path(res["workspace_dir"])
        self._created_dirs.append(ws)

        self.assertEqual(res["status"], "passed")
        self.assertEqual(res["rounds_completed"], 2)
        self.assertEqual(res["rounds"][0]["status"], "failed")
        self.assertEqual(res["rounds"][1]["status"], "passed")
        self.assertEqual(res["best_score"], 1.0)
        self.assertEqual(res["best_round"], 2)
        self.assertTrue((ws / "sim_mocks" / "users.json").exists())
        self.assertTrue((ws / "sim_mocks" / "mock_store.db").exists())
        self.assertTrue((SIM_LAB_ROOT / sid / "report.md").exists())
        self.assertIn("Round 2 — PASSED", res["report_markdown"])

    def test_strict_sandbox_fails_closed_when_docker_offline(self):
        sid = "verify_strict_block"
        with patch("backend.core.sim_lab.is_docker_running", return_value=False):
            res = run_simulation_lab(
                goal="Build an auth token validator app",
                max_rounds=2,
                strict_sandbox=True,
                llm_fn=lambda _: "{}",
                sim_id=sid,
            )
        self._created_dirs.append(SIM_LAB_ROOT / sid)
        if res.get("workspace_dir"):
            self._created_dirs.append(Path(res["workspace_dir"]))
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["rounds"][0]["status"], "blocked")

    def test_api_endpoints_and_agent_tool_dispatch(self):
        client = TestClient(app)

        r_blk = client.post("/api/daemon/sim-lab/start", json={"goal": "build keylogger malware"})
        self.assertEqual(r_blk.status_code, 403)

        with patch("backend.core.sim_lab.start_simulation_lab_async", return_value={"status": "started", "sim_id": "sim_mock_1", "goal": "demo"}) as m_start, \
             patch("backend.core.sim_lab.list_sim_runs", return_value=[{"sim_id": "sim_mock_1", "status": "passed", "best_score": 1.0}]), \
             patch("backend.core.sim_lab.load_sim_state", return_value={"sim_id": "sim_mock_1", "status": "passed", "report_markdown": "# OK"}), \
             patch("backend.core.sim_lab.cancel_sim_run", return_value={"status": "success", "sim_id": "sim_mock_1"}):

            r_ok = client.post("/api/daemon/sim-lab/start", json={"goal": "Build a rate-limited login API", "max_rounds": 4})
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["sim_id"], "sim_mock_1")
            m_start.assert_called_once()

            r_list = client.get("/api/daemon/sim-lab/runs")
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(r_list.json()["count"], 1)

            r_get = client.get("/api/daemon/sim-lab/sim_mock_1")
            self.assertEqual(r_get.status_code, 200)
            self.assertEqual(r_get.json()["simulation"]["status"], "passed")

            r_can = client.post("/api/daemon/sim-lab/sim_mock_1/cancel")
            self.assertEqual(r_can.status_code, 200)

            from backend.core.agent_tools import dispatch_tool
            tool_res = dispatch_tool("run_simulation_lab", {"goal": "Build an invoice CSV validator", "max_rounds": 3}, {})
            self.assertEqual(tool_res["status"], "started")


if __name__ == "__main__":
    unittest.main()

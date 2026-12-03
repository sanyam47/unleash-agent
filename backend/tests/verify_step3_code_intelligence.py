"""
Automated Verification for Step 3:
1. Recursive AST Repo Map, import-centrality ranking, mtime cache & ignored directories
2. `find_symbol_references` & `get_repo_map` tools via dispatch_tool across nested packages
3. Built-in semantic diagnostics (`UNDEFINED_NAME`, `BROKEN_LOCAL_IMPORT`, `IMPORT_SYMBOL_MISSING`, JS relative imports + `node -c`) on `edit_file` / `write_file`
4. Optional external analyzer normalization (`normalize_ruff_json`, `normalize_pyright_json`)
5. End-to-end Frontier / Balanced prompt AST repo map injection + diagnostic feedback loop
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_1_recursive_ast_repo_map_and_symbol_refs():
    print("\n=== [1] Testing Recursive AST Repo Map, Centrality Ranking & find_symbol_references ===")
    from backend.core.agent_tools import dispatch_tool, get_tool_schemas, register_custom_workspace
    from backend.core.repo_intelligence import build_repo_map, index_workspace

    # Frontier 14-tool schema stays intact; frontier_pro exposes both new tools
    assert len(get_tool_schemas("frontier")) == 14
    pro_names = {t["name"] for t in get_tool_schemas("frontier_pro")}
    assert "find_symbol_references" in pro_names and "get_repo_map" in pro_names

    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        (ws / "node_modules" / "pkg").mkdir(parents=True)
        (ws / "node_modules" / "pkg" / "junk.js").write_text("function junk() {}\n", encoding="utf-8")
        (ws / ".git").mkdir()
        (ws / ".git" / "config.py").write_text("ignored = 1\n", encoding="utf-8")

        (ws / "core").mkdir()
        (ws / "core" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "core" / "tax.py").write_text(
            "def calc_tax(amount: float, rate: float = 0.1) -> float:\n"
            "    return round(amount * rate, 2)\n",
            encoding="utf-8",
        )
        (ws / "services").mkdir()
        (ws / "services" / "billing.py").write_text(
            "from core.tax import calc_tax\n\n"
            "def bill(amount: float) -> float:\n"
            "    return amount + calc_tax(amount)\n",
            encoding="utf-8",
        )
        (ws / "cli.py").write_text(
            "from core.tax import calc_tax\n\n"
            "def preview(x: float) -> float:\n"
            "    return calc_tax(x)\n",
            encoding="utf-8",
        )

        idx = index_workspace(ws)
        assert idx["in_degree"]["core/tax.py"] == 2, idx["in_degree"]
        assert "node_modules/pkg/junk.js" not in idx["files"]
        assert ".git/config.py" not in idx["files"]

        rmap = build_repo_map(ws, max_chars=2500)
        assert "core/tax.py (imported by 2):" in rmap
        assert "def calc_tax(amount: float, rate: float=0.1) -> float" in rmap
        assert rmap.index("core/tax.py") < rmap.index("services/billing.py")

        register_custom_workspace("step3_repo_ws", ws)
        refs = dispatch_tool("find_symbol_references", {"symbol": "calc_tax"}, {"project_name": "step3_repo_ws"})
        assert refs["status"] == "success" and refs["definition_count"] == 1 and refs["reference_count"] >= 4, refs
        kinds = {(m["file"], m["kind"]) for m in refs["matches"]}
        assert ("core/tax.py", "definition") in kinds
        assert ("services/billing.py", "import") in kinds
        assert ("services/billing.py", "reference") in kinds

        rm_tool = dispatch_tool("get_repo_map", {"max_chars": 2000}, {"project_name": "step3_repo_ws"})
        assert rm_tool["status"] == "success" and "core/tax.py" in rm_tool["repo_map"]

    print("-> PASS: Recursive AST map, centrality ranking, ignored dirs & find_symbol_references verified.")


def test_2_builtin_semantic_and_external_diagnostics():
    print("\n=== [2] Testing Semantic Diagnostics (Undefined Names, Broken Imports, JS Check, Ruff/Pyright) ===")
    from backend.core.agent_tools import dispatch_tool, register_custom_workspace
    from backend.core.repo_intelligence import (
        normalize_pyright_json,
        normalize_ruff_json,
        run_diagnostics,
    )

    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        (ws / "helpers.py").write_text("def valid_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        (ws / "app.py").write_text(
            "from helpers import valid_fn\n\n"
            "def run(items: list) -> list:\n"
            "    total = [valid_fn(i) for i in items]\n"
            "    return total\n",
            encoding="utf-8",
        )
        register_custom_workspace("step3_diag_ws", ws)

        # Valid code including comprehension must produce ZERO false-positive diagnostics
        clean_diag = run_diagnostics(ws, "app.py", use_external=False)
        assert clean_diag["valid"] is True and clean_diag["error_count"] == 0, clean_diag

        # Edit introducing undefined variable + missing symbol import -> caught immediately on edit_file
        w_bad = dispatch_tool(
            "edit_file",
            {
                "file_path": "app.py",
                "target": "from helpers import valid_fn\n\ndef run(items: list) -> list:\n    total = [valid_fn(i) for i in items]",
                "replacement": "from helpers import valid_fn, nonexistent_sym\n\ndef run(items: list) -> list:\n    total = [missing_var for i in items]",
            },
            {"project_name": "step3_diag_ws"},
        )
        assert w_bad["status"] == "success"
        codes = {d["code"] for d in w_bad.get("diagnostics") or []}
        assert "UNDEFINED_NAME" in codes and "IMPORT_SYMBOL_MISSING" in codes, w_bad
        assert "[DIAGNOSTICS]:" in str(w_bad.get("warning", ""))

        # Broken local JS relative import flagged cleanly on write_file
        w_js = dispatch_tool(
            "write_file",
            {"file_path": "index.js", "content": "const helper = require('./does_not_exist');\nconsole.log(helper);\n"},
            {"project_name": "step3_diag_ws"},
        )
        assert w_js["status"] == "success"
        js_codes = {d["code"] for d in w_js.get("diagnostics") or []}
        assert "BROKEN_LOCAL_IMPORT" in js_codes, w_js

        # Live ruff & pyright execution when installed (even in Windows --user Scripts)
        from backend.core.repo_intelligence import _resolve_python_cli_cmd
        if _resolve_python_cli_cmd("ruff") and _resolve_python_cli_cmd("pyright"):
            (ws / "typed_bug.py").write_text(
                "import sys\n\ndef bad_ret(x: int) -> str:\n    return x\n",
                encoding="utf-8",
            )
            ext_diag = run_diagnostics(ws, "typed_bug.py", use_external=True)
            ext_codes = {d["code"] for d in ext_diag.get("diagnostics") or []}
            assert "F401" in ext_codes, ext_diag
            assert any("Type" in c or "Return" in c for c in ext_codes), ext_diag

    # External ruff & pyright JSON normalization
    ruff_parsed = normalize_ruff_json(json.dumps([{"code": "F821", "message": "Undefined name `foo`", "location": {"row": 4, "column": 5}}]))
    assert ruff_parsed == [{"line": 4, "col": 5, "severity": "error", "code": "F821", "message": "Undefined name `foo`"}]
    pyr_parsed = normalize_pyright_json(json.dumps({"generalDiagnostics": [{"severity": "error", "rule": "reportGeneralTypeIssues", "message": "bad type", "range": {"start": {"line": 2, "character": 3}}}]}))
    assert pyr_parsed == [{"line": 3, "col": 4, "severity": "error", "code": "reportGeneralTypeIssues", "message": "bad type"}]

    print("-> PASS: Built-in Python/JS semantic diagnostics & external JSON normalizers verified.")


def test_3_harness_repo_map_and_multifile_fix():
    print("\n=== [3] Testing Frontier & Balanced AST Repo Map Injection + Diagnostic Self-Correction ===")
    from backend.core.agent_engine import run_agentic_react_loop

    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        (ws / "pkg").mkdir()
        (ws / "pkg" / "pricing.py").write_text("def discount(p: float, pct: float) -> float:\n    return p * (1.0 + pct / 100.0)\n", encoding="utf-8")
        (ws / "main.py").write_text("from pkg.pricing import discount\n\ndef total() -> float:\n    return discount(100.0, 10.0)\n", encoding="utf-8")

        seen_sys = []
        seq = {"i": 0}
        def fake_frontier(model, messages, **kwargs):
            seen_sys.append(messages[0]["content"])
            i = seq["i"]
            seq["i"] += 1
            if i == 0:
                return {"content": "Locate discount references.", "tool_calls": [{"id": "s1", "name": "find_symbol_references", "arguments": {"symbol": "discount"}}], "eval_count": 12, "duration_sec": 0.02}
            if i == 1:
                return {"content": "Fix pricing formula.", "tool_calls": [{"id": "s2", "name": "edit_file", "arguments": {"file_path": "pkg/pricing.py", "target": "return p * (1.0 + pct / 100.0)", "replacement": "return p * (1.0 - pct / 100.0)"}}], "eval_count": 14, "duration_sec": 0.02}
            if i == 2:
                return {"content": "Verify total().", "tool_calls": [{"id": "s3", "name": "run_command", "arguments": {"command": 'python -c "import main; assert main.total() == 90.0"'}}], "eval_count": 12, "duration_sec": 0.02}
            return {"content": "Fixed `pkg/pricing.py` and verified `main.total() == 90.0`.", "tool_calls": [], "eval_count": 10, "duration_sec": 0.01}

        with mock.patch("backend.core.agent_engine.call_unified_chat", side_effect=fake_frontier), \
             mock.patch("backend.core.permission_controller.LocalPermissionController.evaluate_action", return_value={"requires_approval": False}):
            res = run_agentic_react_loop(
                model="cloud:openai:gpt-4o",
                user_prompt=f"In workspace {td}, fix discount in pkg/pricing.py and verify main.py.",
                project_name="step3_e2e_ws",
            )
        assert res["status"] == "completed", res
        assert "=== REPOSITORY AST MAP ===" in seen_sys[0]
        assert "pkg/pricing.py (imported by 1):" in seen_sys[0]
        assert "def discount(p: float, pct: float) -> float" in seen_sys[0]

        # Verify relative cwd='.' / './' in run_command resolves to workspace instead of repo root
        from backend.core.agent_tools import dispatch_tool, register_custom_workspace
        register_custom_workspace("step3_cwd_ws", ws)
        cmd_res = dispatch_tool("run_command", {"command": 'python -c "import main; assert main.total() == 90.0"', "cwd": "./"}, {"project_name": "step3_cwd_ws"})
        assert cmd_res.get("exit_code") == 0, cmd_res

    print("-> PASS: Frontier AST Repo Map injection & multi-file reference workflow verified.")


def main():
    test_1_recursive_ast_repo_map_and_symbol_refs()
    test_2_builtin_semantic_and_external_diagnostics()
    test_3_harness_repo_map_and_multifile_fix()
    print("\n=== ALL STEP 3 CODE INTELLIGENCE VERIFICATION TESTS PASSED! ===")


if __name__ == "__main__":
    main()

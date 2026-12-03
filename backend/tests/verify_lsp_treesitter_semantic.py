"""Verification suite for Upgrade #2:
- Persistent LSP daemons (pyright-langserver & typescript-language-server)
- Multi-language tree-sitter AST extraction & syntax diagnostics (Python, TS, Go, Rust)
- AST-chunked hybrid semantic code index & agent_tools dispatch integration
- Frontier schema count invariant (`len(get_tool_schemas("frontier")) == 14`)
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.core.agent_tools import dispatch_tool, get_tool_schemas
from backend.core.lsp_client import get_lsp_manager
from backend.core.repo_intelligence import build_repo_map, index_workspace, run_diagnostics
from backend.core.semantic_code_index import semantic_code_search


def test_tool_schema_invariants() -> None:
    frontier = get_tool_schemas("frontier")
    assert len(frontier) == 14, f"Expected 14 frontier tools, got {len(frontier)}"
    pro_names = {t["name"] for t in get_tool_schemas("frontier_pro")}
    full_names = {t["name"] for t in get_tool_schemas("full")}
    for expected in ("semantic_code_search", "lsp_query"):
        assert expected in pro_names, f"{expected} missing from frontier_pro tools"
        assert expected in full_names, f"{expected} missing from full tools"
    print("[OK] Tool schema invariants passed (frontier=14, pro/full include semantic_code_search & lsp_query)")


def test_multi_language_tree_sitter_and_semantic_index() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "auth").mkdir()
        (ws / "auth" / "jwt_handler.py").write_text(
            'def verify_jwt_token(token: str) -> dict:\n'
            '    """Validate JWT signature and expiration claims."""\n'
            '    if not token.startswith("Bearer "):\n'
            '        raise ValueError("Missing bearer prefix")\n'
            '    return {"sub": "user-123"}\n',
            encoding="utf-8",
        )
        (ws / "billing.ts").write_text(
            'export class InvoiceCalculator {\n'
            '  computeTax(subtotalCents: number): number {\n'
            '    return Math.round(subtotalCents * 0.18);\n'
            '  }\n'
            '}\n'
            'export const formatCurrency = (cents: number): string => `$${(cents / 100).toFixed(2)}`;\n',
            encoding="utf-8",
        )
        (ws / "server.go").write_text(
            'package main\n\nimport "fmt"\n\ntype RateLimiter struct {\n\tMaxRequests int\n}\n\n'
            'func (r *RateLimiter) AllowRequest(ip string) bool {\n\treturn ip != ""\n}\n\n'
            'func StartHttpGateway(port int) {\n\tfmt.Println(port)\n}\n',
            encoding="utf-8",
        )
        (ws / "crypto.rs").write_text(
            'use std::collections::HashMap;\n\npub struct KeyVault {\n    pub keys: HashMap<String, String>,\n}\n\n'
            'pub fn derive_hmac_digest(secret: &str) -> usize {\n    secret.len()\n}\n',
            encoding="utf-8",
        )
        (ws / "broken.go").write_text(
            'package main\nfunc BrokenGo( {\n    return 1\n}\n',
            encoding="utf-8",
        )

        idx = index_workspace(ws)
        files = idx["files"]
        assert "auth/jwt_handler.py" in files
        assert "billing.ts" in files
        assert "server.go" in files
        assert "crypto.rs" in files

        ts_syms = {s["name"] for s in files["billing.ts"]["symbols"]}
        go_syms = {s["name"] for s in files["server.go"]["symbols"]}
        rs_syms = {s["name"] for s in files["crypto.rs"]["symbols"]}
        assert {"InvoiceCalculator", "computeTax", "formatCurrency"}.issubset(ts_syms), f"TS syms: {ts_syms}"
        assert {"RateLimiter", "AllowRequest", "StartHttpGateway"}.issubset(go_syms), f"Go syms: {go_syms}"
        assert {"KeyVault", "derive_hmac_digest"}.issubset(rs_syms), f"Rust syms: {rs_syms}"

        rmap = build_repo_map(ws, max_chars=2500)
        assert "billing.ts" in rmap and "server.go" in rmap and "crypto.rs" in rmap

        bad_go = run_diagnostics(ws, "broken.go", use_external=False)
        assert not bad_go["valid"] and any(d["code"] == "SYNTAX_ERROR" for d in bad_go["diagnostics"]), bad_go

        # Semantic AST-chunk search tests across languages
        res_py = semantic_code_search(ws, "how are JWT token claims verified", top_k=5)
        assert res_py["hits"] and res_py["hits"][0]["file"] == "auth/jwt_handler.py", res_py
        assert res_py["hits"][0]["symbol"] == "verify_jwt_token"

        res_go = semantic_code_search(ws, "request rate limiter ip", top_k=5, language="go")
        assert res_go["hits"] and res_go["hits"][0]["file"] == "server.go", res_go

        res_rs = semantic_code_search(ws, "hmac digest secret", top_k=5, path_prefix="crypto.rs")
        assert res_rs["hits"] and res_rs["hits"][0]["symbol"] == "derive_hmac_digest", res_rs

        print("[OK] Multi-language tree-sitter AST extraction & semantic code search passed")


def test_python_and_typescript_persistent_lsp() -> None:
    mgr = get_lsp_manager()
    try:
        # 1) Python LSP persistent diagnostics + definition/hover/references
        with tempfile.TemporaryDirectory() as py_tmp:
            ws_py = Path(py_tmp)
            (ws_py / "math_util.py").write_text(
                "def multiply_pair(a: int, b: int) -> int:\n    return a * b\n",
                encoding="utf-8",
            )
            bad_py = (
                "from math_util import multiply_pair\n\n"
                "def bad_caller() -> int:\n"
                "    val: str = 123\n"
                "    return multiply_pair(2, val)\n"
            )
            (ws_py / "app.py").write_text(bad_py, encoding="utf-8")

            t0 = time.perf_counter()
            diag_bad = run_diagnostics(ws_py, "app.py", use_external=True)
            t_cold = (time.perf_counter() - t0) * 1000
            assert not diag_bad["valid"], f"Expected Python LSP errors, got: {diag_bad}"
            assert any(d.get("source") == "lsp" for d in diag_bad["diagnostics"]), f"Expected source='lsp', got: {diag_bad}"

            good_py = (
                "from math_util import multiply_pair\n\n"
                "def good_caller() -> int:\n"
                "    val: int = 123\n"
                "    return multiply_pair(2, val)\n"
            )
            (ws_py / "app.py").write_text(good_py, encoding="utf-8")
            t1 = time.perf_counter()
            diag_good = run_diagnostics(ws_py, "app.py", use_external=True)
            t_warm = (time.perf_counter() - t1) * 1000
            assert diag_good["valid"], f"Expected clean Python file after fix, got: {diag_good}"
            assert t_warm < 2000, f"Expected warm Python LSP <2000ms, got {t_warm:.1f}ms"

            defn = mgr.lsp_query(ws_py, ws_py / "app.py", action="definition", line=5, col=13)
            hov = mgr.lsp_query(ws_py, ws_py / "app.py", action="hover", line=5, col=13)
            refs = mgr.lsp_query(ws_py, ws_py / "math_util.py", action="references", line=1, col=6)
            assert defn["status"] == "success" and any(loc["file"] == "math_util.py" for loc in defn["locations"]), defn
            assert hov["status"] == "success" and "multiply_pair" in hov.get("contents", ""), hov
            assert refs["status"] == "success" and len(refs["locations"]) >= 2, refs
            print(f"[OK] Python persistent LSP verified (cold={t_cold:.0f}ms, warm={t_warm:.0f}ms, defn/hover/refs valid)")

        # 2) TypeScript LSP persistent diagnostics + definition/hover/references
        with tempfile.TemporaryDirectory() as ts_tmp:
            ws_ts = Path(ts_tmp)
            (ws_ts / "tsconfig.json").write_text(
                json.dumps({"compilerOptions": {"strict": True, "noEmit": True, "target": "ES2020"}}),
                encoding="utf-8",
            )
            (ws_ts / "helper.ts").write_text(
                "export function addNums(a: number, b: number): number {\n  return a + b;\n}\n",
                encoding="utf-8",
            )
            bad_ts = (
                'import { addNums } from "./helper";\n'
                "export function broken(): number {\n"
                '  const x: number = "wrong";\n'
                "  return addNums(1, x);\n"
                "}\n"
            )
            (ws_ts / "app.ts").write_text(bad_ts, encoding="utf-8")

            t0 = time.perf_counter()
            diag_ts_bad = run_diagnostics(ws_ts, "app.ts", use_external=True)
            t_cold = (time.perf_counter() - t0) * 1000
            assert not diag_ts_bad["valid"], f"Expected TypeScript LSP error, got: {diag_ts_bad}"
            assert any(d.get("source") == "lsp" for d in diag_ts_bad["diagnostics"]), diag_ts_bad

            good_ts = (
                'import { addNums } from "./helper";\n'
                "export function fixed(): number {\n"
                "  const x: number = 2;\n"
                "  return addNums(1, x);\n"
                "}\n"
            )
            (ws_ts / "app.ts").write_text(good_ts, encoding="utf-8")
            t1 = time.perf_counter()
            diag_ts_good = run_diagnostics(ws_ts, "app.ts", use_external=True)
            t_warm = (time.perf_counter() - t1) * 1000
            assert diag_ts_good["valid"], f"Expected clean TypeScript file after fix, got: {diag_ts_good}"

            defn = mgr.lsp_query(ws_ts, ws_ts / "app.ts", action="definition", line=4, col=10)
            hov = mgr.lsp_query(ws_ts, ws_ts / "app.ts", action="hover", line=4, col=10)
            refs = mgr.lsp_query(ws_ts, ws_ts / "helper.ts", action="references", line=1, col=17)
            assert defn["status"] == "success" and any(loc["file"] == "helper.ts" for loc in defn["locations"]), defn
            assert hov["status"] == "success" and "addNums" in hov.get("contents", ""), hov
            assert refs["status"] == "success" and len(refs["locations"]) >= 2, refs
            print(f"[OK] TypeScript persistent LSP verified (cold={t_cold:.0f}ms, warm={t_warm:.0f}ms, defn/hover/refs valid)")

        # 3) Live dispatch_tool check on the ai-trainer workspace itself
        import backend.core.agent_tools as at_mod
        orig_get_project_dir = at_mod.get_project_dir
        at_mod.get_project_dir = lambda _name: ROOT_DIR
        try:
            sem_res = dispatch_tool("semantic_code_search", {"query": "LSPManager goto_definition", "top_k": 3}, {"project_name": "ai-trainer"})
            assert sem_res.get("status") == "success" and sem_res.get("hits"), sem_res
            lsp_res = dispatch_tool("lsp_query", {"path": "backend/core/lsp_client.py", "action": "hover", "line": 145, "col": 10}, {"project_name": "ai-trainer"})
            assert lsp_res.get("status") == "success", lsp_res
        finally:
            at_mod.get_project_dir = orig_get_project_dir
            mgr.shutdown_workspace(ROOT_DIR)
        print("[OK] agent_tools dispatch for semantic_code_search & lsp_query verified")
    finally:
        mgr.shutdown_all()


if __name__ == "__main__":
    test_tool_schema_invariants()
    test_multi_language_tree_sitter_and_semantic_index()
    test_python_and_typescript_persistent_lsp()
    print("\nALL UPGRADE #2 VERIFICATION CHECKS PASSED!")

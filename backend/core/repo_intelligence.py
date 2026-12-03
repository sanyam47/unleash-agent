"""
Cross-File AST Repo Intelligence & Semantic Diagnostics for Unleash-Agent (Step 3).

Provides:
1. Recursive, mtime-cached workspace symbol indexing (Python AST + JS/TS signatures + imports).
2. Import-centrality ranked `build_repo_map(project_dir, max_chars=...)`.
3. Cross-file `find_symbol_references(project_dir, symbol, ...)` separating definitions from call/import sites.
4. Zero-dependency built-in semantic diagnostics (`UNDEFINED_NAME` scope analyzer, `BROKEN_LOCAL_IMPORT`,
   `IMPORT_SYMBOL_MISSING`, `node -c` JS check) plus optional `ruff`, `pyright`, `tsc`, and `eslint`
   normalization when installed.
"""

import ast
import builtins
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


_IGNORE_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "dist",
    "build",
    ".next",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}

_CODE_EXTS = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".cc",
    ".hpp",
    ".html",
    ".css",
}
_PYTHON_BUILTINS: Set[str] = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__package__", "__spec__", "__all__", "__builtins__"}

_INDEX_LOCK = threading.Lock()
_FILE_PARSE_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}


def _is_ignored_path(rel_parts: Tuple[str, ...]) -> bool:
    for part in rel_parts:
        if part in _IGNORE_DIRS or (part.startswith(".") and part not in (".", "..")):
            return True
    return False


def _format_py_arg(arg: ast.arg, default: Optional[ast.expr] = None) -> str:
    txt = arg.arg
    if arg.annotation is not None:
        try:
            txt += f": {ast.unparse(arg.annotation)}"
        except Exception:
            pass
    if default is not None:
        try:
            d_str = ast.unparse(default)
            if len(d_str) > 16:
                d_str = "..."
            txt += f"={d_str}"
        except Exception:
            txt += "=..."
    return txt


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args_obj = node.args
    pos_args = list(args_obj.posonlyargs) + list(args_obj.args)
    defaults = [None] * (len(pos_args) - len(args_obj.defaults)) + list(args_obj.defaults)
    rendered = [_format_py_arg(a, d) for a, d in zip(pos_args, defaults)]
    if args_obj.vararg:
        rendered.append("*" + _format_py_arg(args_obj.vararg))
    for ka, kd in zip(args_obj.kwonlyargs, args_obj.kw_defaults):
        rendered.append(_format_py_arg(ka, kd))
    if args_obj.kwarg:
        rendered.append("**" + _format_py_arg(args_obj.kwarg))
    ret = ""
    if node.returns is not None:
        try:
            ret_s = ast.unparse(node.returns)
            if len(ret_s) <= 32:
                ret = f" -> {ret_s}"
        except Exception:
            pass
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    sig = f"{prefix} {node.name}({', '.join(rendered)}){ret}"
    return sig[:130]


def _parse_python_file(text: str) -> Dict[str, Any]:
    symbols: List[Dict[str, Any]] = []
    imports: List[Dict[str, Any]] = []
    exported_names: Set[str] = set()
    syntax_error: Optional[str] = None

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return {
            "lang": "python",
            "symbols": [],
            "imports": [],
            "exported_names": set(),
            "syntax_error": f"SyntaxError line {exc.lineno}: {exc.msg}",
        }

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            exported_names.add(node.name)
            symbols.append({
                "name": node.name,
                "kind": "function",
                "signature": _format_py_signature(node),
                "line": int(node.lineno),
                "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
            })
        elif isinstance(node, ast.ClassDef):
            exported_names.add(node.name)
            bases = []
            for b in node.bases:
                try:
                    bases.append(ast.unparse(b))
                except Exception:
                    pass
            base_str = f"({', '.join(bases)})" if bases else ""
            symbols.append({
                "name": node.name,
                "kind": "class",
                "signature": f"class {node.name}{base_str}",
                "line": int(node.lineno),
                "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
            })
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append({
                        "name": sub.name,
                        "kind": "method",
                        "parent": node.name,
                        "signature": f"{node.name}.{_format_py_signature(sub)}",
                        "line": int(sub.lineno),
                        "end_line": int(getattr(sub, "end_lineno", sub.lineno) or sub.lineno),
                    })
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    exported_names.add(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            exported_names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.append({
                    "module": alias.name,
                    "names": [],
                    "level": 0,
                    "line": int(node.lineno),
                })
                exported_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            imports.append({
                "module": node.module or "",
                "names": [a.name for a in node.names],
                "level": int(node.level or 0),
                "line": int(node.lineno),
            })
            for a in node.names:
                if a.name != "*":
                    exported_names.add(a.asname or a.name)

    return {
        "lang": "python",
        "symbols": symbols,
        "imports": imports,
        "exported_names": exported_names,
        "syntax_error": syntax_error,
    }


def _parse_js_ts_file(text: str, ext: str) -> Dict[str, Any]:
    symbols: List[Dict[str, Any]] = []
    imports: List[Dict[str, Any]] = []
    exported_names: Set[str] = set()
    lines = text.splitlines()

    fn_pat = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(([^)]{0,80})\)")
    cls_pat = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][A-Za-z0-9_$]*)")
    arrow_pat = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s+)?\(([^)]{0,80})\)\s*=>")
    imp_pat = re.compile(r"""^\s*import\s+.*?\s+from\s+['"]([^'"]+)['"]""")
    req_pat = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")

    for lineno, line in enumerate(lines, start=1):
        m_fn = fn_pat.match(line)
        if m_fn:
            nm, args_s = m_fn.group(1), m_fn.group(2).strip()
            exported_names.add(nm)
            symbols.append({"name": nm, "kind": "function", "signature": f"function {nm}({args_s})", "line": lineno, "end_line": lineno})
            continue
        m_cls = cls_pat.match(line)
        if m_cls:
            nm = m_cls.group(1)
            exported_names.add(nm)
            symbols.append({"name": nm, "kind": "class", "signature": f"class {nm}", "line": lineno, "end_line": lineno})
            continue
        m_arr = arrow_pat.match(line)
        if m_arr:
            nm, args_s = m_arr.group(1), m_arr.group(2).strip()
            exported_names.add(nm)
            symbols.append({"name": nm, "kind": "function", "signature": f"const {nm} = ({args_s}) =>", "line": lineno, "end_line": lineno})
        m_imp = imp_pat.match(line)
        if m_imp:
            imports.append({"module": m_imp.group(1), "names": [], "level": 0, "line": lineno})
        for rm in req_pat.finditer(line):
            imports.append({"module": rm.group(1), "names": [], "level": 0, "line": lineno})

    return {
        "lang": "typescript" if ext in (".ts", ".tsx") else "javascript",
        "symbols": symbols,
        "imports": imports,
        "exported_names": exported_names,
        "syntax_error": None,
    }


_TS_LANG_MAP = {
    ".js": ("javascript", "javascript"),
    ".mjs": ("javascript", "javascript"),
    ".cjs": ("javascript", "javascript"),
    ".jsx": ("tsx", "javascript"),
    ".ts": ("typescript", "typescript"),
    ".tsx": ("tsx", "typescript"),
    ".go": ("go", "go"),
    ".rs": ("rust", "rust"),
    ".java": ("java", "java"),
    ".c": ("c", "c"),
    ".h": ("c", "c"),
    ".cpp": ("cpp", "cpp"),
    ".cc": ("cpp", "cpp"),
    ".hpp": ("cpp", "cpp"),
}
_TS_PARSER_CACHE: Dict[str, Any] = {}


def _get_tree_sitter_parser(ts_lang: str) -> Any:
    with _INDEX_LOCK:
        if ts_lang in _TS_PARSER_CACHE:
            return _TS_PARSER_CACHE[ts_lang]
    try:
        from tree_sitter_language_pack import get_parser  # type: ignore

        parser = get_parser(ts_lang)
    except Exception:
        parser = None
    with _INDEX_LOCK:
        _TS_PARSER_CACHE[ts_lang] = parser
    return parser


def _ts_extract_name(node: Any, src_bytes: bytes) -> str:
    for field_name in ("name", "declarator", "type"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            if child.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
                return src_bytes[child.start_byte : child.end_byte].decode("utf-8", errors="replace")
            nested = child.child_by_field_name("declarator") or child.child_by_field_name("name")
            if nested is not None:
                return src_bytes[nested.start_byte : nested.end_byte].decode("utf-8", errors="replace")
            raw = src_bytes[child.start_byte : child.end_byte].decode("utf-8", errors="replace").strip()
            m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", raw)
            if m:
                return m.group(0)
    for ch in getattr(node, "children", []):
        if ch.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
            return src_bytes[ch.start_byte : ch.end_byte].decode("utf-8", errors="replace")
        if ch.type == "type_spec":
            spec_name = _ts_extract_name(ch, src_bytes)
            if spec_name:
                return spec_name
    return ""


def _find_first_ts_syntax_error(node: Any) -> Optional[Dict[str, Any]]:
    if getattr(node, "type", "") == "ERROR" or getattr(node, "is_missing", False):
        return {
            "line": node.start_point[0] + 1,
            "col": node.start_point[1] + 1,
            "message": f"Syntax error near unexpected token ({node.type})",
        }
    if getattr(node, "has_error", False):
        for ch in getattr(node, "children", []):
            err = _find_first_ts_syntax_error(ch)
            if err:
                return err
    return None


def _parse_tree_sitter_file(text: str, ext: str) -> Optional[Dict[str, Any]]:
    lang_info = _TS_LANG_MAP.get(ext.lower())
    if not lang_info:
        return None
    ts_lang, display_lang = lang_info
    parser = _get_tree_sitter_parser(ts_lang)
    if parser is None:
        return None

    src_bytes = text.encode("utf-8", errors="replace")
    try:
        tree = parser.parse(src_bytes)
    except Exception:
        return None

    lines = text.splitlines()
    symbols: List[Dict[str, Any]] = []
    imports: List[Dict[str, Any]] = []
    exported_names: Set[str] = set()
    syntax_err = _find_first_ts_syntax_error(tree.root_node)

    sym_types = {
        "function_declaration": "function",
        "generator_function_declaration": "function",
        "function_definition": "function",
        "function_item": "function",
        "method_declaration": "method",
        "method_definition": "method",
        "class_declaration": "class",
        "class_specifier": "class",
        "struct_item": "class",
        "impl_item": "class",
        "trait_item": "class",
        "enum_item": "class",
        "interface_declaration": "class",
        "type_alias_declaration": "class",
        "type_declaration": "class",
    }

    def sig_at(line_1: int, fallback: str) -> str:
        if 1 <= line_1 <= len(lines):
            return lines[line_1 - 1].strip()[:120]
        return fallback

    def walk(node: Any, exported: bool = False) -> None:
        ntype = node.type
        if ntype == "export_statement":
            for ch in node.children:
                walk(ch, exported=True)
            return

        if ntype in ("import_statement", "import_declaration", "use_declaration", "preproc_include"):
            raw = src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
            m = re.search(r"""["'<]([^"'>]+)["'>]""", raw)
            mod = m.group(1) if m else raw.strip().rstrip(";")
            if display_lang == "rust" and not m:
                mod = re.sub(r"^\s*(?:pub\s+)?use\s+", "", raw).strip().rstrip(";")
            imports.append({"module": mod, "names": [], "level": 0, "line": node.start_point[0] + 1})
            return

        if ntype == "lexical_declaration":
            for ch in node.children:
                if ch.type == "variable_declarator":
                    name_node = ch.child_by_field_name("name")
                    val_node = ch.child_by_field_name("value")
                    if name_node is not None and val_node is not None and val_node.type in (
                        "arrow_function",
                        "function_expression",
                        "function",
                    ):
                        nm = src_bytes[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="replace")
                        sline = node.start_point[0] + 1
                        eline = node.end_point[0] + 1
                        symbols.append({"name": nm, "kind": "function", "signature": sig_at(sline, nm), "line": sline, "end_line": eline})
                        if exported:
                            exported_names.add(nm)
            return

        if ntype in sym_types:
            kind = sym_types[ntype]
            nm = _ts_extract_name(node, src_bytes)
            if nm:
                sline = node.start_point[0] + 1
                eline = node.end_point[0] + 1
                symbols.append({"name": nm, "kind": kind, "signature": sig_at(sline, nm), "line": sline, "end_line": eline})
                if exported or display_lang in ("go", "rust", "java", "c", "cpp"):
                    exported_names.add(nm)
            if kind == "class":
                body = node.child_by_field_name("body")
                if body is not None:
                    for ch in body.children:
                        walk(ch, exported=exported)
            return

        if ntype in ("program", "source_file", "compilation_unit", "declaration_list", "class_body", "translation_unit"):
            for ch in node.children:
                walk(ch, exported=exported)

    walk(tree.root_node)

    # Also capture CommonJS require("...") in JS/TS files
    if display_lang in ("javascript", "typescript"):
        req_pat = re.compile(r"""require\(\s*["']([^"']+)["']\s*\)""")
        for lineno, line in enumerate(lines, start=1):
            for rm in req_pat.finditer(line):
                imports.append({"module": rm.group(1), "names": [], "level": 0, "line": lineno})

    return {
        "lang": display_lang,
        "symbols": symbols,
        "imports": imports,
        "exported_names": exported_names,
        "syntax_error": syntax_err,
    }


def _parse_single_file(file_path: Path) -> Dict[str, Any]:
    key = str(file_path.resolve())
    try:
        st = file_path.stat()
        mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        size = int(st.st_size)
    except OSError:
        return {"lang": "other", "symbols": [], "imports": [], "exported_names": set(), "syntax_error": None}

    with _INDEX_LOCK:
        cached = _FILE_PARSE_CACHE.get(key)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

    if size > 512_000:
        parsed = {"lang": "large", "symbols": [], "imports": [], "exported_names": set(), "syntax_error": None}
    else:
        ext = file_path.suffix.lower()
        text = file_path.read_text(encoding="utf-8", errors="replace")
        if ext == ".py":
            parsed = _parse_python_file(text)
        elif ext in _TS_LANG_MAP:
            ts_parsed = _parse_tree_sitter_file(text, ext)
            if ts_parsed is not None:
                parsed = ts_parsed
            elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
                parsed = _parse_js_ts_file(text, ext)
            else:
                parsed = {"lang": _TS_LANG_MAP[ext][1], "symbols": [], "imports": [], "exported_names": set(), "syntax_error": None}
        else:
            parsed = {"lang": ext.lstrip("."), "symbols": [], "imports": [], "exported_names": set(), "syntax_error": None}

    with _INDEX_LOCK:
        _FILE_PARSE_CACHE[key] = (mtime_ns, size, parsed)
        if len(_FILE_PARSE_CACHE) > 2000:
            _FILE_PARSE_CACHE.clear()
    return parsed


def _resolve_import_target(rel_src: str, imp: Dict[str, Any], all_rel_paths: Set[str]) -> Optional[str]:
    mod = str(imp.get("module") or "").strip()
    level = int(imp.get("level") or 0)
    if not mod and level == 0:
        return None

    src_dir = Path(rel_src).parent
    if level > 0:
        base = src_dir
        for _ in range(level - 1):
            base = base.parent
        mod_rel = mod.replace(".", "/") if mod else ""
        candidates = [
            (base / f"{mod_rel}.py").as_posix().lstrip("./") if mod_rel else "",
            (base / mod_rel / "__init__.py").as_posix().lstrip("./") if mod_rel else (base / "__init__.py").as_posix().lstrip("./"),
        ]
    elif mod.startswith("."):
        joined = (src_dir / mod).as_posix()
        norm_parts: List[str] = []
        for p in joined.split("/"):
            if p in ("", "."):
                continue
            if p == ".." and norm_parts:
                norm_parts.pop()
            else:
                norm_parts.append(p)
        stem = "/".join(norm_parts)
        candidates = [
            stem,
            f"{stem}.js",
            f"{stem}.ts",
            f"{stem}.tsx",
            f"{stem}.jsx",
            f"{stem}.mjs",
            f"{stem}/index.js",
            f"{stem}/index.ts",
        ]
    else:
        mod_path = mod.replace(".", "/")
        candidates = [
            f"{mod_path}.py",
            f"{mod_path}/__init__.py",
            (src_dir / f"{mod_path}.py").as_posix(),
            (src_dir / mod_path / "__init__.py").as_posix(),
        ]

    for c in candidates:
        clean_c = c.lstrip("./")
        if clean_c in all_rel_paths:
            return clean_c
    return None


def index_workspace(project_dir: Path) -> Dict[str, Any]:
    """Recursively indexes all workspace source files and computes cross-file import centrality."""
    root = Path(project_dir)
    if not root.exists():
        return {"files": {}, "in_degree": {}, "total_files": 0}

    files: Dict[str, Dict[str, Any]] = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        rel_parts = item.relative_to(root).parts
        if _is_ignored_path(rel_parts):
            continue
        if item.suffix.lower() not in _CODE_EXTS:
            continue
        rel = item.relative_to(root).as_posix()
        files[rel] = _parse_single_file(item)

    all_paths = set(files.keys())
    in_degree: Dict[str, int] = {rel: 0 for rel in all_paths}
    for rel, meta in files.items():
        for imp in meta.get("imports") or []:
            tgt = _resolve_import_target(rel, imp, all_paths)
            if tgt and tgt != rel:
                in_degree[tgt] = in_degree.get(tgt, 0) + 1

    return {
        "files": files,
        "in_degree": in_degree,
        "total_files": len(files),
    }


def build_repo_map(project_dir: Path, max_chars: int = 3000) -> str:
    """Builds an import-centrality ranked cross-file AST signature map bounded by `max_chars`."""
    idx = index_workspace(project_dir)
    files = idx["files"]
    in_deg = idx["in_degree"]
    if not files:
        return ""

    ranked = sorted(
        files.keys(),
        key=lambda rel: (-in_deg.get(rel, 0), rel.count("/"), rel),
    )

    chunks: List[str] = []
    used_chars = 0
    omitted_files = 0
    for rel in ranked:
        meta = files[rel]
        deg = in_deg.get(rel, 0)
        header = f"{rel} (imported by {deg}):" if deg > 0 else f"{rel}:"
        lines = [header]
        syms = meta.get("symbols") or []
        if meta.get("syntax_error"):
            lines.append(f"  [!] {meta['syntax_error']}")
        for s in syms[:14]:
            if s.get("kind") == "method":
                continue
            lines.append(f"  {s['signature']} [L{s['line']}-L{s['end_line']}]")
        if len(syms) > 14:
            lines.append(f"  ... (+{len(syms) - 14} more symbols)")
        block = "\n".join(lines)
        if used_chars + len(block) + 2 > max_chars and chunks:
            omitted_files += 1
            continue
        chunks.append(block)
        used_chars += len(block) + 1

    if omitted_files > 0:
        chunks.append(f"... (+{omitted_files} more workspace file(s))")
    return "\n".join(chunks)


def find_symbol_references(
    project_dir: Path,
    symbol: str,
    dir_path: str = ".",
    max_results: int = 60,
) -> Dict[str, Any]:
    """Finds definitions, imports, and all cross-file references for `symbol`."""
    clean_sym = (symbol or "").strip()
    if not clean_sym:
        return {"status": "error", "error": "Symbol name cannot be empty."}

    root = Path(project_dir)
    sub = (root / dir_path).resolve() if dir_path not in (".", "") else root.resolve()
    if not sub.exists():
        return {"status": "error", "error": f"Directory '{dir_path}' does not exist."}

    idx = index_workspace(root)
    def_lookup: Dict[Tuple[str, int], str] = {}
    for rel, meta in idx["files"].items():
        for s in meta.get("symbols") or []:
            if s.get("name") == clean_sym:
                def_lookup[(rel, int(s["line"]))] = str(s.get("kind") or "definition")

    word_re = re.compile(rf"\b{re.escape(clean_sym)}\b")
    matches: List[Dict[str, Any]] = []
    def_count = 0
    ref_count = 0

    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        if sub != root.resolve():
            try:
                item.resolve().relative_to(sub)
            except ValueError:
                continue
        rel_parts = item.relative_to(root).parts
        if _is_ignored_path(rel_parts) or item.suffix.lower() not in _CODE_EXTS:
            continue
        rel = item.relative_to(root).as_posix()
        try:
            lines = item.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        for lineno, raw_line in enumerate(lines, start=1):
            if not word_re.search(raw_line):
                continue
            kind = "definition" if (rel, lineno) in def_lookup else ("import" if re.match(r"^\s*(?:import|from)\b", raw_line) else "reference")
            if kind == "definition":
                def_count += 1
            else:
                ref_count += 1
            matches.append({
                "file": rel,
                "line": lineno,
                "kind": kind,
                "snippet": raw_line.strip()[:160],
            })
            if len(matches) >= max_results:
                return {
                    "status": "success",
                    "symbol": clean_sym,
                    "definition_count": def_count,
                    "reference_count": ref_count,
                    "truncated": True,
                    "matches": matches,
                }

    return {
        "status": "success",
        "symbol": clean_sym,
        "definition_count": def_count,
        "reference_count": ref_count,
        "truncated": False,
        "matches": matches,
    }


def _collect_target_names(node: ast.AST, out: Set[str]) -> None:
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _collect_target_names(elt, out)
    elif isinstance(node, ast.Starred):
        _collect_target_names(node.value, out)


def _find_python_undefined_names(tree: ast.Module) -> List[Dict[str, Any]]:
    """Scope-aware Python AST checker catching likely NameError / missing imports."""
    findings: List[Dict[str, Any]] = []
    seen: Set[Tuple[int, str]] = set()

    def _bound_in_block(stmts: List[ast.stmt]) -> Set[str]:
        bound: Set[str] = set()
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(st.name)
            elif isinstance(st, ast.Import):
                for a in st.names:
                    bound.add(a.asname or a.name.split(".")[0])
            elif isinstance(st, ast.ImportFrom):
                for a in st.names:
                    if a.name != "*":
                        bound.add(a.asname or a.name)
            elif isinstance(st, ast.Assign):
                for t in st.targets:
                    _collect_target_names(t, bound)
            elif isinstance(st, ast.AnnAssign):
                _collect_target_names(st.target, bound)
            elif isinstance(st, ast.AugAssign):
                _collect_target_names(st.target, bound)
            elif isinstance(st, (ast.For, ast.AsyncFor)):
                _collect_target_names(st.target, bound)
                bound.update(_bound_in_block(st.body))
                bound.update(_bound_in_block(st.orelse))
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                for item in st.items:
                    if item.optional_vars is not None:
                        _collect_target_names(item.optional_vars, bound)
                bound.update(_bound_in_block(st.body))
            elif isinstance(st, ast.If):
                bound.update(_bound_in_block(st.body))
                bound.update(_bound_in_block(st.orelse))
            elif isinstance(st, ast.While):
                bound.update(_bound_in_block(st.body))
                bound.update(_bound_in_block(st.orelse))
            elif isinstance(st, ast.Try):
                bound.update(_bound_in_block(st.body))
                bound.update(_bound_in_block(st.orelse))
                bound.update(_bound_in_block(st.finalbody))
                for h in st.handlers:
                    if h.name:
                        bound.add(h.name)
                    bound.update(_bound_in_block(h.body))
            elif isinstance(st, ast.Global) or isinstance(st, ast.Nonlocal):
                bound.update(st.names)
        return bound

    # Skip undefined check completely if `from x import *` is used at module level
    if any(isinstance(s, ast.ImportFrom) and any(a.name == "*" for a in s.names) for s in tree.body):
        return []

    def _visit(node: ast.AST, scopes: List[Set[str]]) -> None:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if not any(node.id in sc for sc in scopes):
                key = (int(node.lineno), node.id)
                if key not in seen:
                    seen.add(key)
                    findings.append({
                        "line": int(node.lineno),
                        "col": int(getattr(node, "col_offset", 0) or 0) + 1,
                        "severity": "error",
                        "code": "UNDEFINED_NAME",
                        "message": f"Name '{node.id}' is not defined or imported.",
                    })
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                _visit(dec, scopes)
            for d_expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                _visit(d_expr, scopes)
            fn_scope: Set[str] = set()
            for a in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                fn_scope.add(a.arg)
            if node.args.vararg:
                fn_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                fn_scope.add(node.args.kwarg.arg)
            fn_scope.update(_bound_in_block(node.body))
            new_scopes = scopes + [fn_scope]
            for st in node.body:
                _visit(st, new_scopes)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _visit(dec, scopes)
            for base in node.bases:
                _visit(base, scopes)
            for kw in node.keywords:
                _visit(kw.value, scopes)
            cls_scope = _bound_in_block(node.body)
            # Inside class methods, enclose module + outer scopes (skip class-only attribute scope except direct class body)
            new_scopes_cls = scopes + [cls_scope]
            for st in node.body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _visit(st, scopes)
                else:
                    _visit(st, new_scopes_cls)
            return

        if isinstance(node, ast.Lambda):
            l_scope: Set[str] = set()
            for a in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                l_scope.add(a.arg)
            if node.args.vararg:
                l_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                l_scope.add(node.args.kwarg.arg)
            _visit(node.body, scopes + [l_scope])
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            c_scope: Set[str] = set()
            for gen in node.generators:
                _visit(gen.iter, scopes + [c_scope])
                _collect_target_names(gen.target, c_scope)
                for cond in gen.ifs:
                    _visit(cond, scopes + [c_scope])
            if isinstance(node, ast.DictComp):
                _visit(node.key, scopes + [c_scope])
                _visit(node.value, scopes + [c_scope])
            else:
                _visit(node.elt, scopes + [c_scope])
            return

        if isinstance(node, ast.NamedExpr):
            _visit(node.value, scopes)
            scopes[-1].add(node.target.id)
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, scopes)

    mod_scope = set(_PYTHON_BUILTINS) | _bound_in_block(tree.body)
    for stmt in tree.body:
        _visit(stmt, [mod_scope])
    return findings


def _check_python_imports(project_dir: Path, rel_file: str, parsed: Dict[str, Any], idx: Dict[str, Any]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    all_files = idx["files"]
    all_paths = set(all_files.keys())
    for imp in parsed.get("imports") or []:
        mod = str(imp.get("module") or "")
        level = int(imp.get("level") or 0)
        lineno = int(imp.get("line") or 1)
        tgt = _resolve_import_target(rel_file, imp, all_paths)
        if tgt:
            tgt_exports = all_files[tgt].get("exported_names") or set()
            for nm in imp.get("names") or []:
                if nm == "*":
                    continue
                if nm not in tgt_exports and not (tgt.endswith("__init__.py") and ((Path(tgt).parent / f"{nm}.py").as_posix() in all_paths)):
                    findings.append({
                        "line": lineno,
                        "col": 1,
                        "severity": "error",
                        "code": "IMPORT_SYMBOL_MISSING",
                        "message": f"'{nm}' is not defined in '{tgt}'.",
                    })
        elif level > 0:
            findings.append({
                "line": lineno,
                "col": 1,
                "severity": "error",
                "code": "BROKEN_LOCAL_IMPORT",
                "message": f"Relative import '{'.' * level}{mod}' does not resolve in workspace.",
            })
        elif mod and not mod.startswith("."):
            top_pkg = mod.split(".")[0]
            # Flag only if no stdlib/installed spec AND looks like an intra-workspace import attempt
            if importlib.util.find_spec(top_pkg) is None and (f"{top_pkg}.py" in all_paths or any(p.startswith(f"{top_pkg}/") for p in all_paths)):
                findings.append({
                    "line": lineno,
                    "col": 1,
                    "severity": "error",
                    "code": "BROKEN_LOCAL_IMPORT",
                    "message": f"Module '{mod}' not found in workspace.",
                })
    return findings


def normalize_ruff_json(raw_json: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        items = json.loads(raw_json or "[]")
    except Exception:
        return out
    for it in items if isinstance(items, list) else []:
        loc = it.get("location") or {}
        out.append({
            "line": int(loc.get("row", 1) or 1),
            "col": int(loc.get("column", 1) or 1),
            "severity": "error" if str(it.get("code", "")).startswith(("E9", "F82")) else "warning",
            "code": str(it.get("code") or "RUFF"),
            "message": str(it.get("message") or ""),
        })
    return out


def normalize_pyright_json(raw_json: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        data = json.loads(raw_json or "{}")
    except Exception:
        return out
    for d in data.get("generalDiagnostics") or []:
        rng = (d.get("range") or {}).get("start") or {}
        out.append({
            "line": int(rng.get("line", 0) or 0) + 1,
            "col": int(rng.get("character", 0) or 0) + 1,
            "severity": str(d.get("severity") or "error"),
            "code": str(d.get("rule") or "pyright"),
            "message": str(d.get("message") or ""),
        })
    return out


def _resolve_python_cli_cmd(tool_name: str) -> Optional[List[str]]:
    """
    Finds an external CLI tool across PATH, virtualenv Scripts, Windows --user Scripts,
    and `python -m <tool_name>` so user-site `pip install` packages work out of the box.
    """
    direct = shutil.which(tool_name)
    if direct:
        return [direct]

    exe_suffix = ".exe" if os.name == "nt" else ""
    candidates: List[Path] = [
        Path(sys.executable).parent / "Scripts" / f"{tool_name}{exe_suffix}",
        Path(sys.executable).parent / f"{tool_name}{exe_suffix}",
    ]
    try:
        import sysconfig
        for scheme in ("nt_user", "posix_user", "nt", "posix_prefix"):
            try:
                sp = sysconfig.get_path("scripts", scheme)
                if sp:
                    candidates.append(Path(sp) / f"{tool_name}{exe_suffix}")
            except Exception:
                pass
    except Exception:
        pass

    for c in candidates:
        if c.exists() and c.is_file():
            return [str(c)]

    if importlib.util.find_spec(tool_name) is not None:
        return [sys.executable, "-m", tool_name]
    return None


def run_diagnostics(
    project_dir: Path,
    rel_file_path: str,
    content: Optional[str] = None,
    use_external: bool = True,
) -> Dict[str, Any]:
    """
    Runs built-in cross-file AST/Node diagnostics plus optional external linters/typecheckers
    (`ruff`, `pyright`, `tsc`, `eslint`) when available.
    """
    root = Path(project_dir)
    target = (root / rel_file_path).resolve()
    rel = rel_file_path.replace("\\", "/").lstrip("./")
    ext = Path(rel).suffix.lower()

    if content is None:
        if not target.exists() or not target.is_file():
            return {"valid": False, "file": rel, "diagnostics": [{"line": 1, "col": 1, "severity": "error", "code": "FILE_MISSING", "message": f"File '{rel}' not found."}]}
        content = target.read_text(encoding="utf-8", errors="replace")

    diagnostics: List[Dict[str, Any]] = []
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    if ext == ".py":
        try:
            tree = ast.parse(content)
            diagnostics.extend(_find_python_undefined_names(tree))
            parsed = _parse_python_file(content)
            idx = index_workspace(root)
            diagnostics.extend(_check_python_imports(root, rel, parsed, idx))
        except SyntaxError as exc:
            diagnostics.append({
                "line": int(exc.lineno or 1),
                "col": int(exc.offset or 1),
                "severity": "error",
                "code": "SYNTAX_ERROR",
                "message": str(exc.msg),
            })

        if use_external and target.exists():
            ruff_cmd = _resolve_python_cli_cmd("ruff")
            if ruff_cmd:
                try:
                    p = subprocess.run(
                        ruff_cmd + ["check", "--output-format", "json", str(target)],
                        capture_output=True, text=True, timeout=8, creationflags=cflags,
                    )
                    diagnostics.extend(normalize_ruff_json(p.stdout))
                except Exception:
                    pass
            pyright_diags: Optional[List[Dict[str, Any]]] = None
            try:
                from backend.core.lsp_client import get_lsp_manager

                pyright_diags = get_lsp_manager().get_diagnostics(root, target, content=content, wait_sec=2.5)
            except Exception:
                pyright_diags = None

            if pyright_diags is not None:
                diagnostics.extend(pyright_diags)
            else:
                pyright_cmd = _resolve_python_cli_cmd("pyright")
                if pyright_cmd:
                    try:
                        p = subprocess.run(
                            pyright_cmd + ["--outputjson", str(target)],
                            cwd=str(root), capture_output=True, text=True, timeout=12, creationflags=cflags,
                        )
                        diagnostics.extend(normalize_pyright_json(p.stdout))
                    except Exception:
                        pass

    elif ext in (".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"):
        # Parse via tree-sitter (with regex fallback) and check relative local JS/TS imports
        parsed_js = _parse_tree_sitter_file(content, ext) or _parse_js_ts_file(content, ext)
        syn = parsed_js.get("syntax_error")
        if isinstance(syn, dict):
            diagnostics.append({
                "line": int(syn.get("line") or 1),
                "col": int(syn.get("col") or 1),
                "severity": "error",
                "code": "SYNTAX_ERROR",
                "message": str(syn.get("message") or "Syntax error"),
            })
        all_paths = set(index_workspace(root)["files"].keys())
        for imp in parsed_js.get("imports") or []:
            mod = str(imp.get("module") or "")
            if mod.startswith(".") and not _resolve_import_target(rel, imp, all_paths):
                diagnostics.append({
                    "line": int(imp.get("line") or 1),
                    "col": 1,
                    "severity": "error",
                    "code": "BROKEN_LOCAL_IMPORT",
                    "message": f"Relative module '{mod}' not found in workspace.",
                })

        lsp_ts_diags: Optional[List[Dict[str, Any]]] = None
        if use_external and target.exists():
            try:
                from backend.core.lsp_client import get_lsp_manager

                lsp_ts_diags = get_lsp_manager().get_diagnostics(root, target, content=content, wait_sec=3.0)
            except Exception:
                lsp_ts_diags = None

        if lsp_ts_diags is not None:
            diagnostics.extend(lsp_ts_diags)
        else:
            if ext in (".js", ".mjs", ".cjs") and shutil.which("node"):
                try:
                    with tempfile.NamedTemporaryFile(suffix=".js", delete=False, mode="w", encoding="utf-8") as tmp:
                        tmp.write(content)
                        tmp_path = tmp.name
                    try:
                        p = subprocess.run(["node", "-c", tmp_path], capture_output=True, text=True, timeout=5)
                        if p.returncode != 0:
                            err_ln = (p.stderr or "JavaScript syntax error").strip().splitlines()[0]
                            diagnostics.append({"line": 1, "col": 1, "severity": "error", "code": "JS_SYNTAX", "message": err_ln})
                    finally:
                        Path(tmp_path).unlink(missing_ok=True)
                except Exception:
                    pass
            if use_external and ext in (".ts", ".tsx") and (root / "tsconfig.json").exists() and shutil.which("tsc"):
                try:
                    p = subprocess.run(["tsc", "--noEmit", "--pretty", "false"], cwd=str(root), capture_output=True, text=True, timeout=8)
                    if p.returncode != 0 and p.stdout:
                        for line in p.stdout.splitlines()[:6]:
                            if line.strip():
                                diagnostics.append({"line": 1, "col": 1, "severity": "error", "code": "TSC", "message": line.strip()[:180]})
                except Exception:
                    pass

    elif ext in _TS_LANG_MAP:
        parsed_ts = _parse_tree_sitter_file(content, ext)
        if parsed_ts and isinstance(parsed_ts.get("syntax_error"), dict):
            syn = parsed_ts["syntax_error"]
            diagnostics.append({
                "line": int(syn.get("line") or 1),
                "col": int(syn.get("col") or 1),
                "severity": "error",
                "code": "SYNTAX_ERROR",
                "message": str(syn.get("message") or "Syntax error"),
            })

    # Deduplicate by (line, code, message) & sort cleanly
    deduped: List[Dict[str, Any]] = []
    seen_k: Set[Tuple[int, str, str]] = set()
    for d in sorted(diagnostics, key=lambda x: (int(x.get("line", 1)), str(x.get("code", "")))):
        k = (int(d.get("line", 1)), str(d.get("code", "")), str(d.get("message", "")))
        if k not in seen_k:
            seen_k.add(k)
            deduped.append(d)

    has_err = any(d.get("severity") == "error" for d in deduped)
    formatted = [f"L{d['line']} [{d['code']}]: {d['message']}" for d in deduped[:8]]
    return {
        "valid": not has_err,
        "file": rel,
        "error_count": sum(1 for d in deduped if d.get("severity") == "error"),
        "warning_count": sum(1 for d in deduped if d.get("severity") != "error"),
        "diagnostics": deduped[:12],
        "summary": "; ".join(formatted) if formatted else "No diagnostics.",
    }

"""AST-chunked hybrid semantic code index for agentic code navigation.

Chunks source files by semantic AST boundaries (classes, functions, methods) using
multi-language parsers (Python ``ast`` and ``tree-sitter``) with sliding-window fallback
for documentation or unchunked files. Ranks chunks via identifier-aware BM25 + symbol
boosting, with optional dense embedding re-ranking when enabled.
"""

from __future__ import annotations

import ast
import logging
import math
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("semantic_code_index")

_IGNORE_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "target",
    ".idea",
    ".vscode",
    "coverage",
    ".turbo",
}

_EXT_LANGUAGE_MAP = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".sql": "sql",
    ".sh": "bash",
    ".ps1": "powershell",
    ".md": "markdown",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".html": "html",
    ".css": "css",
}

_TREE_SITTER_LANG_FOR_EXT = {
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "tsx",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
}

_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "in",
        "on",
        "at",
        "to",
        "for",
        "of",
        "with",
        "by",
        "from",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "as",
        "into",
        "how",
        "where",
        "what",
        "which",
        "when",
        "who",
        "why",
        "does",
        "do",
        "can",
        "could",
        "would",
        "should",
    }
)

_IDENT_SPLIT_RE = re.compile(r"[A-Za-z0-9_]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def tokenize_code_text(text: str) -> List[str]:
    """Tokenize code and natural language queries into identifier sub-tokens.

    Splits snake_case (`verify_jwt_token`) and camelCase (`verifyJwtToken`) into both
    the normalized full token and constituent subwords so natural-language queries
    reliably match symbol names.
    """
    tokens: List[str] = []
    for raw in _IDENT_SPLIT_RE.findall(text or ""):
        low = raw.lower()
        if len(low) >= 2 and low not in _STOPWORDS:
            tokens.append(low)
        # Split underscores first, then camelCase boundaries inside each part.
        for under_part in raw.split("_"):
            if not under_part:
                continue
            camel_parts = _CAMEL_BOUNDARY_RE.split(under_part)
            for part in camel_parts:
                p = part.lower()
                if len(p) >= 2 and p != low and p not in _STOPWORDS:
                    tokens.append(p)
    return tokens


@dataclass
class CodeChunk:
    chunk_id: str
    file: str
    symbol: str
    kind: str
    language: str
    start_line: int
    end_line: int
    signature: str
    text: str
    tokens: List[str] = field(default_factory=list)
    symbol_tokens: set[str] = field(default_factory=set)
    tf: Counter = field(default_factory=Counter)


def _slice_lines(lines: List[str], start_line: int, end_line: int, max_lines: int = 55, max_chars: int = 1800) -> str:
    s = max(0, start_line - 1)
    e = min(len(lines), end_line, s + max_lines)
    joined = "\n".join(lines[s:e])
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "\n... [truncated]"
    return joined


def _extract_python_chunks(rel_path: str, source: str, lines: List[str]) -> List[CodeChunk]:
    chunks: List[CodeChunk] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    def add_chunk(symbol: str, kind: str, sline: int, eline: int, doc: Optional[str]) -> None:
        sig = lines[sline - 1].strip() if 1 <= sline <= len(lines) else symbol
        snippet = _slice_lines(lines, sline, eline)
        if doc and doc not in snippet:
            snippet = f"{sig}\n\"\"\"{doc.strip()[:300]}\"\"\"\n{snippet}"
        combined = f"{rel_path}\n{symbol}\n{snippet}"
        toks = tokenize_code_text(combined)
        chunks.append(
            CodeChunk(
                chunk_id=f"{rel_path}:{symbol}:{sline}",
                file=rel_path,
                symbol=symbol,
                kind=kind,
                language="python",
                start_line=sline,
                end_line=eline,
                signature=sig,
                text=snippet,
                tokens=toks,
                symbol_tokens=set(tokenize_code_text(symbol)),
                tf=Counter(toks),
            )
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add_chunk(
                node.name,
                "function",
                node.lineno,
                getattr(node, "end_lineno", node.lineno),
                ast.get_docstring(node),
            )
        elif isinstance(node, ast.ClassDef):
            add_chunk(
                node.name,
                "class",
                node.lineno,
                getattr(node, "end_lineno", node.lineno),
                ast.get_docstring(node),
            )
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add_chunk(
                        f"{node.name}.{child.name}",
                        "method",
                        child.lineno,
                        getattr(child, "end_lineno", child.lineno),
                        ast.get_docstring(child),
                    )
    return chunks


_TS_PARSERS: Dict[str, Any] = {}
_TS_LOCK = threading.Lock()


def _get_ts_parser(ts_lang: str) -> Any:
    with _TS_LOCK:
        if ts_lang in _TS_PARSERS:
            return _TS_PARSERS[ts_lang]
        try:
            from tree_sitter_language_pack import get_parser  # type: ignore

            parser = get_parser(ts_lang)
        except Exception:
            parser = None
        _TS_PARSERS[ts_lang] = parser
        return parser


def _ts_node_name(node: Any, source_bytes: bytes) -> str:
    for field_name in ("name", "declarator", "type"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            if child.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
                return source_bytes[child.start_byte : child.end_byte].decode("utf-8", errors="replace")
            nested = child.child_by_field_name("declarator") or child.child_by_field_name("name")
            if nested is not None:
                return source_bytes[nested.start_byte : nested.end_byte].decode("utf-8", errors="replace")
            raw = source_bytes[child.start_byte : child.end_byte].decode("utf-8", errors="replace")
            ident = re.match(r"[A-Za-z_][A-Za-z0-9_]*", raw.strip())
            if ident:
                return ident.group(0)
    for ch in getattr(node, "children", []):
        if ch.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
            return source_bytes[ch.start_byte : ch.end_byte].decode("utf-8", errors="replace")
        if ch.type == "type_spec":
            spec_name = _ts_node_name(ch, source_bytes)
            if spec_name:
                return spec_name
    return ""


_TS_INTERESTING_KINDS = {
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


def _extract_tree_sitter_chunks(rel_path: str, ts_lang: str, display_lang: str, source: str, lines: List[str]) -> List[CodeChunk]:
    parser = _get_ts_parser(ts_lang)
    if parser is None:
        return []
    source_bytes = source.encode("utf-8", errors="replace")
    try:
        tree = parser.parse(source_bytes)
    except Exception:
        return []

    chunks: List[CodeChunk] = []

    def add_ts_chunk(symbol: str, kind: str, sline: int, eline: int) -> None:
        sig = lines[sline - 1].strip() if 1 <= sline <= len(lines) else symbol
        snippet = _slice_lines(lines, sline, eline)
        combined = f"{rel_path}\n{symbol}\n{snippet}"
        toks = tokenize_code_text(combined)
        chunks.append(
            CodeChunk(
                chunk_id=f"{rel_path}:{symbol}:{sline}",
                file=rel_path,
                symbol=symbol,
                kind=kind,
                language=display_lang,
                start_line=sline,
                end_line=eline,
                signature=sig,
                text=snippet,
                tokens=toks,
                symbol_tokens=set(tokenize_code_text(symbol)),
                tf=Counter(toks),
            )
        )

    def walk(node: Any, owner: str = "") -> None:
        ntype = node.type
        if ntype == "export_statement":
            for ch in node.children:
                walk(ch, owner=owner)
            return

        if ntype == "lexical_declaration":
            # Detect `const foo = (...) => ...` or `const Foo = function ...`
            for ch in node.children:
                if ch.type == "variable_declarator":
                    name_node = ch.child_by_field_name("name")
                    val_node = ch.child_by_field_name("value")
                    if name_node is not None and val_node is not None and val_node.type in (
                        "arrow_function",
                        "function_expression",
                        "function",
                    ):
                        name = source_bytes[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="replace")
                        add_ts_chunk(
                            f"{owner}.{name}" if owner else name,
                            "function",
                            node.start_point[0] + 1,
                            node.end_point[0] + 1,
                        )
            return

        if ntype in _TS_INTERESTING_KINDS:
            kind = _TS_INTERESTING_KINDS[ntype]
            name = _ts_node_name(node, source_bytes) or f"{kind}@{node.start_point[0] + 1}"
            full_name = f"{owner}.{name}" if owner and kind == "method" else name
            add_ts_chunk(
                full_name,
                kind,
                node.start_point[0] + 1,
                node.end_point[0] + 1,
            )
            if kind == "class":
                body = node.child_by_field_name("body")
                if body is not None:
                    for ch in body.children:
                        walk(ch, owner=name)
            return

        # Recurse shallowly into container blocks / impl blocks / namespaces
        if ntype in ("program", "source_file", "compilation_unit", "declaration_list", "class_body", "translation_unit"):
            for ch in node.children:
                walk(ch, owner=owner)

    walk(tree.root_node)
    return chunks


def _extract_window_chunks(rel_path: str, language: str, lines: List[str], window: int = 45, overlap: int = 8) -> List[CodeChunk]:
    if not lines:
        return []
    chunks: List[CodeChunk] = []
    step = max(1, window - overlap)
    total = len(lines)
    idx = 0
    while idx < total:
        sline = idx + 1
        eline = min(total, idx + window)
        snippet = _slice_lines(lines, sline, eline, max_lines=window)
        if snippet.strip():
            sym = f"{Path(rel_path).name}#L{sline}-L{eline}"
            combined = f"{rel_path}\n{snippet}"
            toks = tokenize_code_text(combined)
            chunks.append(
                CodeChunk(
                    chunk_id=f"{rel_path}:L{sline}",
                    file=rel_path,
                    symbol=sym,
                    kind="window",
                    language=language,
                    start_line=sline,
                    end_line=eline,
                    signature=lines[idx].strip()[:120],
                    text=snippet,
                    tokens=toks,
                    symbol_tokens=set(tokenize_code_text(Path(rel_path).stem)),
                    tf=Counter(toks),
                )
            )
        if eline >= total:
            break
        idx += step
    return chunks


def chunk_source_file(file_path: Path, rel_path: str) -> List[CodeChunk]:
    """Parse a single file into AST-aligned code chunks with window fallback."""
    ext = file_path.suffix.lower()
    language = _EXT_LANGUAGE_MAP.get(ext, "text")
    try:
        if file_path.stat().st_size > 256_000:
            return []
        source = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    lines = source.splitlines()
    if not lines:
        return []

    chunks: List[CodeChunk] = []
    if ext == ".py":
        chunks = _extract_python_chunks(rel_path, source, lines)
    elif ext in _TREE_SITTER_LANG_FOR_EXT:
        chunks = _extract_tree_sitter_chunks(
            rel_path,
            _TREE_SITTER_LANG_FOR_EXT[ext],
            language,
            source,
            lines,
        )

    if not chunks:
        chunks = _extract_window_chunks(rel_path, language, lines)
    else:
        # Also include module-level header chunk when top-level imports/constants exist before first symbol
        first_sym_line = min(c.start_line for c in chunks)
        if first_sym_line > 5:
            header_end = min(first_sym_line - 1, 35)
            snippet = _slice_lines(lines, 1, header_end, max_lines=35)
            if snippet.strip():
                sym = f"{Path(rel_path).name}#module"
                toks = tokenize_code_text(f"{rel_path}\n{snippet}")
                chunks.insert(
                    0,
                    CodeChunk(
                        chunk_id=f"{rel_path}:module:1",
                        file=rel_path,
                        symbol=sym,
                        kind="module",
                        language=language,
                        start_line=1,
                        end_line=header_end,
                        signature=lines[0].strip()[:120],
                        text=snippet,
                        tokens=toks,
                        symbol_tokens=set(tokenize_code_text(Path(rel_path).stem)),
                        tf=Counter(toks),
                    ),
                )
    return chunks


class SemanticCodeIndex:
    """Incremental AST-chunked BM25 + optional dense semantic index for a workspace."""

    def __init__(self, workspace_root: Path):
        self.workspace_root = Path(workspace_root).resolve()
        self._lock = threading.RLock()
        self._file_cache: Dict[str, Tuple[int, int, List[CodeChunk]]] = {}
        self._chunks: List[CodeChunk] = []
        self._df: Counter = Counter()
        self._avg_len: float = 1.0
        self._last_build_ms: float = 0.0
        self._embedder: Any = None
        self._chunk_embeddings: Optional[Any] = None

    def _iter_indexable_files(self) -> List[Path]:
        files: List[Path] = []
        if not self.workspace_root.exists():
            return files
        stack = [self.workspace_root]
        while stack:
            cur = stack.pop()
            try:
                entries = sorted(cur.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if entry.is_dir():
                    if name in _IGNORE_DIRS or name.startswith("."):
                        continue
                    stack.append(entry)
                elif entry.is_file():
                    if entry.suffix.lower() in _EXT_LANGUAGE_MAP:
                        files.append(entry)
        return files

    def build_or_refresh(self, force: bool = False) -> Dict[str, Any]:
        t0 = time.perf_counter()
        with self._lock:
            disk_files = self._iter_indexable_files()
            seen_rel: set[str] = set()
            changed = force

            for fpath in disk_files:
                try:
                    rel = fpath.relative_to(self.workspace_root).as_posix()
                    st = fpath.stat()
                except OSError:
                    continue
                seen_rel.add(rel)
                cached = self._file_cache.get(rel)
                if not force and cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    continue
                chunks = chunk_source_file(fpath, rel)
                self._file_cache[rel] = (st.st_mtime_ns, st.st_size, chunks)
                changed = True

            removed = [k for k in list(self._file_cache.keys()) if k not in seen_rel]
            for k in removed:
                del self._file_cache[k]
                changed = True

            if changed or not self._chunks:
                all_chunks: List[CodeChunk] = []
                df: Counter = Counter()
                total_len = 0
                for _, _, fchunks in self._file_cache.values():
                    for ch in fchunks:
                        all_chunks.append(ch)
                        total_len += len(ch.tokens)
                        for tok in ch.tf.keys():
                            df[tok] += 1
                self._chunks = all_chunks
                self._df = df
                self._avg_len = (total_len / len(all_chunks)) if all_chunks else 1.0
                self._chunk_embeddings = None
                self._last_build_ms = round((time.perf_counter() - t0) * 1000, 2)

            return {
                "files": len(self._file_cache),
                "chunks": len(self._chunks),
                "rebuilt": changed,
                "elapsed_ms": self._last_build_ms,
            }

    def _score_bm25(self, query_tokens: List[str], chunk: CodeChunk, total_docs: int) -> float:
        if not query_tokens or not chunk.tokens:
            return 0.0
        k1 = 1.5
        b = 0.75
        dl = len(chunk.tokens)
        norm = 1.0 - b + b * (dl / max(1.0, self._avg_len))
        score = 0.0
        seen = set()
        for tok in query_tokens:
            if tok in seen:
                continue
            seen.add(tok)
            tf = chunk.tf.get(tok, 0)
            if tf <= 0:
                continue
            df = self._df.get(tok, 0)
            idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            score += idf * ((tf * (k1 + 1.0)) / (tf + k1 * norm))
        return score

    def _maybe_get_embedder(self) -> Any:
        if self._embedder is not None:
            return self._embedder
        try:
            from backend.core.memory_pilot import _load_local_st_model

            shared = _load_local_st_model()
            if shared is not None:
                self._embedder = shared
                return self._embedder
        except Exception:
            pass
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore

            self._embedder = SentenceTransformer("all-MiniLM-L6-v2")
            return self._embedder
        except Exception:
            return None

    def search(
        self,
        query: str,
        top_k: int = 8,
        language: Optional[str] = None,
        path_prefix: Optional[str] = None,
        use_embeddings: bool = False,
    ) -> List[Dict[str, Any]]:
        self.build_or_refresh()
        query_str = (query or "").strip()
        if not query_str:
            return []

        q_tokens = tokenize_code_text(query_str)
        q_raw_lower = query_str.lower()
        norm_prefix = (path_prefix or "").replace("\\", "/").lstrip("./")

        with self._lock:
            candidates = self._chunks
            if language:
                lang_low = language.strip().lower()
                candidates = [c for c in candidates if c.language == lang_low]
            if norm_prefix:
                candidates = [c for c in candidates if c.file.startswith(norm_prefix)]

            total_docs = max(1, len(self._chunks))
            scored: List[Tuple[float, CodeChunk]] = []

            for ch in candidates:
                bm25 = self._score_bm25(q_tokens, ch, total_docs)
                sym_low = ch.symbol.lower()
                file_low = ch.file.lower()

                boost = 0.0
                if q_raw_lower in sym_low:
                    boost += 4.0
                if sym_low and sym_low in q_raw_lower:
                    boost += 2.5
                if q_tokens:
                    sym_overlap = len(set(q_tokens) & ch.symbol_tokens)
                    if sym_overlap:
                        boost += 1.8 * sym_overlap
                    file_tokens = set(tokenize_code_text(file_low))
                    file_overlap = len(set(q_tokens) & file_tokens)
                    if file_overlap:
                        boost += 0.9 * file_overlap

                total_score = bm25 + boost
                if total_score > 0.0:
                    scored.append((total_score, ch))

            # Optional neural dense similarity boost via isolated embedding worker (with in-process fallback)
            if use_embeddings and candidates:
                try:
                    top_pool = [ch for _, ch in sorted(scored, key=lambda x: x[0], reverse=True)[: max(30, top_k * 4)]] or candidates[:40]
                    texts = [f"{c.file} {c.symbol} {c.signature}\n{c.text[:600]}" for c in top_pool]
                    q_vec = None
                    c_vecs = None
                    try:
                        from backend.core.embedding_worker import get_embedding_worker

                        encoded = get_embedding_worker().encode([query_str] + texts, normalize=True)
                        if encoded and len(encoded) == 1 + len(texts):
                            q_vec = encoded[0]
                            c_vecs = encoded[1:]
                    except Exception:
                        encoded = None

                    if q_vec is None or c_vecs is None:
                        embedder = self._maybe_get_embedder()
                        if embedder is not None:
                            q_vec = embedder.encode([query_str], normalize_embeddings=True)[0].tolist()
                            c_vecs = [v.tolist() for v in embedder.encode(texts, normalize_embeddings=True)]

                    if q_vec is not None and c_vecs is not None:
                        reranked: List[Tuple[float, CodeChunk]] = []
                        score_map = {id(ch): sc for sc, ch in scored}
                        for ch, cv in zip(top_pool, c_vecs):
                            sim = sum(float(a) * float(b) for a, b in zip(cv, q_vec))
                            reranked.append((score_map.get(id(ch), 0.0) + sim * 3.0, ch))
                        scored = reranked
                except Exception as exc:
                    logger.debug("Optional dense embedding rerank skipped: %s", exc)

            scored.sort(key=lambda item: item[0], reverse=True)
            results: List[Dict[str, Any]] = []
            for score, ch in scored[: max(1, min(int(top_k), 30))]:
                results.append(
                    {
                        "file": ch.file,
                        "symbol": ch.symbol,
                        "kind": ch.kind,
                        "language": ch.language,
                        "start_line": ch.start_line,
                        "end_line": ch.end_line,
                        "score": round(score, 3),
                        "signature": ch.signature,
                        "snippet": ch.text,
                    }
                )
            return results


_INDEX_REGISTRY: Dict[str, SemanticCodeIndex] = {}
_REGISTRY_LOCK = threading.Lock()


def get_semantic_code_index(workspace_root: Path) -> SemanticCodeIndex:
    key = str(Path(workspace_root).resolve())
    with _REGISTRY_LOCK:
        idx = _INDEX_REGISTRY.get(key)
        if idx is None:
            idx = SemanticCodeIndex(Path(key))
            _INDEX_REGISTRY[key] = idx
        return idx


def semantic_code_search(
    project_dir: Path,
    query: str,
    top_k: int = 8,
    language: Optional[str] = None,
    path_prefix: Optional[str] = None,
    use_embeddings: bool = False,
) -> Dict[str, Any]:
    """Run AST-chunked semantic code search on ``project_dir``."""
    t0 = time.perf_counter()
    index = get_semantic_code_index(project_dir)
    stats = index.build_or_refresh()
    hits = index.search(
        query=query,
        top_k=top_k,
        language=language,
        path_prefix=path_prefix,
        use_embeddings=use_embeddings,
    )
    return {
        "query": query,
        "hits": hits,
        "total_hits": len(hits),
        "index_stats": stats,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }

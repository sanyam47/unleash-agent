"""
Static Prefix + Double-Tag Two-Tier ToolRAG for Unleash-Agent.

Prevents context bloat across 1.5B-14B+ models by keeping a fixed static prefix
(preserving Ollama's KV prefix cache) and appending only the top retrieved
task-specific tools via:
  - Tier 1: In-memory LRU hot bundle cache keyed by (domain, action) tags (<1ms)
  - Tier 2: Semantic ToolRAG using local Ollama embeddings (nomic-embed-text)
            with schema-hash disk cache and fast tag+lexical fallback.
"""

import hashlib
import json
import math
import os
import re
import threading
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_CACHE_PATH = Path(BASE_DIR if "BASE_DIR" in globals() else Path(__file__).resolve().parent.parent.parent) / "backend" / "data" / "tool_embeddings_cache.json"
_INTENT_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "intent_embeddings_cache.json"
_PROMPT_CACHE_PATH = Path(__file__).resolve().parent.parent / "data" / "prompt_embeddings_cache.json"
_LOCK = threading.Lock()
_TIER1_BUNDLE_CACHE: "OrderedDict[Tuple[Any, ...], List[str]]" = OrderedDict()
_PROMPT_VEC_CACHE: "OrderedDict[str, List[float]]" = OrderedDict()
_PROMPT_CACHE_LOADED = False
_MAX_TIER1_ENTRIES = 64
_MAX_PROMPT_VEC_ENTRIES = 512
_EMBED_INDEX_MEM: Dict[str, Any] = {"schema_hash": None, "vectors": {}}
_INTENT_INDEX_MEM: Dict[str, Dict[str, List[float]]] = {}

CORE_OS_HOT_TOOLS: Tuple[str, ...] = (
    "launch_application",
    "open_browser_url",
    "system_control",
    "analyze_screen_vision",
)

CORE_CODING_HOT_TOOLS: Tuple[str, ...] = (
    "read_file",
    "edit_file",
    "write_project_file",
    "run_command",
)

_DOMAIN_SIGNALS: Dict[str, Tuple[str, ...]] = {
    "comms": ("whatsapp", "email", "mail", "message", "inbox", "reply", "send", "chat", "contact"),
    "browser": ("browser", "url", "website", "web", "page", "http", "youtube", "search", "playwright", "tab"),
    "os_gui": ("window", "desktop", "click", "type", "hotkey", "keyboard", "mouse", "gui", "button", "screen", "camera", "photo", "ui", "scroll"),
    "coding": ("file", "code", "project", "edit", "write", "read", "script", "syntax", "test", "dir", "folder", "git", "command", "shell"),
    "system": ("telemetry", "ram", "cpu", "gpu", "battery", "thermal", "volume", "mute", "lock", "process", "daemon", "task", "notification", "media"),
    "memory": ("remember", "recall", "forget", "memory", "fact", "habit", "graph", "hop", "consolidat"),
}

_ACTION_SIGNALS: Dict[str, Tuple[str, ...]] = {
    "read": ("read", "get", "list", "check", "inspect", "find", "search", "fetch", "analyze", "capture", "recall", "cursor", "telemetry"),
    "launch": ("launch", "open", "start", "focus", "activate", "switch"),
    "navigate": ("navigate", "url", "scroll", "back", "web"),
    "interact": ("click", "type", "press", "hotkey", "move", "gui", "pause", "play"),
    "send": ("send", "message", "whatsapp", "email", "notify", "speak", "reply"),
    "edit": ("write", "edit", "delete", "create", "remember", "forget", "configure", "set"),
}


def infer_double_tags(text: str) -> Tuple[Set[str], Set[str]]:
    """Dynamically infers (domain_tags, action_tags) from a tool description or user query."""
    low = (text or "").lower()
    tokens = set(re.findall(r"[a-z0-9_]+", low))
    domains: Set[str] = set()
    actions: Set[str] = set()

    for dom, kws in _DOMAIN_SIGNALS.items():
        if any((kw in tokens) or (len(kw) >= 4 and kw in low) for kw in kws):
            domains.add(dom)
    for act, kws in _ACTION_SIGNALS.items():
        if any((kw in tokens) or (len(kw) >= 4 and kw in low) for kw in kws):
            actions.add(act)

    if not domains:
        domains.add("general")
    if not actions:
        actions.add("read")
    return domains, actions


def tag_tool_schema(schema: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    """Returns double tags (domains, actions) for any native or MCP tool schema."""
    name = str(schema.get("name") or "")
    desc = str(schema.get("description") or "")
    params = " ".join(str(k) for k in (schema.get("parameters") or {}).keys())
    return infer_double_tags(f"{name.replace('_', ' ')} {desc} {params}")


def _compute_schema_hash(schemas: Sequence[Dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for s in sorted(schemas, key=lambda x: str(x.get("name") or "")):
        h.update(str(s.get("name") or "").encode("utf-8", errors="ignore"))
        h.update(b":")
        h.update(str(s.get("description") or "")[:160].encode("utf-8", errors="ignore"))
        h.update(b"\n")
    return h.hexdigest()[:16]


def _ollama_embed_batch(texts: Sequence[str], timeout: float = 4.0) -> Optional[List[List[float]]]:
    """Batch-embeds texts in 1 HTTP call via Ollama /api/embed (falls back cleanly if offline)."""
    if not texts or os.environ.get("UNLEASH_TOOL_RAG_EMBED", "1").strip().lower() in ("0", "false", "no"):
        return None
    try:
        from backend.core.paths import get_ollama_base_url
        embed_model = (os.environ.get("UNLEASH_EMBED_MODEL") or "nomic-embed-text:latest").strip()
        payload = json.dumps({"model": embed_model, "input": [t[:600] for t in texts]}).encode("utf-8")
        req = urllib.request.Request(
            f"{get_ollama_base_url()}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        vecs = data.get("embeddings")
        if isinstance(vecs, list) and len(vecs) == len(texts):
            return [[float(v) for v in row] for row in vecs]
    except Exception:
        pass
    return None


def _ollama_embed(text: str, timeout: float = 2.0) -> Optional[List[float]]:
    """Fetches a single embedding vector via batch /api/embed."""
    res = _ollama_embed_batch([text], timeout=timeout)
    return res[0] if res else None


def _local_worker_embed_batch(texts: Sequence[str]) -> Optional[List[List[float]]]:
    """Offline fallback embedding via isolated SentenceTransformer worker (all-MiniLM-L6-v2)."""
    if not texts or os.environ.get("UNLEASH_TOOL_RAG_EMBED", "1").strip().lower() in ("0", "false", "no"):
        return None
    try:
        from backend.core.embedding_worker import get_embedding_worker
        vecs = get_embedding_worker().encode([t[:600] for t in texts], model="all-MiniLM-L6-v2", normalize=True)
        if isinstance(vecs, list) and len(vecs) == len(texts):
            return [[float(v) for v in row] for row in vecs]
    except Exception:
        pass
    return None


def _embed_batch_resilient(texts: Sequence[str], timeout: float = 4.0) -> Tuple[Optional[List[List[float]]], str]:
    """Embeds via Ollama first, falling back seamlessly to local SentenceTransformer worker when offline."""
    vecs = _ollama_embed_batch(texts, timeout=timeout)
    if vecs:
        return vecs, "ollama"
    local_vecs = _local_worker_embed_batch(texts)
    if local_vecs:
        if os.environ.get("UNLEASH_TOOL_RAG_EMBED", "1").strip().lower() not in ("0", "false", "no"):
            from backend.core.runtime_diagnostics import record_diagnostic
            record_diagnostic(
                "Tool RAG Embeddings",
                "fallback",
                "Ollama embeddings unreachable.",
                fallback="Using offline local MiniLM embedding worker.",
                fix_hint="ollama serve",
            )
        return local_vecs, "minilm"
    if texts and os.environ.get("UNLEASH_TOOL_RAG_EMBED", "1").strip().lower() not in ("0", "false", "no"):
        from backend.core.runtime_diagnostics import record_diagnostic
        record_diagnostic(
            "Tool RAG Embeddings",
            "fallback",
            "Ollama and local MiniLM embedding worker unavailable.",
            fallback="Using lexical/tag tool ranking.",
            fix_hint="ollama serve",
        )
    return None, ""


try:
    import numpy as _np
except Exception:
    _np = None


def _cosine_sim(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    if _np is not None:
        va = _np.asarray(a, dtype=_np.float32)
        vb = _np.asarray(b, dtype=_np.float32)
        na = float(_np.linalg.norm(va))
        nb = float(_np.linalg.norm(vb))
        return float(_np.dot(va, vb) / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0


def _ensure_tool_vectors(schemas: Sequence[Dict[str, Any]], schema_hash: str) -> Dict[str, List[float]]:
    """Loads or builds persisted tool schema embeddings invalidated automatically by schema_hash."""
    with _LOCK:
        if _EMBED_INDEX_MEM.get("schema_hash") == schema_hash and _EMBED_INDEX_MEM.get("vectors"):
            return _EMBED_INDEX_MEM["vectors"]

        if _CACHE_PATH.exists():
            try:
                disk = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
                if disk.get("schema_hash") == schema_hash and isinstance(disk.get("vectors"), dict):
                    _EMBED_INDEX_MEM["schema_hash"] = schema_hash
                    _EMBED_INDEX_MEM["vectors"] = disk["vectors"]
                    return _EMBED_INDEX_MEM["vectors"]
            except Exception:
                pass

    vectors: Dict[str, List[float]] = {}
    names: List[str] = []
    texts: List[str] = []
    for s in schemas:
        name = str(s.get("name") or "")
        if not name:
            continue
        doms, acts = tag_tool_schema(s)
        names.append(name)
        texts.append(f"{name.replace('_', ' ')}: {s.get('description', '')} [domain: {' '.join(sorted(doms))}] [action: {' '.join(sorted(acts))}]")

    batch_vecs = _ollama_embed_batch(texts, timeout=4.0)
    if batch_vecs and len(batch_vecs) == len(names):
        vectors = {n: v for n, v in zip(names, batch_vecs) if v}

    if len(vectors) == len(schemas) and vectors:
        with _LOCK:
            _EMBED_INDEX_MEM["schema_hash"] = schema_hash
            _EMBED_INDEX_MEM["vectors"] = vectors
            try:
                _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                _CACHE_PATH.write_text(
                    json.dumps({"schema_hash": schema_hash, "vectors": vectors}),
                    encoding="utf-8",
                )
            except Exception:
                pass
    return vectors


def retrieve_tools_two_tier(
    query: str,
    candidate_schemas: Sequence[Dict[str, Any]],
    hot_tool_names: Sequence[str] = CORE_OS_HOT_TOOLS,
    top_k: int = 5,
    bypass_tier1: bool = False,
) -> Dict[str, Any]:
    """
    Retrieves hot core tools (static prefix) + top-k task-specific tools (appended).

    Returns:
        {
            "hot_schemas": [...],         # Fixed order static prefix
            "retrieved_schemas": [...],   # Top-k appended tools
            "all_schemas": [...],
            "cache_tier": "tier1_bundle" | "tier2_semantic" | "tier2_lexical",
            "tags": {"domains": [...], "actions": [...]},
        }
    """
    by_name = {str(s.get("name")): s for s in candidate_schemas if s.get("name")}
    hot_set = [name for name in hot_tool_names if name in by_name]
    hot_schemas = [by_name[n] for n in hot_set]
    hot_name_set = set(hot_set)

    q_domains, q_actions = infer_double_tags(query)
    schema_hash = _compute_schema_hash(candidate_schemas)
    tier1_key = (
        tuple(sorted(hot_set)),
        tuple(sorted(q_domains)),
        tuple(sorted(q_actions)),
        schema_hash,
    )

    # Tier 1: Hot Bundle Cache lookup
    if not bypass_tier1:
        with _LOCK:
            cached_names = _TIER1_BUNDLE_CACHE.get(tier1_key)
            if cached_names is not None:
                _TIER1_BUNDLE_CACHE.move_to_end(tier1_key)
                retrieved = [by_name[n] for n in cached_names if n in by_name and n not in hot_name_set]
                return {
                    "hot_schemas": hot_schemas,
                    "retrieved_schemas": retrieved[:top_k],
                    "all_schemas": hot_schemas + retrieved[:top_k],
                    "cache_tier": "tier1_bundle",
                    "tags": {"domains": sorted(q_domains), "actions": sorted(q_actions)},
                }

    # Tier 2: Semantic Embedding + Double-Tag scoring (with <1ms lexical fallback)
    q_tokens = set(re.findall(r"[a-z0-9]+", (query or "").lower()))
    q_vec = _ollama_embed(query, timeout=1.5)
    tool_vecs = _ensure_tool_vectors(candidate_schemas, schema_hash) if q_vec is not None else {}
    used_semantic = bool(q_vec is not None and tool_vecs)

    scored: List[Tuple[float, str]] = []
    for name, schema in by_name.items():
        if name in hot_name_set:
            continue
        t_domains, t_actions = tag_tool_schema(schema)
        dom_overlap = len(q_domains & t_domains)
        act_overlap = len(q_actions & t_actions)
        tag_score = (0.28 * dom_overlap) + (0.14 * act_overlap)

        t_tokens = set(re.findall(r"[a-z0-9]+", f"{name} {schema.get('description', '')}".lower()))
        lex_overlap = len(q_tokens & t_tokens)
        lex_score = min(0.45, 0.12 * lex_overlap)

        sem_score = 0.0
        if used_semantic and name in tool_vecs and q_vec is not None:
            sem_score = _cosine_sim(q_vec, tool_vecs[name])

        total = sem_score + tag_score + lex_score
        if total > 0.0:
            scored.append((total, name))

    scored.sort(key=lambda item: item[0], reverse=True)
    picked_names = [name for _, name in scored[:top_k]]
    retrieved_schemas = [by_name[n] for n in picked_names]

    with _LOCK:
        _TIER1_BUNDLE_CACHE[tier1_key] = list(picked_names)
        if len(_TIER1_BUNDLE_CACHE) > _MAX_TIER1_ENTRIES:
            _TIER1_BUNDLE_CACHE.popitem(last=False)

    return {
        "hot_schemas": hot_schemas,
        "retrieved_schemas": retrieved_schemas,
        "all_schemas": hot_schemas + retrieved_schemas,
        "cache_tier": "tier2_semantic" if used_semantic else "tier2_lexical",
        "tags": {"domains": sorted(q_domains), "actions": sorted(q_actions)},
    }


def _load_prompt_cache_locked() -> None:
    global _PROMPT_CACHE_LOADED
    if _PROMPT_CACHE_LOADED:
        return
    _PROMPT_CACHE_LOADED = True
    if not _PROMPT_CACHE_PATH.exists():
        return
    try:
        disk = json.loads(_PROMPT_CACHE_PATH.read_text(encoding="utf-8"))
        entries = disk.get("entries") if isinstance(disk, dict) else None
        if isinstance(entries, list):
            for item in entries[-_MAX_PROMPT_VEC_ENTRIES:]:
                if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], list):
                    _PROMPT_VEC_CACHE[item[0]] = item[1]
    except Exception:
        pass


def _save_prompt_cache_locked() -> None:
    try:
        _PROMPT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = _PROMPT_CACHE_PATH.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps({"entries": list(_PROMPT_VEC_CACHE.items())}),
            encoding="utf-8",
        )
        os.replace(tmp_path, _PROMPT_CACHE_PATH)
    except Exception:
        pass


def embed_prompt_with_engine(prompt: str, timeout: float = 6.0) -> Tuple[Optional[List[float]], str]:
    """Returns (vector, engine_tag) from disk/RAM LRU cache (<0.2ms on repeat) or Ollama/MiniLM fallback."""
    key = re.sub(r"\s+", " ", (prompt or "").strip().lower())
    if not key:
        return None, ""
    with _LOCK:
        _load_prompt_cache_locked()
        for eng in ("ollama", "minilm"):
            ckey = f"{eng}:{key}"
            cached = _PROMPT_VEC_CACHE.get(ckey)
            if cached is not None:
                _PROMPT_VEC_CACHE.move_to_end(ckey)
                return cached, eng

    vecs, eng = _embed_batch_resilient([prompt], timeout=timeout)
    vec = vecs[0] if vecs else None
    if vec and eng:
        ckey = f"{eng}:{key}"
        with _LOCK:
            _load_prompt_cache_locked()
            _PROMPT_VEC_CACHE[ckey] = vec
            if len(_PROMPT_VEC_CACHE) > _MAX_PROMPT_VEC_ENTRIES:
                _PROMPT_VEC_CACHE.popitem(last=False)
            _save_prompt_cache_locked()
        return vec, eng
    return None, ""


def embed_prompt_cached(prompt: str, timeout: float = 6.0) -> Optional[List[float]]:
    """Returns cached neural embedding for a prompt via Ollama / MiniLM (~0.2ms on repeat)."""
    vec, _ = embed_prompt_with_engine(prompt, timeout=timeout)
    return vec


def _ensure_intent_vectors(intent_descriptions: Dict[str, Any], engine: str = "ollama") -> Dict[str, Any]:
    """Builds or loads multi-bundle persisted prototype embeddings keyed by (engine, proto_hash)."""
    raw_hash = hashlib.sha256(
        json.dumps(intent_descriptions, sort_keys=True).encode("utf-8")
    ).hexdigest()
    proto_hash = f"{engine}:{raw_hash}"
    with _LOCK:
        if proto_hash in _INTENT_INDEX_MEM and _INTENT_INDEX_MEM[proto_hash]:
            return _INTENT_INDEX_MEM[proto_hash]
        if _INTENT_CACHE_PATH.exists():
            try:
                disk = json.loads(_INTENT_CACHE_PATH.read_text(encoding="utf-8"))
                bundles = disk.get("bundles") if isinstance(disk, dict) else None
                if isinstance(bundles, dict) and isinstance(bundles.get(proto_hash), dict):
                    for k_h, k_v in bundles.items():
                        if isinstance(k_v, dict):
                            _INTENT_INDEX_MEM[k_h] = k_v
                    return _INTENT_INDEX_MEM[proto_hash]
            except Exception:
                pass

    flat_keys: List[str] = []
    flat_texts: List[str] = []
    for k, desc in intent_descriptions.items():
        if isinstance(desc, (list, tuple)):
            for item in desc:
                s = str(item or "").strip()
                if s:
                    flat_keys.append(k)
                    flat_texts.append(s)
        elif desc:
            s = str(desc).strip()
            if s:
                flat_keys.append(k)
                flat_texts.append(s)

    if not flat_texts:
        return {}
    if engine == "minilm":
        batch_vecs = _local_worker_embed_batch(flat_texts) or []
    else:
        batch_vecs = _ollama_embed_batch(flat_texts, timeout=12.0) or []
    vectors: Dict[str, Any] = {}
    if batch_vecs and len(batch_vecs) == len(flat_keys):
        grouped: Dict[str, List[List[float]]] = {}
        for k, v in zip(flat_keys, batch_vecs):
            if v:
                grouped.setdefault(k, []).append(v)
        # Store single list[float] for single-string intents (backward-compatible) or list[list[float]] for multi-proto
        for k, vec_list in grouped.items():
            vectors[k] = vec_list[0] if (len(vec_list) == 1 and not isinstance(intent_descriptions.get(k), (list, tuple))) else vec_list
        if vectors:
            with _LOCK:
                _INTENT_INDEX_MEM[proto_hash] = vectors
                if len(_INTENT_INDEX_MEM) > 8:
                    _INTENT_INDEX_MEM.pop(next(iter(_INTENT_INDEX_MEM)))
                try:
                    _INTENT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                    _INTENT_CACHE_PATH.write_text(
                        json.dumps({"bundles": _INTENT_INDEX_MEM}),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
    return vectors


def _max_intent_sim(q_vec: List[float], entry: Any) -> float:
    """Computes max cosine similarity against either a single vector or a list of prototype vectors."""
    if not entry:
        return 0.0
    if isinstance(entry[0], (int, float)):
        return _cosine_sim(q_vec, entry)
    return max((_cosine_sim(q_vec, v) for v in entry if v), default=0.0)


def score_semantic_intents(prompt: str, intent_descriptions: Dict[str, Any]) -> List[Tuple[str, float]]:
    """Returns [(intent_name, max_cosine_score), ...] sorted descending."""
    clean = (prompt or "").strip()
    if not clean or not intent_descriptions:
        return []
    q_vec, eng = embed_prompt_with_engine(clean)
    if not q_vec or not eng:
        return []
    proto_vecs = _ensure_intent_vectors(intent_descriptions, engine=eng)
    if not proto_vecs and eng == "ollama":
        # Stale cached `ollama:` prompt vector while Ollama is offline -> fall back cleanly to local MiniLM.
        key = re.sub(r"\s+", " ", clean.lower())
        minilm_vec: Optional[List[float]] = None
        with _LOCK:
            _load_prompt_cache_locked()
            cached = _PROMPT_VEC_CACHE.get(f"minilm:{key}")
            if cached is not None:
                _PROMPT_VEC_CACHE.move_to_end(f"minilm:{key}")
                minilm_vec = cached
        if minilm_vec is None:
            local_vecs = _local_worker_embed_batch([clean])
            if local_vecs and local_vecs[0]:
                minilm_vec = local_vecs[0]
                with _LOCK:
                    _load_prompt_cache_locked()
                    _PROMPT_VEC_CACHE[f"minilm:{key}"] = minilm_vec
                    if len(_PROMPT_VEC_CACHE) > _MAX_PROMPT_VEC_ENTRIES:
                        _PROMPT_VEC_CACHE.popitem(last=False)
                    _save_prompt_cache_locked()
        if minilm_vec:
            q_vec = minilm_vec
            eng = "minilm"
            proto_vecs = _ensure_intent_vectors(intent_descriptions, engine="minilm")
    if not proto_vecs:
        return []
    if _np is not None:
        qa = _np.asarray(q_vec, dtype=_np.float32)
        qn = float(_np.linalg.norm(qa))
        if qn <= 0.0:
            return [(name, 0.0) for name in proto_vecs]
        qa = qa / qn
        scored: List[Tuple[str, float]] = []
        for name, entry in proto_vecs.items():
            if not entry:
                scored.append((name, 0.0))
            elif isinstance(entry[0], (int, float)):
                pb = _np.asarray(entry, dtype=_np.float32)
                pn = float(_np.linalg.norm(pb))
                scored.append((name, float(_np.dot(qa, pb) / pn) if pn > 0.0 else 0.0))
            else:
                mat = _np.asarray(entry, dtype=_np.float32)
                norms = _np.linalg.norm(mat, axis=1)
                dots = mat @ qa
                best = max((float(d / n) for d, n in zip(dots, norms) if n > 0.0), default=0.0)
                scored.append((name, best))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored
    scored = [(name, _max_intent_sim(q_vec, entry)) for name, entry in proto_vecs.items()]
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored


def match_semantic_intent(
    prompt: str,
    intent_descriptions: Dict[str, Any],
    min_score: float = 0.56,
    min_margin: float = 0.07,
) -> Optional[Tuple[str, float]]:
    """
    Zero-hardcoding semantic intent classifier using neural vector cosine similarity.
    Returns (best_intent, score) if confident above both threshold and runner-up margin,
    or None if embeddings are unavailable or intent is ambiguous (letting LLM decide).
    """
    scored = score_semantic_intents(prompt, intent_descriptions)
    if not scored:
        return None
    best_name, best_score = scored[0]
    second_score = scored[1][1] if len(scored) > 1 else 0.0
    if best_score >= min_score and (best_score - second_score) >= min_margin:
        return best_name, round(best_score, 4)
    return None


def invalidate_tier1_cache(query: Optional[str] = None) -> None:
    """Clears Tier-1 bundle cache globally or for a query's inferred double tags."""
    with _LOCK:
        if not query:
            _TIER1_BUNDLE_CACHE.clear()
            return
        q_domains, q_actions = infer_double_tags(query)
        dom_t = tuple(sorted(q_domains))
        act_t = tuple(sorted(q_actions))
        for k in [k for k in _TIER1_BUNDLE_CACHE if k[1] == dom_t and k[2] == act_t]:
            _TIER1_BUNDLE_CACHE.pop(k, None)

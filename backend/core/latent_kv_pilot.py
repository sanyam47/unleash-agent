"""
Unleash <-> Vector-Param LLM Bridge (`latent_kv_pilot.py`).

Manages the on-demand persistent `UniversalVectorLLM` worker process:
- Default OFF (`enabled = False`): consumes 0 MB VRAM and adds 0ms startup latency.
- When toggled ON: starts the CUDA worker daemon, loads the persisted disk bank
  (`backend/data/vector_kv_bank/`), and incrementally syncs any pending facts from
  `memory_pilot.py` (`raw_memories`, `entities`, `procedural_habits`).
- When toggled OFF: cleanly terminates the worker subprocess to free 100% of VRAM.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core.paths import BASE_DIR

VECTOR_KV_DATA_DIR = Path(BASE_DIR) / "backend" / "data"
VECTOR_KV_BANK_DIR = VECTOR_KV_DATA_DIR / "vector_kv_bank"
VECTOR_KV_CONFIG_PATH = VECTOR_KV_DATA_DIR / "vector_kv_config.json"
VECTOR_KV_SYNC_STATE_PATH = VECTOR_KV_DATA_DIR / "vector_kv_sync_state.json"

DEFAULT_MODEL_ID = "Qwen/Qwen2.5-0.5B-Instruct"

DIRECT_KV_MODEL_ALIASES = {
    "vector-kv:direct": "Qwen/Qwen2.5-0.5B-Instruct",
    "vector-kv:0.5b": "Qwen/Qwen2.5-0.5B-Instruct",
    "vector-kv:1.5b": "Qwen/Qwen2.5-1.5B-Instruct",
    "vector-kv:3b": "Qwen/Qwen2.5-3B-Instruct",
}


def resolve_direct_kv_model_id(model_name: str) -> str:
    m = (model_name or "").strip()
    low = m.lower()
    if low in DIRECT_KV_MODEL_ALIASES:
        return DIRECT_KV_MODEL_ALIASES[low]
    if low.startswith("hf:"):
        return m[3:].strip() or DEFAULT_MODEL_ID
    if "/" in m:
        return m
    return DEFAULT_MODEL_ID


def _bank_dir_for_model(model_id: str) -> Path:
    if not model_id or model_id == DEFAULT_MODEL_ID:
        return VECTOR_KV_BANK_DIR
    slug = re.sub(r"[^a-zA-Z0-9._-]", "_", model_id).strip("_")[:48]
    return VECTOR_KV_BANK_DIR.parent / f"{VECTOR_KV_BANK_DIR.name}_{slug}"


def _resolve_vector_repo() -> Tuple[Path, Path]:
    env_repo = os.getenv("VECTOR_KV_REPO_DIR", "").strip()
    bundled_dir = Path(BASE_DIR) / "backend" / "vector_kv_engine"
    ext_repo = Path(BASE_DIR).parent / "vector-param-llm"
    repo_dir = Path(env_repo) if env_repo else (bundled_dir if (bundled_dir / "src" / "worker_daemon.py").exists() else ext_repo)

    for cand in (
        repo_dir / ".venv" / "Scripts" / "python.exe",
        repo_dir / ".venv" / "bin" / "python",
        ext_repo / ".venv" / "Scripts" / "python.exe",
        ext_repo / ".venv" / "bin" / "python",
    ):
        if cand.exists():
            return repo_dir, cand
    return repo_dir, Path(sys.executable)


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _load_config() -> Dict[str, Any]:
    cfg = _read_json(VECTOR_KV_CONFIG_PATH, {})
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "model_id": str(cfg.get("model_id") or DEFAULT_MODEL_ID),
        "custom_docs_count": int(cfg.get("custom_docs_count", 0)),
    }


def _save_config(cfg: Dict[str, Any]) -> None:
    _write_json(VECTOR_KV_CONFIG_PATH, cfg)


def _hash_fact(text: str) -> str:
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:16]


def _collect_memory_pilot_facts() -> Dict[str, Dict[str, str]]:
    """Extracts crisp syncable facts from SQLite Cognitive Memory (`memory_pilot.py`)."""
    from backend.core.memory_pilot import list_all_memories

    data = list_all_memories(limit=300)
    items: Dict[str, Dict[str, str]] = {}

    for r in data.get("raw_memories", []):
        rid = r.get("id")
        content = str(r.get("content") or "").strip()
        if rid is not None and content:
            items[f"raw_{rid}"] = {
                "entity_key": f"raw_{rid}",
                "question": content,
                "fact": content,
            }

    for h in data.get("habits", []):
        hid = h.get("id")
        key = str(h.get("habit_key") or "").strip()
        rule = str(h.get("rule_text") or "").strip()
        if hid is not None and rule:
            stmt = f"{key}: {rule}" if key else rule
            items[f"hab_{hid}"] = {
                "entity_key": f"hab_{hid}",
                "question": stmt,
                "fact": stmt,
            }

    generic_names = {"Brave", "VS Code", "RTX 3050", "Windows 11", "User"}
    for e in data.get("entities", []):
        eid = e.get("id")
        name = str(e.get("name") or "").strip()
        etype = str(e.get("entity_type") or "").strip()
        attrs_raw = e.get("attributes")
        if eid is None or not name or name in generic_names:
            continue
        attrs_text = ""
        if isinstance(attrs_raw, str) and attrs_raw.strip() and attrs_raw.strip() != "{}":
            try:
                parsed = json.loads(attrs_raw)
                if isinstance(parsed, dict) and parsed:
                    attrs_text = ", ".join(f"{k}={v}" for k, v in parsed.items() if v)
            except Exception:
                attrs_text = attrs_raw.strip()
        elif isinstance(attrs_raw, dict) and attrs_raw:
            attrs_text = ", ".join(f"{k}={v}" for k, v in attrs_raw.items() if v)
        if attrs_text:
            stmt = f"{name} ({etype}): {attrs_text}" if etype else f"{name}: {attrs_text}"
            items[f"ent_{eid}"] = {
                "entity_key": f"ent_{eid}",
                "question": f"What do you know about {name}?",
                "fact": stmt,
            }

    return items


class _WorkerBridge:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._last_ready: Dict[str, Any] = {}

    def _drain_stderr(self, pipe: Any) -> None:
        log_path = VECTOR_KV_DATA_DIR / "vector_kv_worker.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
                for line in pipe:
                    lf.write(line)
                    lf.flush()
        except Exception:
            pass

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def ensure_started(self, model_id: str, bank_dir: Optional[Path] = None) -> Dict[str, Any]:
        target_bank = bank_dir or _bank_dir_for_model(model_id)
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                if self._last_ready.get("model_id") == model_id and str(self._last_ready.get("bank_dir")) == str(target_bank):
                    return self._last_ready
                self.stop()

            repo_dir, py_bin = _resolve_vector_repo()
            worker_script = repo_dir / "src" / "worker_daemon.py"
            if not worker_script.exists():
                raise RuntimeError(f"Vector-KV worker script not found at {worker_script}")

            target_bank.mkdir(parents=True, exist_ok=True)
            cmd = [
                str(py_bin),
                "-u",
                str(worker_script),
                "--bank-dir",
                str(target_bank),
                "--model-id",
                model_id,
            ]
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(repo_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            if self._proc.stderr is not None:
                threading.Thread(
                    target=self._drain_stderr,
                    args=(self._proc.stderr,),
                    daemon=True,
                    name="VectorKVStderrDrain",
                ).start()
            assert self._proc.stdout is not None
            ready_line = self._proc.stdout.readline()
            if not ready_line:
                self.stop()
                raise RuntimeError("Vector-KV worker failed to start (check vector_kv_worker.log).")
            ready = json.loads(ready_line)
            if not ready.get("ok"):
                self.stop()
                raise RuntimeError(ready.get("error") or "Vector-KV worker failed initialization")
            self._last_ready = ready
            self._last_ready["bank_dir"] = str(target_bank)
            return ready

    def call(self, payload: Dict[str, Any], model_id: str = DEFAULT_MODEL_ID, bank_dir: Optional[Path] = None) -> Dict[str, Any]:
        with self._lock:
            self.ensure_started(model_id=model_id, bank_dir=bank_dir)
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            req_id = uuid.uuid4().hex[:8]
            msg = dict(payload)
            msg["req_id"] = req_id
            self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()

            reply_line = self._proc.stdout.readline()
            if not reply_line:
                self.stop()
                raise RuntimeError("Vector-KV worker terminated unexpectedly while handling request.")
            res = json.loads(reply_line)
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "Vector-KV worker returned error.")
            self._last_ready["slot_count"] = res.get("slot_count", self._last_ready.get("slot_count", 0))
            self._last_ready["vram_mb"] = res.get("vram_mb", self._last_ready.get("vram_mb", 0.0))
            return res

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._last_ready = {}
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=3)
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


_BRIDGE = _WorkerBridge()
_SYNC_LOCK = threading.Lock()
_TOGGLE_LOCK = threading.Lock()


def get_vector_kv_status() -> Dict[str, Any]:
    """Returns Vector-KV pill status safely WITHOUT spawning the worker when disabled."""
    cfg = _load_config()
    manifest = _read_json(VECTOR_KV_BANK_DIR / "manifest.json", {})
    sync_state = _read_json(VECTOR_KV_SYNC_STATE_PATH, {"hashes": {}})
    disk_slots = int(manifest.get("slot_count", 0)) if manifest else 0

    try:
        current_items = _collect_memory_pilot_facts()
        prev_hashes = sync_state.get("hashes", {})
        pending_count = sum(
            1 for ek, it in current_items.items() if prev_hashes.get(ek) != _hash_fact(it["fact"])
        ) + sum(1 for ek in prev_hashes if ek not in current_items)
    except Exception:
        pending_count = 0

    running = _BRIDGE.is_running()
    live_meta = _BRIDGE._last_ready if running else {}
    return {
        "status": "success",
        "enabled": cfg["enabled"],
        "worker_running": running,
        "model_id": live_meta.get("model_id") or manifest.get("model_ref") or cfg["model_id"],
        "slot_count": int(live_meta.get("slot_count", disk_slots)) if running else disk_slots,
        "vram_mb": float(live_meta.get("vram_mb", 0.0)) if running else 0.0,
        "pending_sync": pending_count,
        "bank_dir": str(VECTOR_KV_BANK_DIR),
    }


def sync_memory_to_vector_kv(force: bool = False) -> Dict[str, Any]:
    """Incrementally syncs new/updated/deleted SQLite memories into the Vector-KV bank."""
    with _SYNC_LOCK:
        cfg = _load_config()
        current_items = _collect_memory_pilot_facts()
        prev_state = _read_json(VECTOR_KV_SYNC_STATE_PATH, {"hashes": {}})
        prev_hashes: Dict[str, str] = {} if force else dict(prev_state.get("hashes", {}))

        upserts: List[Dict[str, str]] = []
        new_hashes: Dict[str, str] = {}
        for ek, item in current_items.items():
            h = _hash_fact(item["fact"])
            new_hashes[ek] = h
            if prev_hashes.get(ek) != h:
                upserts.append(item)

        deletes = [ek for ek in prev_hashes if ek not in new_hashes]

        if not upserts and not deletes and (VECTOR_KV_BANK_DIR / "manifest.json").exists():
            status = get_vector_kv_status()
            status["synced_upserts"] = 0
            status["synced_deletes"] = 0
            return status

        res = _BRIDGE.call(
            {"op": "sync_batch", "upserts": upserts, "deletes": deletes},
            model_id=cfg["model_id"],
        )
        _write_json(
            VECTOR_KV_SYNC_STATE_PATH,
            {"hashes": new_hashes, "updated_at": time.time()},
        )
        return {
            "status": "success",
            "enabled": cfg["enabled"],
            "worker_running": _BRIDGE.is_running(),
            "synced_upserts": len(upserts),
            "synced_deletes": len(deletes),
            "slot_count": int(res.get("slot_count", 0)),
            "vram_mb": float(res.get("vram_mb", 0.0)),
        }


def set_vector_kv_enabled(enabled: bool) -> Dict[str, Any]:
    """Turns the Vector-KV Pill ON (starts worker + auto-syncs pending facts) or OFF (frees 100% VRAM)."""
    with _TOGGLE_LOCK:
        cfg = _load_config()
        cfg["enabled"] = bool(enabled)
        _save_config(cfg)

        if enabled:
            _BRIDGE.ensure_started(model_id=cfg["model_id"])
            sync_res = sync_memory_to_vector_kv(force=False)
            status = get_vector_kv_status()
            status["synced_upserts"] = sync_res.get("synced_upserts", 0)
            status["synced_deletes"] = sync_res.get("synced_deletes", 0)
            return status

        _BRIDGE.stop()
        return get_vector_kv_status()


def ingest_document_to_vector_kv(title: str, text: str, doc_id: Optional[str] = None) -> Dict[str, Any]:
    """Chunks and stores a custom document/note directly into the Latent KV Vector Bank."""
    cfg = _load_config()
    was_running = _BRIDGE.is_running()
    res = _BRIDGE.call(
        {
            "op": "ingest_doc",
            "title": title,
            "text": text,
            "doc_id": doc_id or f"doc_{uuid.uuid4().hex[:8]}",
        },
        model_id=cfg["model_id"],
    )
    cfg["custom_docs_count"] = int(cfg.get("custom_docs_count", 0)) + 1
    _save_config(cfg)
    if not cfg["enabled"] and not was_running:
        _BRIDGE.stop()
    return {
        "status": "success",
        "added_chunks": int(res.get("added_chunks", 0)),
        "slot_count": int(res.get("slot_count", 0)),
        "vram_mb": float(res.get("vram_mb", 0.0)) if _BRIDGE.is_running() else 0.0,
    }


def extract_text_from_uploaded_file(file_path: str | Path) -> Tuple[str, str]:
    """Extracts text from PDF, DOCX, PPTX, TXT/MD/CSV/JSON, or scans Photos/Screenshots via offline Windows OCR + VLM fallback."""
    import tempfile
    import xml.etree.ElementTree as ET
    import zipfile

    p = Path(file_path)
    ext = p.suffix.lower()

    if ext in {".txt", ".md", ".csv", ".json", ".log", ".py", ".js", ".html"}:
        return p.read_text(encoding="utf-8", errors="replace").strip(), "text_read"

    if ext == ".pdf":
        from PyPDF2 import PdfReader
        reader = PdfReader(str(p))
        pages = [(pg.extract_text() or "").strip() for pg in reader.pages]
        return "\n".join(t for t in pages if t).strip(), "pypdf2"

    if ext == ".docx":
        with zipfile.ZipFile(str(p), "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        blocks: List[str] = []
        body = next((el for el in root.iter() if el.tag.endswith("}body")), root)
        for child in body:
            if child.tag.endswith("}p"):
                texts = [n.text for n in child.iter() if n.tag.endswith("}t") and n.text]
                if texts:
                    blocks.append("".join(texts))
            elif child.tag.endswith("}tbl"):
                for tr in child:
                    if not tr.tag.endswith("}tr"):
                        continue
                    row_cells: List[str] = []
                    for tc in tr:
                        if tc.tag.endswith("}tc"):
                            cell_txt = " ".join(n.text for n in tc.iter() if n.tag.endswith("}t") and n.text).strip()
                            row_cells.append(cell_txt)
                    if any(row_cells):
                        blocks.append("| " + " | ".join(row_cells) + " |")
        return "\n".join(blocks).strip(), "docx_xml"

    if ext == ".pptx":
        slides_txt: List[str] = []
        with zipfile.ZipFile(str(p), "r") as zf:
            slide_names = sorted(
                n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            )
            for sn in slide_names:
                root = ET.fromstring(zf.read(sn))
                texts = [n.text for n in root.iter() if n.tag.endswith("}t") and n.text]
                if texts:
                    slides_txt.append(" ".join(texts))
        return "\n".join(slides_txt).strip(), "pptx_xml"

    if ext in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
        ocr_text = ""
        win_ocr_ps1 = Path(BASE_DIR) / "backend" / "scripts" / "win_ocr.ps1"
        if win_ocr_ps1.exists():
            tmp_png = None
            target_img = p
            try:
                from PIL import Image, ImageOps
                if ext in {".webp", ".bmp"}:
                    tmp_png = Path(tempfile.gettempdir()) / f"vkv_ocr_{uuid.uuid4().hex[:8]}.png"
                    ImageOps.exif_transpose(Image.open(p)).convert("RGB").save(tmp_png)
                    target_img = tmp_png
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(win_ocr_ps1), "-ImagePath", str(target_img)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    creationflags=creationflags,
                )
                if proc.returncode == 0:
                    ocr_text = (proc.stdout or "").strip()
            except Exception:
                pass
            finally:
                if tmp_png and tmp_png.exists():
                    try:
                        tmp_png.unlink()
                    except Exception:
                        pass

        if len(ocr_text) >= 6:
            return ocr_text, "win_ocr_offline"

        # Tier 2 fallback: Cloud VLM if configured & available for non-text diagrams/photos
        try:
            import base64
            from backend.api.chat_router import _extract_vision_description
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            desc = _extract_vision_description(b64)
            if desc and not desc.startswith("[Attached Screenshot:"):
                return desc.strip(), "cloud_vision"
        except Exception:
            pass
        return ocr_text, "win_ocr_offline"

    raise ValueError(f"Unsupported file type '{ext}' for Vector-KV scanner.")


def ingest_file_to_vector_kv(file_path: str | Path, title: Optional[str] = None, doc_id: Optional[str] = None) -> Dict[str, Any]:
    """Parses a document or scans a photo/screenshot and stores its extracted facts directly as Latent KV vectors."""
    p = Path(file_path)
    extracted, method = extract_text_from_uploaded_file(p)
    if not extracted or not extracted.strip():
        raise ValueError(f"No readable text found in '{p.name}' (method={method}).")

    clean_title = (title or "").strip() or p.stem.replace("_", " ")
    safe_doc_id = doc_id or f"file_{re.sub(r'[^a-zA-Z0-9_-]', '_', p.stem)[:32]}"
    res = ingest_document_to_vector_kv(title=clean_title, text=extracted, doc_id=safe_doc_id)
    res["filename"] = p.name
    res["method"] = method
    res["extracted_chars"] = len(extracted)
    res["preview"] = extracted[:180]
    return res


def is_direct_kv_model(model_name: str) -> bool:
    """True for PyTorch HuggingFace / Vector-KV Direct engines; False for Ollama, GGUF, custom personas, and Cloud models."""
    m = (model_name or "").strip().lower()
    if m.startswith("vector-kv") or m.startswith("hf:"):
        return True
    # Ollama community/namespaced models (e.g. 'huihui_ai/qwen3-abliterated:14b' or 'hf.co/...')
    # contain ':' or start with 'hf.co/', whereas HuggingFace PyTorch repo IDs never contain ':'.
    if "/" in m and ":" not in m and not m.startswith("hf.co/"):
        return True
    return False


def _cosine_sim(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return float(dot / (na * nb)) if (na > 1e-9 and nb > 1e-9) else 0.0


def _sync_contrastive_keys(model_id: str) -> Dict[str, Any]:
    """Syncs lightweight contrastive meaning embeddings alongside Vector-KV slots (graceful no-op if offline)."""
    bank_dir = _bank_dir_for_model(model_id)
    idx_path = bank_dir / "contrastive_keys.json"
    existing = _read_json(idx_path, {"engine": "", "items": {}})
    items: Dict[str, Dict[str, Any]] = existing.get("items") or {}

    try:
        res = _BRIDGE.call({"op": "list_facts"}, model_id=model_id)
        facts = res.get("facts") or []
    except Exception:
        return existing

    missing = [f for f in facts if str(f["slot_id"]) not in items or items[str(f["slot_id"])].get("fact") != f["fact"]]
    if not missing:
        return existing

    try:
        from backend.core.tool_rag import _embed_batch_resilient
        vecs, eng = _embed_batch_resilient([m["fact"] for m in missing], timeout=4.0)
        if not vecs:
            return existing
        if existing.get("engine") and existing.get("engine") != eng:
            # Engine changed: re-embed all facts consistently
            all_vecs, eng = _embed_batch_resilient([f["fact"] for f in facts], timeout=6.0)
            if not all_vecs:
                return existing
            items = {
                str(f["slot_id"]): {"slot_id": int(f["slot_id"]), "fact": f["fact"], "vec": v}
                for f, v in zip(facts, all_vecs)
            }
        else:
            for m, v in zip(missing, vecs):
                items[str(m["slot_id"])] = {"slot_id": int(m["slot_id"]), "fact": m["fact"], "vec": v}
        payload = {"engine": eng, "items": items}
        _write_json(idx_path, payload)
        return payload
    except Exception:
        return existing


def _contrastive_fallback_retrieve(question: str, model_id: str, top_k: int = 3) -> Optional[Dict[str, Any]]:
    """Semantic meaning-label fallback when 0.5B Layer-12 misses deep synonyms (with strict named-entity guard)."""
    idx_data = _sync_contrastive_keys(model_id)
    items = (idx_data or {}).get("items") or {}
    if not items:
        return None

    try:
        from backend.core.tool_rag import _embed_batch_resilient
        q_vecs, _ = _embed_batch_resilient([question], timeout=2.5)
        if not q_vecs:
            return None
        q_vec = q_vecs[0]
    except Exception:
        return None

    scored = []
    for rec in items.values():
        sc = _cosine_sim(q_vec, rec["vec"])
        scored.append((sc, int(rec["slot_id"]), str(rec["fact"])))
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored or scored[0][0] < 0.56:
        return None

    # Strict named-entity guard: if query names a specific capitalized/alphanumeric entity absent from top facts, abstain
    import re as _re
    raw_toks = [t for t in _re.findall(r"[A-Za-z0-9_.-]+", question or "") if len(t) >= 2]
    strict_entities = []
    for pos_i, tok in enumerate(raw_toks):
        has_digit = any(c.isdigit() for c in tok)
        has_inner_up = any(c.isupper() for c in tok[1:])
        non_init_cap = (pos_i > 0 and tok[0].isupper())
        if has_digit or has_inner_up or non_init_cap:
            strict_entities.append(tok.lower())

    top_hits = scored[:max(1, top_k)]
    combined_top_text = " ".join(f.lower() for _, _, f in top_hits)
    for ent in strict_entities:
        ent_clean = ent.strip("?.,!:")
        if ent_clean and ent_clean not in combined_top_text:
            return None

    matched_facts = [
        {"slot_id": sid, "sim": round(sc, 4), "fact": fact}
        for sc, sid, fact in top_hits
        if sc >= 0.48
    ]
    if not matched_facts:
        return None

    return {
        "hit": True,
        "max_sim": round(scored[0][0], 4),
        "matched_facts": matched_facts,
        "retrieval_mode": "contrastive_hybrid",
    }


def retrieve_vector_kv_slots(question: str, top_k: int = 3) -> Dict[str, Any]:
    """Fast (~40ms) Vector-KV slot retrieval WITHOUT running 0.5B generation — works with ANY local/Ollama/Cloud LLM."""
    cfg = _load_config()
    if not cfg["enabled"] and not _BRIDGE.is_running():
        cfg["enabled"] = True
        _save_config(cfg)
        sync_memory_to_vector_kv(force=False)

    res = _BRIDGE.call(
        {
            "op": "retrieve",
            "question": question,
            "top_k": int(top_k),
        },
        model_id=cfg["model_id"],
    )
    if not res.get("hit"):
        fb = _contrastive_fallback_retrieve(question, model_id=cfg["model_id"], top_k=int(top_k))
        if fb and fb.get("hit"):
            res["hit"] = True
            res["max_sim"] = fb["max_sim"]
            res["matched_facts"] = fb["matched_facts"]
            res["retrieval_mode"] = fb["retrieval_mode"]

    matched = res.get("matched_facts") or []
    context_block = ""
    if res.get("hit") and matched:
        bullets = "\n".join(f"- {m['fact']}" for m in matched)
        context_block = (
            "### VERIFIED VECTOR-KV MEMORY FACTS (Retrieved via Neural Layer-12 Index):\n"
            f"{bullets}\n"
            "Answer the user accurately using these verified facts when relevant. "
            "Do NOT guess or invent details if the asked entity is absent."
        )
    res["context_block"] = context_block
    return res


def query_vector_kv(question: str, top_k: int = 2, max_new_tokens: int = 180, model_name: str = "") -> Dict[str, Any]:
    """Queries the Zero-Prefill Vector Bank via the warm CUDA worker (supports 0.5B / 1.5B / custom HF)."""
    cfg = _load_config()
    target_model = resolve_direct_kv_model_id(model_name) if model_name else cfg["model_id"]
    target_bank = _bank_dir_for_model(target_model)

    if not cfg["enabled"] and not _BRIDGE.is_running():
        cfg["enabled"] = True
        _save_config(cfg)
    if not (target_bank / "manifest.json").exists():
        # Sync SQLite facts into the target model's bank on first switch
        items = _collect_memory_pilot_facts()
        if items:
            _BRIDGE.call(
                {"op": "sync_batch", "upserts": list(items.values()), "deletes": []},
                model_id=target_model,
                bank_dir=target_bank,
            )

    return _BRIDGE.call(
        {
            "op": "query",
            "question": question,
            "top_k": int(top_k),
            "max_new_tokens": int(max_new_tokens),
        },
        model_id=target_model,
        bank_dir=target_bank,
    )


def schedule_async_sync_if_enabled() -> None:
    """Non-blocking background sync hook called by memory_pilot when new facts are saved/deleted."""
    cfg = _load_config()
    if not cfg["enabled"]:
        return

    def _run():
        try:
            sync_memory_to_vector_kv(force=False)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="VectorKVAsyncSync").start()

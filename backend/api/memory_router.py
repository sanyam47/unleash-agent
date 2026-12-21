"""
FastAPI Router for Unleash Cognitive Memory & Personal Knowledge Graph.
Provides endpoints for memory inspection, manual curation, graph querying,
multi-hop traversal, sleep-cycle consolidation, and wiping.
"""

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from typing import Dict, Any, List, Optional

from backend.core.memory_pilot import (
    list_all_memories, store_entity, store_relation,
    store_procedural_habit, remember_fact, recall_memory,
    delete_memory, clear_all_memories, get_injected_context,
    query_multi_hop_relations, find_entity_path, get_graph_analytics,
    run_sleep_cycle_consolidation
)

router = APIRouter()


class RememberFactRequest(BaseModel):
    content: str = Field(..., description="Fact or memory content to remember")
    category: str = Field(default="fact", description="Category: fact, contact, preference, etc.")
    importance: int = Field(default=5, ge=1, le=10, description="Importance rating 1-10")
    entity: Optional[str] = Field(default=None, description="Optional entity name")
    relation: Optional[str] = Field(default=None, description="Optional relation")
    target: Optional[str] = Field(default=None, description="Optional target entity")


class EntityRequest(BaseModel):
    name: str = Field(..., description="Entity name (e.g. Dad, Brave, VS Code)")
    entity_type: str = Field(..., description="Entity type: person, software, hardware, etc.")
    attributes: Optional[Dict[str, Any]] = Field(default_factory=dict, description="Key-value attributes")
    importance: int = Field(default=5, ge=1, le=10)


class RelationRequest(BaseModel):
    source_name: str
    relation: str
    target_name: str
    confidence: float = 1.0


class RecallRequest(BaseModel):
    query: str
    category: Optional[str] = None
    top_k: int = 5


class MultiHopRequest(BaseModel):
    start_entity: str
    max_hops: int = Field(default=3, ge=1, le=5)


class PathRequest(BaseModel):
    source: str
    target: str
    max_hops: int = Field(default=4, ge=1, le=6)


@router.get("/stats")
def get_memory_stats() -> Dict[str, Any]:
    """Retrieves high-level metrics of the Cognitive Knowledge Graph."""
    data = list_all_memories(limit=1)
    return {
        "status": "success",
        "counts": data.get("counts", {}),
        "analytics": data.get("analytics", {})
    }


@router.get("/analytics")
def get_analytics_endpoint() -> Dict[str, Any]:
    """Returns network structure, central entity hubs, and graph density."""
    return {"status": "success", "analytics": get_graph_analytics()}


@router.get("/list")
def get_memory_list(search: str = "", category: str = "", limit: int = 60) -> Dict[str, Any]:
    """Lists entities, relations, habits, and raw memories for the UI Inspector."""
    data = list_all_memories(search=search, category=category, limit=limit)
    return data


@router.post("/recall")
def recall_memory_endpoint(req: RecallRequest) -> Dict[str, Any]:
    """Queries the Knowledge Graph, semantic embeddings, and FTS index."""
    results = recall_memory(req.query, category=req.category, top_k=req.top_k)
    return {"status": "success", "query": req.query, "results": results}


@router.post("/remember")
def add_fact(req: RememberFactRequest) -> Dict[str, Any]:
    """Adds a fact or relationship with dense vector embeddings and auto-links graph entities."""
    res = remember_fact(
        content=req.content,
        category=req.category,
        importance=req.importance,
        entity=req.entity,
        relation=req.relation,
        target=req.target
    )
    if not req.entity:
        try:
            from backend.core.memory_pilot import extract_memories_from_turn
            extracted = extract_memories_from_turn(req.content, "")
            res["extracted"] = extracted
        except Exception:
            pass
    return res


@router.post("/entity")
def add_entity(req: EntityRequest) -> Dict[str, Any]:
    """Stores or updates a named entity in the Semantic Knowledge Graph."""
    res = store_entity(
        name=req.name,
        entity_type=req.entity_type,
        attributes=req.attributes,
        importance=req.importance
    )
    return res


@router.post("/relation")
def add_relation(req: RelationRequest) -> Dict[str, Any]:
    """Connects two entities with a directed relationship edge."""
    res = store_relation(
        source_name=req.source_name,
        relation=req.relation,
        target_name=req.target_name,
        confidence=req.confidence
    )
    return res


@router.post("/multi-hop")
def multi_hop_endpoint(req: MultiHopRequest) -> Dict[str, Any]:
    """Explores multi-hop reasoning chains starting from an entity."""
    chains = query_multi_hop_relations(req.start_entity, max_hops=req.max_hops)
    return {
        "status": "success",
        "start_entity": req.start_entity,
        "max_hops": req.max_hops,
        "count": len(chains),
        "chains": chains
    }


@router.post("/path")
def path_endpoint(req: PathRequest) -> Dict[str, Any]:
    """Traces connecting relational path between two entities."""
    paths = find_entity_path(req.source, req.target, max_hops=req.max_hops)
    return {
        "status": "success",
        "source": req.source,
        "target": req.target,
        "paths": paths
    }


@router.post("/consolidate")
def consolidate_endpoint() -> Dict[str, Any]:
    """Triggers autonomous sleep-cycle consolidation (dedup, superseding, habit synthesis)."""
    res = run_sleep_cycle_consolidation()
    return res


@router.delete("/{item_type}/{item_id}")
def remove_memory(item_type: str, item_id: int) -> Dict[str, Any]:
    """Deletes an item from memory (entity, relation, habit, episode, raw)."""
    res = delete_memory(item_type, item_id)
    return res


@router.post("/clear")
def reset_memory() -> Dict[str, Any]:
    """Clears all cognitive memories and resets to baseline defaults."""
    res = clear_all_memories()
    return res


class VectorKvToggleRequest(BaseModel):
    enabled: bool = Field(..., description="Enable or disable the on-demand Vector-KV neural engine")


class VectorKvIngestRequest(BaseModel):
    title: str = Field(default="Custom Note", description="Document or note title")
    text: str = Field(..., description="Document text or factual notes to store as Latent KV vectors")
    doc_id: Optional[str] = Field(default=None, description="Optional logical document ID for updates")


@router.get("/vector-kv/status")
def vector_kv_status_endpoint() -> Dict[str, Any]:
    """Returns Vector-KV engine status without loading the model when OFF."""
    from backend.core.latent_kv_pilot import get_vector_kv_status
    return get_vector_kv_status()


@router.post("/vector-kv/toggle")
def vector_kv_toggle_endpoint(req: VectorKvToggleRequest) -> Dict[str, Any]:
    """Turns Vector-KV engine ON (lazy-loads + auto-syncs pending facts) or OFF (frees 100% VRAM)."""
    from backend.core.latent_kv_pilot import set_vector_kv_enabled
    try:
        return set_vector_kv_enabled(req.enabled)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/vector-kv/sync")
def vector_kv_sync_endpoint(force: bool = False) -> Dict[str, Any]:
    """Syncs SQLite cognitive memories into the Latent KV Vector Bank."""
    from backend.core.latent_kv_pilot import sync_memory_to_vector_kv
    try:
        return sync_memory_to_vector_kv(force=force)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/vector-kv/ingest")
def vector_kv_ingest_endpoint(req: VectorKvIngestRequest) -> Dict[str, Any]:
    """Chunks and stores a custom document or fact note directly as Latent KV vectors."""
    from backend.core.latent_kv_pilot import ingest_document_to_vector_kv
    try:
        return ingest_document_to_vector_kv(title=req.title, text=req.text, doc_id=req.doc_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/vector-kv/ingest_file")
async def vector_kv_ingest_file_endpoint(
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
) -> Dict[str, Any]:
    """Parses an uploaded PDF/DOCX/PPTX/TXT or scans a Photo/Screenshot via OCR and vectorizes it into Latent KV."""
    import re
    import time
    from pathlib import Path
    from backend.core.latent_kv_pilot import ingest_file_to_vector_kv
    from backend.core.paths import BASE_DIR

    allowed_exts = {".pdf", ".docx", ".pptx", ".txt", ".md", ".csv", ".json", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}
    orig_name = Path(file.filename or "document.txt").name
    ext = Path(orig_name).suffix.lower()
    if ext not in allowed_exts:
        raise HTTPException(status_code=400, detail=f"Unsupported file type '{ext}'.")

    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File exceeds 25 MB limit.")

    safe_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", Path(orig_name).stem)[:64] or "doc"
    upload_dir = Path(BASE_DIR) / "backend" / "data" / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest = upload_dir / f"{int(time.time())}_vkv_{safe_stem}{ext}"
    dest.write_bytes(content)

    try:
        return ingest_file_to_vector_kv(dest, title=title)
    except ValueError as v_err:
        raise HTTPException(status_code=400, detail=str(v_err))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

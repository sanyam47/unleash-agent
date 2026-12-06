"""Persistent JSON-line Worker Daemon for Unleash Studio <-> UniversalVectorLLM integration.

Runs inside `vector-param-llm/.venv` (with CUDA PyTorch) only when the user enables the
Vector-KV pill in Unleash Studio; exits immediately on `shutdown` to free 100% of VRAM.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import torch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _vram_mb() -> float:
    if torch.cuda.is_available():
        return round(torch.cuda.memory_allocated() / (1024 ** 2), 2)
    return 0.0


def _delete_entity_key(engine: Any, entity_key: str) -> bool:
    sid = engine.entity_index.pop(entity_key, None)
    if sid is None or sid not in engine.slot_records:
        return False
    rec = engine.slot_records.get(sid, {})
    for tok in rec.get("tokens", set()):
        if engine.doc_freq.get(tok, 0) > 0:
            engine.doc_freq[tok] -= 1
    engine.repair("delete_slot", slot_id=sid)
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bank-dir", required=True)
    parser.add_argument("--model-id", default="Qwen/Qwen2.5-0.5B-Instruct")
    args = parser.parse_args()

    # Keep protocol channel (real stdout) strictly clean for single-line JSON replies
    proto_out = sys.stdout
    sys.stdout = sys.stderr

    from src.phase3_1_rag_killer import PagedBatchedVectorLLM

    bank_dir = Path(args.bank_dir)
    bank_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = bank_dir / "manifest.json"

    t_init = time.perf_counter()
    if manifest_file.exists():
        engine = PagedBatchedVectorLLM.load_package(bank_dir, max_ram_slots=64)
    else:
        engine = PagedBatchedVectorLLM(
            model_id=args.model_id,
            key_layer="auto",
            min_sim=0.50,
            quantization="auto",
            max_ram_slots=64,
        )
        engine.save_package(bank_dir)
    init_ms = round((time.perf_counter() - t_init) * 1000.0, 1)

    def _emit(payload: Dict[str, Any]) -> None:
        proto_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proto_out.flush()

    _emit({
        "ok": True,
        "event": "ready",
        "init_ms": init_ms,
        "slot_count": len(engine.slot_records),
        "model_id": engine.model_id,
        "vram_mb": _vram_mb(),
    })

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            op = req.get("op")
            req_id = req.get("req_id")

            if op == "status":
                _emit({
                    "ok": True,
                    "req_id": req_id,
                    "slot_count": len(engine.slot_records),
                    "model_id": engine.model_id,
                    "key_layer": engine.key_layer,
                    "min_sim": engine.min_sim,
                    "vram_mb": _vram_mb(),
                })

            elif op == "sync_batch":
                upserts: List[Dict[str, str]] = req.get("upserts") or []
                deletes: List[str] = req.get("deletes") or []
                changed = False
                for ek in deletes:
                    if _delete_entity_key(engine, str(ek)):
                        changed = True
                batch_items: List[Dict[str, Any]] = []
                for item in upserts:
                    ek = str(item.get("entity_key") or "").strip()
                    fact = str(item.get("fact") or "").strip()
                    q = str(item.get("question") or fact).strip()
                    if not ek or not fact:
                        continue
                    batch_items.append({
                        "entity_key": ek,
                        "question": q,
                        "fact": fact,
                        "metadata": item.get("metadata"),
                    })
                if batch_items:
                    engine.upsert_batch_fast(batch_items)
                    changed = True
                elif changed:
                    engine.finalize_bulk_insert()
                if changed:
                    engine.save_package(bank_dir)
                _emit({
                    "ok": True,
                    "req_id": req_id,
                    "changed": changed,
                    "slot_count": len(engine.slot_records),
                    "vram_mb": _vram_mb(),
                })

            elif op == "ingest_doc":
                title = str(req.get("title") or "Custom Note").strip()
                text = str(req.get("text") or "").strip()
                doc_id = str(req.get("doc_id") or f"doc_{int(time.time())}").strip()
                if not text:
                    _emit({"ok": False, "req_id": req_id, "error": "Document text cannot be empty."})
                    continue
                sids = engine.ingest_documents([{"doc_id": doc_id, "title": title, "text": text}])
                engine.save_package(bank_dir)
                _emit({
                    "ok": True,
                    "req_id": req_id,
                    "added_chunks": len(sids),
                    "slot_count": len(engine.slot_records),
                    "vram_mb": _vram_mb(),
                })

            elif op == "retrieve":
                question = str(req.get("question") or "").strip()
                top_k = int(req.get("top_k", 3))
                t_r = time.perf_counter()
                h_raw = engine.extract_layer_key(question)
                probe = engine.query_bank(h_raw, question_text=question, top_k=top_k)
                lat_ms = round((time.perf_counter() - t_r) * 1000.0, 2)
                chosen = probe.get("slots") or [] if probe.get("hit") else []
                matched_facts = [
                    {
                        "slot_id": int(sid),
                        "sim": round(float(sc), 4),
                        "fact": engine.slot_records[sid]["fact"],
                    }
                    for sid, sc in chosen
                    if sid in engine.slot_records
                ]
                _emit({
                    "ok": True,
                    "req_id": req_id,
                    "hit": bool(probe.get("hit")),
                    "max_sim": round(float(probe.get("max_sim", 0.0)), 4),
                    "search_ms": round(float(probe.get("search_ms", 0.0)), 2),
                    "latency_ms": lat_ms,
                    "matched_facts": matched_facts,
                    "unknown_named": probe.get("unknown_named") or [],
                    "slot_count": len(engine.slot_records),
                    "vram_mb": _vram_mb(),
                })

            elif op == "query":
                question = str(req.get("question") or "").strip()
                top_k = int(req.get("top_k", 2))
                max_new_tokens = int(req.get("max_new_tokens", 160))
                t_q = time.perf_counter()
                res = engine.generate(question, use_memory=True, top_k=top_k, max_new_tokens=max_new_tokens)
                lat_ms = round((time.perf_counter() - t_q) * 1000.0, 1)
                matched_facts = [
                    {
                        "slot_id": int(sid),
                        "sim": round(float(sc), 4),
                        "fact": engine.slot_records[sid]["fact"],
                    }
                    for sid, sc in res.get("slots", [])
                    if sid in engine.slot_records
                ]
                _emit({
                    "ok": True,
                    "req_id": req_id,
                    "answer": res["answer"],
                    "hit": bool(res["hit"]),
                    "source": res["source"],
                    "max_sim": round(float(res["max_sim"]), 4),
                    "fusion_ms": round(float(res.get("fusion_ms", 0.0)), 2),
                    "latency_ms": lat_ms,
                    "matched_facts": matched_facts,
                    "slot_count": len(engine.slot_records),
                    "vram_mb": _vram_mb(),
                })

            elif op == "list_facts":
                facts = [
                    {"slot_id": int(sid), "fact": rec["fact"]}
                    for sid, rec in engine.slot_records.items()
                    if rec.get("fact")
                ]
                _emit({"ok": True, "req_id": req_id, "facts": facts, "slot_count": len(engine.slot_records)})

            elif op == "shutdown":
                _emit({"ok": True, "req_id": req_id, "event": "bye"})
                break

            else:
                _emit({"ok": False, "req_id": req_id, "error": f"Unknown op: {op}"})

        except Exception as exc:
            _emit({"ok": False, "req_id": locals().get("req", {}).get("req_id"), "error": str(exc)})


if __name__ == "__main__":
    main()

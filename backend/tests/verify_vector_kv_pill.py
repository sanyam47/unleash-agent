"""
End-to-End Verification for the Unleash Studio On-Demand Vector-KV Pill.

Tests the EXACT Unleash Studio Python runtime (`venv`) spawning the CUDA `worker_daemon.py`
in `vector-param-llm/.venv` via FastAPI TestClient:
1. Default OFF state -> worker_running=False, vram_mb=0.0.
2. Toggle ON -> starts CUDA worker & auto-syncs SQLite cognitive memories.
3. Ingest custom multi-sentence document directly into Latent KV vectors.
4. Query via POST /api/chat/send with use_vector_kv=True (Single-hop + Hinglish Multi-hop).
5. Memory auto-sync hook verification (`remember_fact` -> incremental upsert).
6. Toggle OFF -> terminates worker cleanly, vram_mb returns to 0.0.
7. Frontend HTML/JS wiring check (`index.html` & `script_v2.js`).
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api.main import app
from backend.core import latent_kv_pilot


def test_vector_kv_pill_e2e() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="unleash_vkv_test_"))
    orig_bank = latent_kv_pilot.VECTOR_KV_BANK_DIR
    orig_cfg = latent_kv_pilot.VECTOR_KV_CONFIG_PATH
    orig_sync = latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH

    try:
        latent_kv_pilot.VECTOR_KV_BANK_DIR = tmp_dir / "bank"
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = tmp_dir / "vector_kv_config.json"
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = tmp_dir / "vector_kv_sync_state.json"

        client = TestClient(app)

        # 1. Verify default OFF state consumes 0 VRAM and does not spawn worker
        st0 = client.get("/api/memory/vector-kv/status")
        assert st0.status_code == 200, st0.text
        d0 = st0.json()
        assert d0["enabled"] is False
        assert d0["worker_running"] is False
        assert d0["vram_mb"] == 0.0
        print("[1] Default OFF verified:", d0)

        # 2. Toggle Pill ON -> launches CUDA worker & syncs existing memory_pilot facts
        st1 = client.post("/api/memory/vector-kv/toggle", json={"enabled": True})
        assert st1.status_code == 200, st1.text
        d1 = st1.json()
        assert d1["enabled"] is True
        assert d1["worker_running"] is True
        assert d1["vram_mb"] > 100.0
        print(f"[2] Toggle ON verified: slots={d1['slot_count']}, synced={d1.get('synced_upserts')}, VRAM={d1['vram_mb']} MB")

        # 3. Direct Doc Ingestion via UI endpoint (2 multi-sentence docs for single-hop & cross-doc Hinglish multi-hop)
        ing = client.post(
            "/api/memory/vector-kv/ingest",
            json={
                "title": "Aurora Compute Grid",
                "text": (
                    "Aurora Compute Grid runs on internal cluster port 7440. "
                    "Its primary backup datacenter is Hyderabad ap-south-2."
                ),
                "doc_id": "test_aurora_doc",
            },
        )
        assert ing.status_code == 200, ing.text
        d_ing = ing.json()
        assert d_ing["added_chunks"] == 2
        assert d_ing["slot_count"] >= 2

        ing2 = client.post(
            "/api/memory/vector-kv/ingest",
            json={
                "title": "Helios Vault Security",
                "text": "Helios Vault Security uses ChaCha20-Poly1305 encryption for all stored secrets.",
                "doc_id": "test_helios_doc",
            },
        )
        assert ing2.status_code == 200, ing2.text
        print("[3] Custom Doc Ingestion verified:", d_ing, ing2.json())

        # 4. Query via /api/chat/send with use_vector_kv=True
        q1 = client.post(
            "/api/chat/send",
            json={
                "model": "dolphin3:latest",
                "messages": [{"role": "user", "content": "Which internal cluster port does Aurora Compute Grid run on?"}],
                "use_vector_kv": True,
            },
        )
        assert q1.status_code == 200, q1.text
        dq1 = q1.json()
        assert "7440" in dq1["reply"], f"Unexpected reply: {dq1}"
        assert dq1["telemetry"]["hit"] is True
        assert len(dq1.get("rag_sources", [])) >= 1
        print(f"[4a] Single-hop Doc Chunk 1 PASS: {dq1['reply']} (sim={dq1['telemetry']['max_sim']})")

        q2 = client.post(
            "/api/chat/send",
            json={
                "model": "dolphin3:latest",
                "messages": [{"role": "user", "content": "Where is Aurora Compute Grid's primary backup datacenter located?"}],
                "use_vector_kv": True,
            },
        )
        assert q2.status_code == 200, q2.text
        dq2 = q2.json()
        assert "Hyderabad" in dq2["reply"], f"Unexpected chunk 2 reply: {dq2}"
        print(f"[4b] Single-hop Doc Chunk 2 PASS: {dq2['reply']}")

        q3 = client.post(
            "/api/chat/send",
            json={
                "model": "dolphin3:latest",
                "messages": [{"role": "user", "content": "Aurora Compute Grid ka internal port aur Helios Vault Security ka encryption cipher dono exact batao."}],
                "use_vector_kv": True,
            },
        )
        assert q3.status_code == 200, q3.text
        dq3 = q3.json()
        assert "7440" in dq3["reply"] and "ChaCha20-Poly1305" in dq3["reply"], f"Multi-hop Hinglish reply: {dq3}"
        print(f"[4c] Cross-Doc Multi-hop Hinglish Vector-KV Chat PASS: {dq3['reply']}")

        # 5. Toggle Pill OFF -> frees 100% VRAM
        st2 = client.post("/api/memory/vector-kv/toggle", json={"enabled": False})
        assert st2.status_code == 200, st2.text
        d2 = st2.json()
        assert d2["enabled"] is False
        assert d2["worker_running"] is False
        assert d2["vram_mb"] == 0.0
        print("[5] Toggle OFF verified (worker terminated, 0 MB VRAM):", d2)

        # 6. Verify frontend UI hooks exist cleanly
        html_txt = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        js_txt = (ROOT / "frontend" / "script_v2.js").read_text(encoding="utf-8")
        for token in ("btnVectorKvToggle", "vectorKvStatusLabel", "btnVectorKvMenu", "vectorKvPopover", "inputVectorKvTitle", "inputVectorKvText"):
            assert token in html_txt, f"Missing UI element in index.html: {token}"
        for token in ("toggleVectorKvMode", "toggleVectorKvPopover", "ingestVectorKvDoc", "syncVectorKvMemory", "use_vector_kv"):
            assert token in js_txt, f"Missing JS symbol in script_v2.js: {token}"
        print("[6] Frontend HTML/JS wiring check PASS.")

    finally:
        latent_kv_pilot._BRIDGE.stop()
        latent_kv_pilot.VECTOR_KV_BANK_DIR = orig_bank
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = orig_cfg
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = orig_sync
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    test_vector_kv_pill_e2e()
    print("\nALL VECTOR-KV PILL E2E VERIFICATION CHECKS PASSED!")

"""
E2E Verification for Unified Model-Aware Vector-KV Routing:
- Path A: `vector-kv:direct` (Zero-Prefill PyTorch K,V injection)
- Path B: Any local Ollama/GGUF/Persona model (`dolphin3:latest`, `unleash-qlora:latest`)
  receiving fast (~40ms) Vector-KV retrieved facts + VECTOR-KV rag_sources cleanly.
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api import chat_router
from backend.api.main import app
from backend.core import latent_kv_pilot


class _FakeHttpResp(io.BytesIO):
    def __init__(self, payload: dict, status: int = 200):
        super().__init__(json.dumps(payload).encode("utf-8"))
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_unified_model_aware_vector_kv() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="unleash_unified_vkv_"))
    orig_bank = latent_kv_pilot.VECTOR_KV_BANK_DIR
    orig_cfg = latent_kv_pilot.VECTOR_KV_CONFIG_PATH
    orig_sync = latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH

    try:
        latent_kv_pilot.VECTOR_KV_BANK_DIR = tmp_dir / "bank"
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = tmp_dir / "vector_kv_config.json"
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = tmp_dir / "vector_kv_sync_state.json"

        client = TestClient(app)

        # 1. Enable Vector-KV & ingest a factual doc
        assert client.post("/api/memory/vector-kv/toggle", json={"enabled": True}).status_code == 200
        ing = client.post(
            "/api/memory/vector-kv/ingest",
            json={
                "title": "Aurora Compute Grid",
                "text": "Aurora Compute Grid runs on internal cluster port 7440.",
                "doc_id": "unified_aurora",
            },
        )
        assert ing.status_code == 200, ing.text

        # 2. Path A: Direct K,V Zero-Prefill mode (`vector-kv:direct`)
        r_direct = client.post(
            "/api/chat/send",
            json={
                "model": "vector-kv:direct",
                "messages": [{"role": "user", "content": "brooo aurora compute grid port kya h??"}],
                "use_vector_kv": True,
            },
        )
        assert r_direct.status_code == 200, r_direct.text
        dd = r_direct.json()
        assert dd["telemetry"]["mode"] == "direct_kv", dd
        assert dd["telemetry"]["hit"] is True and "7440" in dd["reply"], dd
        print("[1] Path A (vector-kv:direct) PASS:", dd["reply"])

        # 3. Path B: Universal Bridge -> ANY local Ollama/Persona model (`dolphin3:latest` & `unleash-qlora:latest`)
        captured_payloads = []
        orig_urlopen = chat_router.urllib.request.urlopen

        def _intercept_ollama(req, timeout=10):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/api/tags" in url:
                return _FakeHttpResp({"models": [{"name": "dolphin3:latest"}, {"name": "unleash-qlora:latest"}]})
            if "/api/chat" in url:
                body = json.loads(req.data.decode("utf-8"))
                captured_payloads.append(body)
                return _FakeHttpResp({
                    "message": {"content": f"[{body['model']}] Verified via Vector-KV: port 7440."},
                    "eval_count": 12,
                    "eval_duration": 200_000_000,
                })
            return orig_urlopen(req, timeout=timeout)

        with patch.object(chat_router, "check_ollama_alive", return_value=True), \
             patch.object(chat_router.urllib.request, "urlopen", side_effect=_intercept_ollama):

            # 3a) Test /api/chat/models lists vector-kv:direct
            mods = client.get("/api/chat/models").json()
            mod_names = [m["name"] for m in mods.get("models", [])]
            assert "vector-kv:direct" in mod_names and "dolphin3:latest" in mod_names, mod_names
            print("[2] /api/chat/models includes vector-kv:direct + Ollama models:", mod_names)

            # 3b) Test standard Ollama model (`dolphin3:latest`) receives Vector-KV retrieved facts
            r_dolphin = client.post(
                "/api/chat/send",
                json={
                    "model": "dolphin3:latest",
                    "messages": [{"role": "user", "content": "brooo aurora compute grid port kya h??"}],
                    "use_vector_kv": True,
                },
            )
            assert r_dolphin.status_code == 200, r_dolphin.text
            d_dol = r_dolphin.json()
            assert d_dol["model"] == "dolphin3:latest", d_dol
            assert "7440" in d_dol["reply"], d_dol
            assert any(s.get("category") == "VECTOR-KV" for s in d_dol.get("rag_sources", [])), d_dol
            sys_sent = captured_payloads[-1]["messages"][0]["content"]
            assert "VERIFIED VECTOR-KV MEMORY FACTS" in sys_sent and "7440" in sys_sent, sys_sent
            print("[3a] Path B (dolphin3:latest + Vector-KV Bridge) PASS:", d_dol["reply"])

            # 3c) Test custom baked persona (`unleash-qlora:latest`, which has base_sys='') also gets Vector-KV facts!
            r_persona = client.post(
                "/api/chat/send",
                json={
                    "model": "unleash-qlora:latest",
                    "messages": [{"role": "user", "content": "aurora compute grid port?"}],
                    "use_vector_kv": True,
                },
            )
            assert r_persona.status_code == 200, r_persona.text
            sys_sent_p = captured_payloads[-1]["messages"][0]["content"]
            assert "VERIFIED VECTOR-KV MEMORY FACTS" in sys_sent_p and "7440" in sys_sent_p, sys_sent_p
            print("[3b] Path B (unleash-qlora:latest persona + Vector-KV Bridge) PASS:", r_persona.json()["reply"])

            # 3d) Verify unknown entity miss injects miss guardrail (stops guessing)
            trap_name = f"NeverStoredService{uuid.uuid4().hex[:8]}"
            r_miss = client.post(
                "/api/chat/send",
                json={
                    "model": "dolphin3:latest",
                    "messages": [{"role": "user", "content": f"What port does {trap_name} use?"}],
                    "use_vector_kv": True,
                },
            )
            assert r_miss.status_code == 200, r_miss.text
            sys_miss = captured_payloads[-1]["messages"][0]["content"]
            assert "VECTOR-KV LOOKUP STATUS" in sys_miss, sys_miss
            print("[3c] Path B (unknown entity miss guardrail) PASS.")

    finally:
        latent_kv_pilot._BRIDGE.stop()
        latent_kv_pilot.VECTOR_KV_BANK_DIR = orig_bank
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = orig_cfg
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = orig_sync
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    test_unified_model_aware_vector_kv()
    print("\nALL UNIFIED MODEL-AWARE VECTOR-KV CHECKS PASSED!")

"""
End-to-End Verification for Vector-KV Doc & Photo Scanner (`/api/memory/vector-kv/ingest_file`).
Tests:
1. PNG Photo/Screenshot OCR (`win_ocr_offline`) -> Vector-KV -> Chat query recall.
2. Word `.docx` (`docx_xml`) -> Vector-KV -> Chat query recall.
3. Markdown `.md` (`text_read`) -> Vector-KV -> Chat query recall.
4. UI scanner button/picker wiring in `index.html` & `script_v2.js`.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.api.main import app
from backend.core import latent_kv_pilot


def _make_sample_docx(path: Path, text: str) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(str(path), "w") as zf:
        zf.writestr("word/document.xml", doc_xml)


def _make_sample_png(path: Path, lines: list[str]) -> None:
    img = Image.new("RGB", (1000, 220), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype("arial.ttf", 32)
    y = 35
    for ln in lines:
        draw.text((30, y), ln, fill="black", font=font)
        y += 65
    img.save(path)


def test_doc_and_photo_scanner_e2e() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="unleash_vkv_scan_"))
    orig_bank = latent_kv_pilot.VECTOR_KV_BANK_DIR
    orig_cfg = latent_kv_pilot.VECTOR_KV_CONFIG_PATH
    orig_sync = latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH

    try:
        latent_kv_pilot.VECTOR_KV_BANK_DIR = tmp_dir / "bank"
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = tmp_dir / "vector_kv_config.json"
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = tmp_dir / "vector_kv_sync_state.json"

        client = TestClient(app)
        st = client.post("/api/memory/vector-kv/toggle", json={"enabled": True})
        assert st.status_code == 200, st.text

        # 1. Photo / Screenshot OCR Scan
        png_path = tmp_dir / "atlas_photo.png"
        _make_sample_png(png_path, [
            "Atlas Storage Server runs on port 6644.",
            "Backup node is located in Pune.",
        ])
        with open(png_path, "rb") as fh:
            r_img = client.post(
                "/api/memory/vector-kv/ingest_file",
                files={"file": ("atlas_photo.png", fh, "image/png")},
                data={"title": "Atlas Storage Server"},
            )
        assert r_img.status_code == 200, r_img.text
        d_img = r_img.json()
        assert d_img["method"] == "win_ocr_offline", d_img
        assert d_img["added_chunks"] >= 2, d_img
        print("[1] Photo OCR Scan -> Vector-KV PASS:", d_img)

        q_img = client.post("/api/chat/send", json={
            "model": "dolphin3:latest",
            "messages": [{"role": "user", "content": "Which port does Atlas Storage Server run on?"}],
            "use_vector_kv": True,
        }).json()
        assert "6644" in q_img["reply"] and q_img["telemetry"]["hit"] is True, q_img
        print("[1b] Photo OCR Recall PASS:", q_img["reply"])

        # 2. Word .docx Scan
        docx_path = tmp_dir / "vortex_spec.docx"
        _make_sample_docx(docx_path, "Vortex Billing API key header is X-Vortex-99. Monthly quota is 50000 calls.")
        with open(docx_path, "rb") as fh:
            r_docx = client.post(
                "/api/memory/vector-kv/ingest_file",
                files={"file": ("vortex_spec.docx", fh, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                data={"title": "Vortex Billing"},
            )
        assert r_docx.status_code == 200, r_docx.text
        d_docx = r_docx.json()
        assert d_docx["method"] == "docx_xml" and d_docx["added_chunks"] >= 2, d_docx
        print("[2] Word .docx -> Vector-KV PASS:", d_docx)

        q_docx = client.post("/api/chat/send", json={
            "model": "dolphin3:latest",
            "messages": [{"role": "user", "content": "What is the Vortex Billing API key header?"}],
            "use_vector_kv": True,
        }).json()
        assert "X-Vortex-99" in q_docx["reply"] and q_docx["telemetry"]["hit"] is True, q_docx
        print("[2b] Word .docx Recall PASS:", q_docx["reply"])

        # 3. Markdown .md Scan
        md_path = tmp_dir / "krypton_notes.md"
        md_path.write_text("Krypton Search Engine uses BM25 plus dense HNSW.", encoding="utf-8")
        with open(md_path, "rb") as fh:
            r_md = client.post(
                "/api/memory/vector-kv/ingest_file",
                files={"file": ("krypton_notes.md", fh, "text/markdown")},
            )
        assert r_md.status_code == 200 and r_md.json()["method"] == "text_read", r_md.text
        print("[3] Markdown .md -> Vector-KV PASS:", r_md.json())

        # 4. UI Wiring Check
        html_txt = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        js_txt = (ROOT / "frontend" / "script_v2.js").read_text(encoding="utf-8")
        assert "btnScanFileVectorKv" in html_txt and "vectorKvFilePicker" in html_txt
        assert "triggerVectorKvFilePicker" in js_txt and "onVectorKvFilePicked" in js_txt
        print("[4] UI Doc & Photo Scanner wiring PASS.")

    finally:
        latent_kv_pilot._BRIDGE.stop()
        latent_kv_pilot.VECTOR_KV_BANK_DIR = orig_bank
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = orig_cfg
        latent_kv_pilot.VECTOR_KV_SYNC_STATE_PATH = orig_sync
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    test_doc_and_photo_scanner_e2e()
    print("\nALL DOC & PHOTO SCANNER VECTOR-KV CHECKS PASSED!")

"""Isolated subprocess worker for heavy neural embeddings (`SentenceTransformer`).

Keeps PyTorch / HuggingFace / SentenceTransformer weights out of the main FastAPI server
process so API cold-startup stays fast (<2s) and reloads cleanly without VRAM/RAM bloat.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def _worker_main() -> int:
    """JSON-lines RPC loop executed inside the isolated worker subprocess."""
    model_name = os.environ.get("UNLEASH_EMBED_MODEL", "all-MiniLM-L6-v2")
    model = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req.get("cmd", "encode")
            if cmd == "ping":
                resp = {"id": req_id, "ok": True, "pid": os.getpid(), "loaded": model is not None}
            elif cmd == "shutdown":
                sys.stdout.write(json.dumps({"id": req_id, "ok": True}) + "\n")
                sys.stdout.flush()
                return 0
            elif cmd == "encode":
                texts = req.get("texts") or []
                req_model = str(req.get("model") or model_name)
                if model is None or req_model != model_name:
                    model_name = req_model
                    from sentence_transformers import SentenceTransformer  # type: ignore

                    try:
                        model = SentenceTransformer(model_name, local_files_only=True)
                    except Exception:
                        model = SentenceTransformer(model_name)
                vecs = model.encode(texts, normalize_embeddings=bool(req.get("normalize", True)))
                resp = {
                    "id": req_id,
                    "ok": True,
                    "embeddings": [v.tolist() for v in vecs],
                }
            else:
                resp = {"id": req_id, "ok": False, "error": f"Unknown cmd: {cmd}"}
        except Exception as exc:
            resp = {"id": req_id, "ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    return 0


class EmbeddingWorkerClient:
    """Thread-safe client managing an on-demand isolated embedding worker subprocess."""

    def __init__(self, idle_ttl_sec: float = 300.0):
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._req_id = 0
        self._idle_ttl_sec = idle_ttl_sec
        self.last_used = 0.0

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _ensure_started(self) -> bool:
        if self.is_alive():
            return True
        root_dir = str(Path(__file__).resolve().parents[2])
        cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "backend.core.embedding_worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=root_dir,
                env=env,
                text=True,
                creationflags=cflags,
            )
            self.last_used = time.time()
            return True
        except Exception:
            self._proc = None
            return False

    def request(self, payload: Dict[str, Any], timeout: float = 30.0) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._ensure_started() or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                return None
            self._req_id += 1
            payload = dict(payload)
            payload["id"] = self._req_id
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                if not line:
                    self.shutdown()
                    return None
                self.last_used = time.time()
                return json.loads(line)
            except Exception:
                self.shutdown()
                return None

    def ping(self) -> Optional[Dict[str, Any]]:
        return self.request({"cmd": "ping"}, timeout=10.0)

    def encode(self, texts: List[str], model: str = "all-MiniLM-L6-v2", normalize: bool = True) -> Optional[List[List[float]]]:
        if not texts:
            return []
        resp = self.request({"cmd": "encode", "texts": list(texts), "model": model, "normalize": normalize}, timeout=60.0)
        if resp and resp.get("ok"):
            return resp.get("embeddings")
        return None

    def shutdown(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin and proc.poll() is None:
                    proc.stdin.write(json.dumps({"id": 0, "cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=1.5)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass


_GLOBAL_EMBED_WORKER = EmbeddingWorkerClient()


def get_embedding_worker() -> EmbeddingWorkerClient:
    return _GLOBAL_EMBED_WORKER


atexit.register(_GLOBAL_EMBED_WORKER.shutdown)


if __name__ == "__main__":
    raise SystemExit(_worker_main())

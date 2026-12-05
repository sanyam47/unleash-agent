"""
Reproducible Research Paper Benchmark Suite for Unleash-Agent Studio.

Evaluates:
1. Vector-KV Neural Memory (Layer-12 Index + Table-Aware Chunking) vs.
   Standard Fixed-Chunk TF-IDF Cosine RAG Baseline across 60 queries:
   - 15 Factual / Internal Config queries
   - 15 Structured Markdown Table queries
   - 15 Personal / Project Entity queries
   - 15 Negative / Out-of-Scope Abstention queries
2. Parameter-Adaptive Frontier Context Compaction (4K vs 32K).
3. Semantic Fast-Path OS Router latency and launch-vs-close safety.

Outputs:
- docs/benchmarks/paper_eval_results.json
- docs/benchmarks/PAPER_BENCHMARK.md
"""

from __future__ import annotations

import json
import math
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import latent_kv_pilot
from backend.core.agent_engine import compact_frontier_messages
from backend.core.fast_path_router import _FAST_OS_INTENT_PROTOS
from backend.core.tool_rag import match_semantic_intent


def _build_corpus() -> Tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
    docs = [
        {
            "id": "doc_cluster",
            "title": "Neon Core Cluster Architecture",
            "text": (
                "The Neon Core Cluster runs on internal port 7799 over gRPC TLS. "
                "The primary maintainer of Neon Core Cluster is Kabir Singh. "
                "Failover replica node Alpha-7 syncs every 12 seconds to /var/lib/neon/wal. "
                "Maximum batch concurrency is capped at 64 workers to protect 6GB VRAM."
            ),
        },
        {
            "id": "doc_voice",
            "title": "Duplex Voice & VAD Calibration Spec",
            "text": (
                "The voice pipeline uses Silero VAD with threshold=0.45 and faster-whisper base INT8 on CPU. "
                "Ambient noise calibration clamps energy bounds between 165 and 360 before Whisper runs. "
                "The no_speech_prob rejection gate is fixed at 0.65. "
                "Hardware duplex barge-in interrupts Windows winmm.dll playback in under 15 milliseconds."
            ),
        },
        {
            "id": "doc_pricing_table",
            "title": "Compute Tier & Hardware Matrix",
            "text": (
                "| Tier | Model Range | Context Cap | VRAM Floor | Relay Mode |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| COMPACT | 1.5B-4B | 4096 | 2.0 GB | Sequential |\n"
                "| BALANCED | 5B-15B | 6144 | 4.2 GB | Sequential |\n"
                "| CLOUD_BALANCED | 16B-70B | 16384 | 12.0 GB | Concurrent |\n"
                "| FRONTIER_ULTRA | 70B+ / Cloud | 32768 | 24.0 GB | Parallel Swarm |\n"
            ),
        },
        {
            "id": "doc_service_table",
            "title": "Internal Microservice Endpoints",
            "text": (
                "| Service Name | Port | Owner | Health Endpoint | Storage Engine |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| VectorKV-Bridge | 8001 | Sanyam | /api/memory/vector-kv/status | Paged FP16 |\n"
                "| GyroHUD-IPC | 19411 | Jarvis-Daemon | /api/daemon/hud/state | Win32 Shared |\n"
                "| Sandbox-Gate | 9104 | Docker-Airgap | /healthz | ReadOnly Overlay |\n"
                "| Telemetry-Watchdog | 8001 | Ambient-Loop | /api/daemon/watchdog/status | RingBuffer |\n"
            ),
        },
        {
            "id": "doc_personal",
            "title": "Local Workstation & Project Notes",
            "text": (
                "Project Zephyr uses SQLite WAL mode at C:/data/zephyr_index.db with 384-d embeddings. "
                "The KG + recall vector threshold is set to 0.80 so internal entities bypass web search. "
                "Backup snapshots are stored under .snapshots with 3-pass surgical diff rollback. "
                "The developer workstation GPU is an NVIDIA GeForce RTX 3050 6GB Laptop GPU."
            ),
        },
    ]

    queries: List[Dict[str, Any]] = [
        # 15 Factual / Internal Config queries
        {"q": "What port does Neon Core Cluster run on?", "cat": "factual", "expect": "7799"},
        {"q": "Who is the maintainer of Neon Core Cluster?", "cat": "factual", "expect": "Kabir Singh"},
        {"q": "Where does failover replica Alpha-7 sync WAL files?", "cat": "factual", "expect": "/var/lib/neon/wal"},
        {"q": "What is the maximum batch concurrency for Neon Core Cluster?", "cat": "factual", "expect": "64"},
        {"q": "What Silero VAD threshold is used in the voice pipeline?", "cat": "factual", "expect": "0.45"},
        {"q": "What energy bounds are clamped during ambient noise calibration?", "cat": "factual", "expect": "165"},
        {"q": "What is the no_speech_prob rejection gate value?", "cat": "factual", "expect": "0.65"},
        {"q": "How fast does winmm.dll duplex barge-in interrupt playback?", "cat": "factual", "expect": "15"},
        {"q": "Which Whisper model size and quantization runs on CPU?", "cat": "factual", "expect": "INT8"},
        {"q": "How often does Alpha-7 sync to WAL?", "cat": "factual", "expect": "12 seconds"},
        {"q": "What protocol does Neon Core Cluster use on port 7799?", "cat": "factual", "expect": "gRPC"},
        {"q": "Which DLL handles hardware duplex barge-in on Windows?", "cat": "factual", "expect": "winmm.dll"},
        {"q": "What is the upper energy clamp for ambient noise calibration?", "cat": "factual", "expect": "360"},
        {"q": "What happens if batch concurrency exceeds 64 workers?", "cat": "factual", "expect": "6GB VRAM"},
        {"q": "Which VAD engine runs before faster-whisper?", "cat": "factual", "expect": "Silero"},

        # 15 Structured Table queries
        {"q": "What is the context cap for the COMPACT tier?", "cat": "table", "expect": "4096"},
        {"q": "Which tier has a 6144 context cap and 4.2 GB VRAM floor?", "cat": "table", "expect": "BALANCED"},
        {"q": "What relay mode does FRONTIER_ULTRA use?", "cat": "table", "expect": "Parallel Swarm"},
        {"q": "What is the VRAM floor for CLOUD_BALANCED?", "cat": "table", "expect": "12.0 GB"},
        {"q": "Which model range maps to the BALANCED tier?", "cat": "table", "expect": "5B-15B"},
        {"q": "What port does GyroHUD-IPC listen on?", "cat": "table", "expect": "19411"},
        {"q": "Who owns the Sandbox-Gate microservice?", "cat": "table", "expect": "Docker-Airgap"},
        {"q": "What is the health endpoint for VectorKV-Bridge?", "cat": "table", "expect": "/api/memory/vector-kv/status"},
        {"q": "Which storage engine does VectorKV-Bridge use?", "cat": "table", "expect": "Paged FP16"},
        {"q": "What storage engine does Telemetry-Watchdog use?", "cat": "table", "expect": "RingBuffer"},
        {"q": "Which service runs on port 9104?", "cat": "table", "expect": "Sandbox-Gate"},
        {"q": "What is the health endpoint for GyroHUD-IPC?", "cat": "table", "expect": "/api/daemon/hud/state"},
        {"q": "What is the context cap for FRONTIER_ULTRA?", "cat": "table", "expect": "32768"},
        {"q": "Which tier covers 1.5B-4B models?", "cat": "table", "expect": "COMPACT"},
        {"q": "Who is the owner of VectorKV-Bridge?", "cat": "table", "expect": "Sanyam"},

        # 15 Personal / Project Entity queries
        {"q": "Where is Project Zephyr SQLite database stored?", "cat": "entity", "expect": "zephyr_index.db"},
        {"q": "What embedding dimension does Project Zephyr use?", "cat": "entity", "expect": "384-d"},
        {"q": "What is the KG plus recall vector threshold?", "cat": "entity", "expect": "0.80"},
        {"q": "Why is the KG threshold set to 0.80?", "cat": "entity", "expect": "bypass web search"},
        {"q": "Where are backup snapshots stored?", "cat": "entity", "expect": ".snapshots"},
        {"q": "Which diff method is used for snapshot rollback?", "cat": "entity", "expect": "3-pass surgical diff"},
        {"q": "What GPU is installed on the developer workstation?", "cat": "entity", "expect": "RTX 3050"},
        {"q": "How much VRAM does the developer workstation GPU have?", "cat": "entity", "expect": "6GB"},
        {"q": "Which SQLite journal mode does Project Zephyr use?", "cat": "entity", "expect": "WAL"},
        {"q": "Who maintains Neon Core Cluster?", "cat": "entity", "expect": "Kabir Singh"},
        {"q": "Which port does Sandbox-Gate bind?", "cat": "entity", "expect": "9104"},
        {"q": "Which endpoint reports Telemetry-Watchdog status?", "cat": "entity", "expect": "/api/daemon/watchdog/status"},
        {"q": "What is the VRAM floor for COMPACT tier?", "cat": "entity", "expect": "2.0 GB"},
        {"q": "What relay mode does CLOUD_BALANCED use?", "cat": "entity", "expect": "Concurrent"},
        {"q": "Which service uses Win32 Shared storage?", "cat": "entity", "expect": "GyroHUD-IPC"},

        # 15 Negative / Out-of-Scope Abstention queries (must NOT match any fact)
        {"q": "What is the capital of Paraguay in South America?", "cat": "negative", "expect": None},
        {"q": "What port does FakeGalaxy999 quantum router use?", "cat": "negative", "expect": None},
        {"q": "Who won the 2022 FIFA World Cup golden boot?", "cat": "negative", "expect": None},
        {"q": "What is the recipe for sourdough focaccia bread?", "cat": "negative", "expect": None},
        {"q": "What is the stock ticker price of Acme Robotics?", "cat": "negative", "expect": None},
        {"q": "Which airline operates flight AZ-9941 to Rome?", "cat": "negative", "expect": None},
        {"q": "What is the boiling point of liquid nitrogen in Kelvin?", "cat": "negative", "expect": None},
        {"q": "Who directed the 1994 film Pulp Fiction?", "cat": "negative", "expect": None},
        {"q": "What is the API key for Stripe production billing?", "cat": "negative", "expect": None},
        {"q": "How many moons orbit planet Neptune?", "cat": "negative", "expect": None},
        {"q": "What is the Kubernetes pod CIDR on cluster Orion-Z?", "cat": "negative", "expect": None},
        {"q": "Which PostgreSQL version does BillingLedger-V9 run?", "cat": "negative", "expect": None},
        {"q": "What is the Bluetooth MAC address of my keyboard?", "cat": "negative", "expect": None},
        {"q": "Who is the CEO of Starship Dynamics Corp?", "cat": "negative", "expect": None},
        {"q": "What TLS cipher suite does MercuryProxy-88 enforce?", "cat": "negative", "expect": None},
    ]
    return docs, queries


def _fixed_chunk_rag_index(docs: List[Dict[str, str]], chunk_chars: int = 240, overlap: int = 40):
    from sklearn.feature_extraction.text import TfidfVectorizer
    chunks: List[str] = []
    for d in docs:
        txt = f"{d['title']}\n{d['text']}"
        step = max(60, chunk_chars - overlap)
        for i in range(0, len(txt), step):
            seg = txt[i : i + chunk_chars].strip()
            if seg:
                chunks.append(seg)
    vec = TfidfVectorizer(ngram_range=(1, 2), lowercase=True)
    mat = vec.fit_transform(chunks)
    return chunks, vec, mat


def _fixed_chunk_rag_query(
    question: str,
    chunks: List[str],
    vec: Any,
    mat: Any,
    top_k: int = 3,
    min_score: float = 0.12,
) -> Dict[str, Any]:
    from sklearn.metrics.pairwise import cosine_similarity
    q_vec = vec.transform([question])
    sims = cosine_similarity(q_vec, mat)[0]
    ranked = sorted(enumerate(sims), key=lambda x: x[1], reverse=True)[:top_k]
    hits = [chunks[idx] for idx, sc in ranked if sc >= min_score]
    return {
        "hit": bool(hits),
        "top_score": float(ranked[0][1]) if ranked else 0.0,
        "chunks": hits,
    }


def run_benchmark() -> Dict[str, Any]:
    tmp_dir = Path(tempfile.mkdtemp(prefix="unleash_paper_bench_"))
    orig_bank = latent_kv_pilot.VECTOR_KV_BANK_DIR
    orig_cfg = latent_kv_pilot.VECTOR_KV_CONFIG_PATH

    try:
        latent_kv_pilot.VECTOR_KV_BANK_DIR = tmp_dir / "kv_bank"
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = tmp_dir / "vector_kv_config.json"

        docs, queries = _build_corpus()

        # 1. Ingest into Vector-KV
        t_vkv_ing0 = time.perf_counter()
        latent_kv_pilot.set_vector_kv_enabled(True)
        for d in docs:
            latent_kv_pilot.ingest_document_to_vector_kv(title=d["title"], text=d["text"], doc_id=d["id"])
        vkv_ingest_ms = (time.perf_counter() - t_vkv_ing0) * 1000.0

        # 2. Ingest into Standard Fixed-Chunk TF-IDF RAG Baseline
        t_rag_ing0 = time.perf_counter()
        rag_chunks, rag_vec, rag_mat = _fixed_chunk_rag_index(docs)
        rag_ingest_ms = (time.perf_counter() - t_rag_ing0) * 1000.0

        # Warmup 1 call so model/worker startup isn't counted in steady-state query latency
        latent_kv_pilot.retrieve_vector_kv_slots("What port does Neon Core Cluster run on?", top_k=3)

        vkv_stats = {"tp_top1": 0, "tp_top3": 0, "tn": 0, "pos_total": 0, "neg_total": 0, "lat_ms": [], "ctx_chars": []}
        rag_stats = {"tp_top1": 0, "tp_top3": 0, "tn": 0, "pos_total": 0, "neg_total": 0, "lat_ms": [], "ctx_chars": []}
        per_cat: Dict[str, Dict[str, int]] = {}

        for item in queries:
            q = item["q"]
            cat = item["cat"]
            expect = item["expect"]
            per_cat.setdefault(cat, {"total": 0, "vkv_pass": 0, "rag_pass": 0})
            per_cat[cat]["total"] += 1

            # Vector-KV retrieval
            t0 = time.perf_counter()
            vres = latent_kv_pilot.retrieve_vector_kv_slots(q, top_k=3)
            v_ms = (time.perf_counter() - t0) * 1000.0
            vkv_stats["lat_ms"].append(v_ms)
            v_facts = [str(m.get("fact") or "") for m in (vres.get("matched_facts") or [])]
            vkv_stats["ctx_chars"].append(len(vres.get("context_block") or ""))

            # TF-IDF RAG retrieval
            t1 = time.perf_counter()
            rres = _fixed_chunk_rag_query(q, rag_chunks, rag_vec, rag_mat, top_k=3)
            r_ms = (time.perf_counter() - t1) * 1000.0
            rag_stats["lat_ms"].append(r_ms)
            r_chunks = rres.get("chunks") or []
            rag_stats["ctx_chars"].append(sum(len(c) for c in r_chunks))

            if expect is None:
                vkv_stats["neg_total"] += 1
                rag_stats["neg_total"] += 1
                if not vres.get("hit"):
                    vkv_stats["tn"] += 1
                    per_cat[cat]["vkv_pass"] += 1
                if not rres.get("hit"):
                    rag_stats["tn"] += 1
                    per_cat[cat]["rag_pass"] += 1
            else:
                vkv_stats["pos_total"] += 1
                rag_stats["pos_total"] += 1
                exp_l = expect.lower()
                if v_facts and exp_l in v_facts[0].lower():
                    vkv_stats["tp_top1"] += 1
                if any(exp_l in f.lower() for f in v_facts):
                    vkv_stats["tp_top3"] += 1
                    per_cat[cat]["vkv_pass"] += 1
                if r_chunks and exp_l in r_chunks[0].lower():
                    rag_stats["tp_top1"] += 1
                if any(exp_l in c.lower() for c in r_chunks):
                    rag_stats["tp_top3"] += 1
                    per_cat[cat]["rag_pass"] += 1

        # 3. Parameter-Adaptive Compaction Ablation (4K vs 32K)
        msgs = [{"role": "system", "content": "System " * 40}, {"role": "user", "content": "Inspect and fix repo"}]
        steps = []
        for i in range(1, 11):
            msgs.append({"role": "assistant", "content": f"Thought: Step {i}\nAction: read_file({{\"file_path\": \"mod{i}.py\"}})"})
            msgs.append({"role": "user", "content": "line content " * 220})
            steps.append({"step": i, "action": "read_file", "args": {"file_path": f"mod{i}.py"}, "status": "success"})

        raw_chars = sum(len(m["content"]) for m in msgs)
        c32 = compact_frontier_messages(msgs, context_window=32768, steps=steps, project_name="bench")
        c4 = compact_frontier_messages(msgs, context_window=4096, steps=steps, project_name="bench")
        c32_chars = sum(len(m["content"]) for m in c32)
        c4_chars = sum(len(m["content"]) for m in c4)

        # 4. Semantic Fast-Path Router Safety & Latency
        router_cases = [
            ("launch chrome", "launch_app"),
            ("close whatsapp", None),
            ("close the whatsapp", None),
            ("what time is it right now", "time_check"),
            ("mute speaker volume", "volume_mute"),
        ]
        router_pass = 0
        router_lats: List[float] = []
        for q, expected_intent in router_cases:
            rt0 = time.perf_counter()
            sem = match_semantic_intent(q, _FAST_OS_INTENT_PROTOS, min_score=0.56, min_margin=0.07)
            router_lats.append((time.perf_counter() - rt0) * 1000.0)
            got = sem[0] if sem else None
            if got == expected_intent:
                router_pass += 1

        def _pct(vals: List[float], p: float) -> float:
            s = sorted(vals)
            idx = min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))
            return round(s[idx], 2)

        n_total = len(queries)
        vkv_overall = round((vkv_stats["tp_top3"] + vkv_stats["tn"]) / n_total * 100.0, 2)
        rag_overall = round((rag_stats["tp_top3"] + rag_stats["tn"]) / n_total * 100.0, 2)

        results = {
            "corpus_docs": len(docs),
            "total_queries": n_total,
            "vector_kv": {
                "ingest_ms": round(vkv_ingest_ms, 2),
                "recall_at_1_pct": round(vkv_stats["tp_top1"] / vkv_stats["pos_total"] * 100.0, 2),
                "recall_at_3_pct": round(vkv_stats["tp_top3"] / vkv_stats["pos_total"] * 100.0, 2),
                "abstention_pct": round(vkv_stats["tn"] / vkv_stats["neg_total"] * 100.0, 2),
                "overall_accuracy_pct": vkv_overall,
                "latency_mean_ms": round(statistics.mean(vkv_stats["lat_ms"]), 2),
                "latency_p50_ms": _pct(vkv_stats["lat_ms"], 0.50),
                "latency_p95_ms": _pct(vkv_stats["lat_ms"], 0.95),
                "avg_context_chars": round(statistics.mean(vkv_stats["ctx_chars"]), 1),
            },
            "tfidf_rag_baseline": {
                "ingest_ms": round(rag_ingest_ms, 2),
                "recall_at_1_pct": round(rag_stats["tp_top1"] / rag_stats["pos_total"] * 100.0, 2),
                "recall_at_3_pct": round(rag_stats["tp_top3"] / rag_stats["pos_total"] * 100.0, 2),
                "abstention_pct": round(rag_stats["tn"] / rag_stats["neg_total"] * 100.0, 2),
                "overall_accuracy_pct": rag_overall,
                "latency_mean_ms": round(statistics.mean(rag_stats["lat_ms"]), 2),
                "latency_p50_ms": _pct(rag_stats["lat_ms"], 0.50),
                "latency_p95_ms": _pct(rag_stats["lat_ms"], 0.95),
                "avg_context_chars": round(statistics.mean(rag_stats["ctx_chars"]), 1),
            },
            "per_category": per_cat,
            "adaptive_compaction": {
                "raw_chars": raw_chars,
                "context_32k_chars": c32_chars,
                "context_4k_chars": c4_chars,
                "compression_reduction_pct": round((1.0 - (c4_chars / raw_chars)) * 100.0, 2),
            },
            "semantic_router": {
                "cases_passed": router_pass,
                "cases_total": len(router_cases),
                "mean_latency_ms": round(statistics.mean(router_lats), 2),
            },
        }
        return results
    finally:
        latent_kv_pilot.VECTOR_KV_BANK_DIR = orig_bank
        latent_kv_pilot.VECTOR_KV_CONFIG_PATH = orig_cfg
        shutil.rmtree(tmp_dir, ignore_errors=True)


def write_reports(results: Dict[str, Any]) -> None:
    out_dir = ROOT / "docs" / "benchmarks"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "paper_eval_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    v = results["vector_kv"]
    r = results["tfidf_rag_baseline"]
    c = results["adaptive_compaction"]
    s = results["semantic_router"]

    lines = [
        "# Unleash-Agent Research Paper Benchmark Report",
        "",
        f"Evaluated on **{results['corpus_docs']} multi-format documents** (architecture specs, voice calibration, Markdown tables, workstation notes) and **{results['total_queries']} queries** (15 factual, 15 structured table, 15 entity, 15 negative abstention).",
        "",
        "## 1. Vector-KV vs. Standard Fixed-Chunk TF-IDF RAG Baseline",
        "",
        "| Metric | Standard TF-IDF RAG | **Vector-KV (Unleash)** |",
        "| :--- | :---: | :---: |",
        f"| **Recall@1 (%)** | {r['recall_at_1_pct']}% | **{v['recall_at_1_pct']}%** |",
        f"| **Recall@3 (%)** | {r['recall_at_3_pct']}% | **{v['recall_at_3_pct']}%** |",
        f"| **Negative Abstention (%)** | {r['abstention_pct']}% | **{v['abstention_pct']}%** |",
        f"| **Overall Accuracy (%)** | {r['overall_accuracy_pct']}% | **{v['overall_accuracy_pct']}%** |",
        f"| **Query Latency P50 / P95 (ms)** | {r['latency_p50_ms']} / {r['latency_p95_ms']} ms | {v['latency_p50_ms']} / {v['latency_p95_ms']} ms |",
        f"| **Avg Prompt Context Overhead (chars)** | {r['avg_context_chars']} | **{v['avg_context_chars']}** |",
        "",
        "### Per-Category Breakdown (15 queries each)",
        "",
        "| Category | TF-IDF RAG | **Vector-KV** |",
        "| :--- | :---: | :---: |",
    ]
    for cat, stats in results["per_category"].items():
        lines.append(f"| `{cat}` | {stats['rag_pass']}/{stats['total']} | **{stats['vkv_pass']}/{stats['total']}** |")

    lines.extend([
        "",
        "## 2. Parameter-Adaptive Context Compaction (`4K` vs `32K`)",
        "",
        f"- **Raw 10-step history:** `{c['raw_chars']}` chars",
        f"- **`32K` Frontier budget:** `{c['context_32k_chars']}` chars (preserved verbatim)",
        f"- **`4K` Compact budget:** `{c['context_4k_chars']}` chars (**{c['compression_reduction_pct']}% reduction** while retaining system, user, and plan summary)",
        "",
        "## 3. Semantic Fast-Path Router Safety & Latency",
        "",
        f"- **Routing safety (`launch` vs `close` vs `time` vs `mute`):** `{s['cases_passed']}/{s['cases_total']}` passed",
        f"- **Mean semantic classification latency:** `{s['mean_latency_ms']} ms`",
        "",
        "Reproduce with:",
        "```bash",
        "python backend/tests/benchmark_paper_eval.py",
        "```",
    ])
    (out_dir / "PAPER_BENCHMARK.md").write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    res = run_benchmark()
    write_reports(res)
    print(json.dumps(res, indent=2))

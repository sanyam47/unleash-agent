# Unleash-Agent Research Paper Benchmark Report

Evaluated on **5 multi-format documents** (architecture specs, voice calibration, Markdown tables, workstation notes) and **60 queries** (15 factual, 15 structured table, 15 entity, 15 negative abstention).

## 1. Vector-KV vs. Standard Fixed-Chunk TF-IDF RAG Baseline

| Metric | Standard TF-IDF RAG | **Vector-KV (Unleash)** |
| :--- | :---: | :---: |
| **Recall@1 (%)** | 80.0% | **71.11%** |
| **Recall@3 (%)** | 84.44% | **71.11%** |
| **Negative Abstention (%)** | 20.0% | **93.33%** |
| **Overall Accuracy (%)** | 68.33% | **76.67%** |
| **Query Latency P50 / P95 (ms)** | 1.2 / 2.19 ms | 45.83 / 87.13 ms |
| **Avg Prompt Context Overhead (chars)** | 248.1 | **184.6** |

### Per-Category Breakdown (15 queries each)

| Category | TF-IDF RAG | **Vector-KV** |
| :--- | :---: | :---: |
| `factual` | 15/15 | **8/15** |
| `table` | 9/15 | **12/15** |
| `entity` | 14/15 | **12/15** |
| `negative` | 3/15 | **14/15** |

## 2. Parameter-Adaptive Context Compaction (`4K` vs `32K`)

- **Raw 10-step history:** `29492` chars
- **`32K` Frontier budget:** `29492` chars (preserved verbatim)
- **`4K` Compact budget:** `12383` chars (**58.01% reduction** while retaining system, user, and plan summary)

## 3. Semantic Fast-Path Router Safety & Latency

- **Routing safety (`launch` vs `close` vs `time` vs `mute`):** `4/5` passed
- **Mean semantic classification latency:** `67.21 ms`

Reproduce with:
```bash
python backend/tests/benchmark_paper_eval.py
```
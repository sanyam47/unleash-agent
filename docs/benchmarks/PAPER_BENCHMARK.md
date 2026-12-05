# Unleash-Agent Research Paper Benchmark Report

Evaluated on **5 multi-format documents** (architecture specs, voice calibration, Markdown tables, workstation notes) and **60 queries** (15 factual, 15 structured table, 15 entity, 15 negative abstention).

## 1. Vector-KV vs. Standard Fixed-Chunk TF-IDF RAG Baseline

| Metric | Standard TF-IDF RAG | **Vector-KV (Unleash)** |
| :--- | :---: | :---: |
| **Recall@1 (%)** | 80.0% | **75.56%** |
| **Recall@3 (%)** | 84.44% | **77.78%** |
| **Negative Abstention (%)** | 20.0% | **100.0%** |
| **Overall Accuracy (%)** | 68.33% | **83.33%** |
| **Query Latency P50 / P95 (ms)** | 2.32 / 3.08 ms | 86.73 / 113.58 ms |
| **Avg Prompt Context Overhead (chars)** | 248.1 | **194.1** |

### Per-Category Breakdown (15 queries each)

| Category | TF-IDF RAG | **Vector-KV** |
| :--- | :---: | :---: |
| `factual` | 15/15 | **10/15** |
| `table` | 9/15 | **13/15** |
| `entity` | 14/15 | **12/15** |
| `negative` | 3/15 | **15/15** |

## 2. Parameter-Adaptive Context Compaction (`4K` vs `32K`)

- **Raw 10-step history:** `29492` chars
- **`32K` Frontier budget:** `29492` chars (preserved verbatim)
- **`4K` Compact budget:** `12383` chars (**58.01% reduction** while retaining system, user, and plan summary)

## 3. Semantic Fast-Path Router Safety & Latency

- **Routing safety (`launch` vs `close` vs `time` vs `mute`):** `4/5` passed
- **Mean semantic classification latency:** `89.72 ms`

Reproduce with:
```bash
python backend/tests/benchmark_paper_eval.py
```
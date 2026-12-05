"""Phase 1.5 Scale & Margin Stress Test:
1. Measures widened Known vs Unknown cosine similarity gap (fixing tight 0.983 ceiling)
2. Tests Unseen Paraphrases BEFORE repair vs AFTER repair
3. Inserts 1,000 compositional facts into Frozen-Core HybridVectorLLM
4. Measures insertion time, per-query lookup latency, accuracy at 1,000 slots, and Math retention
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.data.synthetic_benchmark import Sample
from src.eval_and_repair import eval_hybrid
from src.train import train_models


def build_1000_scale_facts() -> List[Sample]:
    """Generates 1,000 distinct post-training facts & year collisions using base vocab digits."""
    facts: List[Sample] = []
    # 500 project budgets: project 100..599 -> $1100..$1599 (unseen numeric compositions)
    for idx in range(100, 600):
        facts.append(Sample(
            prompt=f"budget of project {idx}",
            answer=f"${1000 + idx}",
            task_type="continual",
            slot_hint=f"scale_budget_{idx}",
            metadata={"entity": f"project_{idx}", "attr": "budget"},
        ))
    # 250 service ports: port of service 100..349 -> 5100..5349
    for idx in range(100, 350):
        facts.append(Sample(
            prompt=f"port of postgres {idx}",
            answer=f"{5000 + idx}",
            task_type="continual",
            slot_hint=f"scale_port_{idx}",
            metadata={"entity": f"postgres_{idx}", "attr": "port"},
        ))
    # 125 entity+year collision pairs (250 facts): apexcorp 100..224 in 2020 vs 2026
    for idx in range(100, 225):
        facts.append(Sample(
            prompt=f"ceo of apexcorp {idx} in 2020",
            answer=f"{2000 + idx}",
            task_type="continual",
            slot_hint=f"scale_ceo20_{idx}",
            metadata={"entity": f"apexcorp_{idx}", "year": "2020"},
        ))
        facts.append(Sample(
            prompt=f"ceo of apexcorp {idx} in 2026",
            answer=f"{7000 + idx}",
            task_type="continual",
            slot_hint=f"scale_ceo26_{idx}",
            metadata={"entity": f"apexcorp_{idx}", "year": "2026"},
        ))
    assert len(facts) == 1000
    return facts


def run_scale_test() -> None:
    bundle = train_models(epochs=30, batch_size=64, lr=3e-3, seed=42, train_dense=False)
    hybrid = bundle["hybrid"]
    tok = bundle["tok"]
    splits = bundle["splits"]
    slot_registry: Dict[str, int] = bundle["slot_registry"]

    print("\n" + "=" * 74)
    print("PHASE 1.5 TEST 1: COSINE MARGIN & BEFORE-REPAIR PARAPHRASE ACCURACY")
    print("=" * 74)

    known_sims = []
    for s in splits["facts_eval"] + splits["collision_eval"] + splits["polysemy_eval"]:
        _, info = hybrid.generate_answer(
            tok.encode_prompt(s.prompt), tok.eos_id, query_metadata=s.metadata, use_abstention=False, prefer_dynamic_only=True
        )
        known_sims.append(info["max_sim"])
    unk_sims = []
    for s in splits["unknown_eval"]:
        _, info = hybrid.generate_answer(
            tok.encode_prompt(s.prompt), tok.eos_id, use_abstention=False, prefer_dynamic_only=True
        )
        unk_sims.append(info["max_sim"])

    min_known = min(known_sims)
    max_unk = max(unk_sims)
    gap = min_known - max_unk
    print(f"Known min_sim={min_known:.3f} | Unknown max_sim={max_unk:.3f} | Margin Gap={gap:.3f} | Calibrated min_sim={hybrid.mem_bank.min_sim:.3f}")

    para_before = eval_hybrid(hybrid, splits["unseen_paraphrase_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    unk_eval = eval_hybrid(hybrid, splits["unknown_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    print(f"Unknown Abstention Rate: {unk_eval['acc']:.1f}%")
    print(f"Unseen Paraphrases BEFORE repair: {para_before['acc']:.1f}% ({len(para_before['failures'])} failed)")

    for s, pred, info in para_before["failures"]:
        target_sid = slot_registry.get(s.slot_hint or "")
        if target_sid is not None:
            hybrid.repair("add_alias_key", prompt_ids=tok.encode_prompt(s.prompt), target_slot_id=target_sid)
    para_after = eval_hybrid(hybrid, splits["unseen_paraphrase_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    print(f"Unseen Paraphrases AFTER  repair: {para_after['acc']:.1f}%")

    print("\n" + "=" * 74)
    print("PHASE 1.5 TEST 2: 1,000-FACT FROZEN-CORE SCALE STRESS TEST")
    print("=" * 74)
    hybrid.freeze_core()
    scale_facts = build_1000_scale_facts()

    t_ins0 = time.perf_counter()
    for s in scale_facts:
        sid = hybrid.insert_fact(tok.encode_prompt(s.prompt), tok.encode_answer(s.answer), metadata=s.metadata)
        if s.slot_hint:
            slot_registry[s.slot_hint] = sid
    hybrid.mem_bank.recompute_bank_mean()
    # Keep abstention floor calibrated safely below self-match (1.000) and above mean-centered unknowns
    unk_after = []
    for s in splits["unknown_eval"]:
        _, info = hybrid.generate_answer(
            tok.encode_prompt(s.prompt), tok.eos_id, use_abstention=False, prefer_dynamic_only=True
        )
        unk_after.append(info["max_sim"])
    max_unk_after = max(unk_after) if unk_after else 0.7
    hybrid.mem_bank.min_sim = 0.5 * (1.0 + max_unk_after)
    print(f"Post-1000-slot calibrated min_sim={hybrid.mem_bank.min_sim:.3f} (max_unk={max_unk_after:.3f})")
    ins_total_ms = (time.perf_counter() - t_ins0) * 1000.0

    t_eval0 = time.perf_counter()
    scale_res = eval_hybrid(hybrid, scale_facts, tok, use_abstention=True, prefer_dynamic_only=True)
    eval_total_ms = (time.perf_counter() - t_eval0) * 1000.0

    # Check zero regression on original facts, polysemy, and math after loading 1,000 new slots!
    old_fact_res = eval_hybrid(hybrid, splits["facts_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    poly_res = eval_hybrid(hybrid, splits["polysemy_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    math_res = eval_hybrid(hybrid, splits["math_test"], tok, use_abstention=False)

    print(f"Inserted 1,000 Facts (0 grad steps): {ins_total_ms:.1f}ms total ({ins_total_ms / 1000.0:.2f}ms/fact)")
    print(f"1,000-Fact Lookup Accuracy         : {scale_res['acc']:.1f}% ({scale_res['correct']}/{scale_res['total']})")
    if scale_res["failures"]:
        ex_s, ex_pred, ex_info = scale_res["failures"][0]
        print(f"  Sample scale failure: '{ex_s.prompt}' expected='{ex_s.answer}' got='{ex_pred}' sim={ex_info['max_sim']:.3f}")
    print(f"Avg Query Latency @ 1,000+ slots   : {eval_total_ms / 1000.0:.2f}ms/query")
    print(f"Old Facts Retention @ 1,000+ slots : {old_fact_res['acc']:.1f}%")
    print(f"Polysemy Retention  @ 1,000+ slots : {poly_res['acc']:.1f}%")
    print(f"Old Math Retention  @ 1,000+ slots : {math_res['acc']:.1f}%")


if __name__ == "__main__":
    run_scale_test()

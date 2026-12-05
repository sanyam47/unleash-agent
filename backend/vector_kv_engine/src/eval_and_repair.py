"""End-to-End Scientific Evaluation:
1. Math Generalization (unseen pairs) + Alpha Gate Routing check
2. Factual QA & Exact Numbers
3. Polysemy Disambiguation (Apple fruit/corp, Bank river/money, Python animal/code)
4. Collision Guard (same entity, 2020 vs 2026)
5. Unknown Abstention (Hallucination prevention)
6. Continual Injection (Frozen Core 0%-forgetting vs Dense Fine-Tuning forgetting)
7. Closed-Loop Eval -> Built-In model.repair() -> Re-Verify
"""

from __future__ import annotations

import copy
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple

import torch
import torch.nn.functional as F

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.data.synthetic_benchmark import Sample, SimpleTokenizer
from src.train import make_batches, train_models


def eval_dense(model, samples: List[Sample], tok: SimpleTokenizer) -> Tuple[float, List[Tuple[Sample, str]]]:
    correct = 0
    failures: List[Tuple[Sample, str]] = []
    for s in samples:
        p_ids = tok.encode_prompt(s.prompt)
        gen = model.generate_answer(p_ids, tok.eos_id, max_new_tokens=8)
        pred = tok.decode(gen).strip()
        if pred == s.answer:
            correct += 1
        else:
            failures.append((s, pred))
    return (100.0 * correct / max(1, len(samples))), failures


def eval_hybrid(
    model,
    samples: List[Sample],
    tok: SimpleTokenizer,
    use_abstention: bool = True,
    prefer_dynamic_only: bool = False,
) -> Dict:
    correct = 0
    failures: List[Tuple[Sample, str, Dict]] = []
    alphas: List[float] = []
    sims: List[float] = []
    copy_count = 0
    for s in samples:
        p_ids = tok.encode_prompt(s.prompt)
        # Math tokens should use Core (not dynamic fact lookup), factual/unknown probe dynamic slots with abstention
        is_math = s.task_type == "math"
        gen, info = model.generate_answer(
            p_ids,
            tok.eos_id,
            unknown_word_id=tok.unknown_word_id,
            max_new_tokens=8,
            query_metadata=s.metadata,
            use_abstention=(use_abstention and not is_math),
            prefer_dynamic_only=(prefer_dynamic_only and not is_math),
        )
        pred = tok.decode(gen).strip()
        alphas.append(info["alpha"])
        sims.append(info["max_sim"])
        if info["used_copy"]:
            copy_count += 1
        if pred == s.answer:
            correct += 1
        else:
            failures.append((s, pred, info))
    n = max(1, len(samples))
    return {
        "acc": 100.0 * correct / n,
        "correct": correct,
        "total": len(samples),
        "failures": failures,
        "alpha_mean": sum(alphas) / n,
        "sim_mean": sum(sims) / n,
        "copy_rate": 100.0 * copy_count / n,
    }


def fine_tune_dense_continual(dense, continual_samples: List[Sample], tok: SimpleTokenizer, steps: int = 25) -> None:
    """Simulates standard fine-tuning on new facts without replay (shows catastrophic forgetting)."""
    opt = torch.optim.AdamW(dense.parameters(), lr=3e-3, weight_decay=0.01)
    dense.train()
    repeated = continual_samples * 10
    batches = make_batches(repeated, tok, batch_size=32, shuffle=True)
    vocab_size = len(tok.itos)
    dev = next(dense.parameters()).device
    for _ in range(steps):
        for x_b, y_b, _, _ in batches:
            x_b, y_b = x_b.to(dev), y_b.to(dev)
            opt.zero_grad()
            logits = dense(x_b)
            loss = F.cross_entropy(logits.view(-1, vocab_size), y_b.view(-1), ignore_index=-100)
            loss.backward()
            opt.step()


def run_full_benchmark() -> None:
    bundle = train_models(epochs=30, batch_size=64, lr=3e-3, seed=42)
    dense = bundle["dense"]
    hybrid = bundle["hybrid"]
    tok = bundle["tok"]
    splits = bundle["splits"]
    slot_registry = bundle["slot_registry"]

    print("\n" + "=" * 74)
    print("PHASE 1 BENCHMARK: DenseBaselineLLM vs HybridVectorLLM")
    print("=" * 74)

    # 1-5: Core Metrics
    d_math, _ = eval_dense(dense, splits["math_test"], tok)
    h_math = eval_hybrid(hybrid, splits["math_test"], tok, use_abstention=False)

    d_fact, _ = eval_dense(dense, splits["facts_eval"], tok)
    h_fact = eval_hybrid(hybrid, splits["facts_eval"], tok, use_abstention=True, prefer_dynamic_only=True)

    d_poly, _ = eval_dense(dense, splits["polysemy_eval"], tok)
    h_poly = eval_hybrid(hybrid, splits["polysemy_eval"], tok, use_abstention=True, prefer_dynamic_only=True)

    d_col, _ = eval_dense(dense, splits["collision_eval"], tok)
    h_col = eval_hybrid(hybrid, splits["collision_eval"], tok, use_abstention=True, prefer_dynamic_only=True)

    d_unk, d_unk_fail = eval_dense(dense, splits["unknown_eval"], tok)
    h_unk = eval_hybrid(hybrid, splits["unknown_eval"], tok, use_abstention=True, prefer_dynamic_only=True)

    print(f"{'Metric':<30} | {'DenseBaseline':>14} | {'HybridVectorLLM':>15}")
    print("-" * 68)
    print(f"{'Math Generalization (Unseen)':<30} | {d_math:>13.1f}% | {h_math['acc']:>14.1f}%")
    print(f"{'Factual & Exact Numbers':<30} | {d_fact:>13.1f}% | {h_fact['acc']:>14.1f}%")
    print(f"{'Polysemy (Apple/Bank/Python)':<30} | {d_poly:>13.1f}% | {h_poly['acc']:>14.1f}%")
    print(f"{'Entity+Year Collision (20/26)':<30} | {d_col:>13.1f}% | {h_col['acc']:>14.1f}%")
    print(f"{'Unknown Abstention (No Halluc)':<30} | {d_unk:>13.1f}% | {h_unk['acc']:>14.1f}%")
    print("-" * 68)
    print(f"Hybrid Routing Diagnostics -> Math alpha_mean={h_math['alpha_mean']:.3f}, Fact alpha_mean={h_fact['alpha_mean']:.3f}, Fact CopyRate={h_fact['copy_rate']:.1f}%")
    if d_unk_fail:
        print(f"Dense Hallucination Example -> '{d_unk_fail[0][0].prompt}' => '{d_unk_fail[0][1]}' (expected 'unknown')")

    # 6: Continual Learning (Add 6 unseen facts post-training)
    print("\n" + "=" * 74)
    print("CONTINUAL LEARNING TEST (+6 Post-Training Facts, No Replay)")
    print("=" * 74)
    dense_ft = copy.deepcopy(dense)
    fine_tune_dense_continual(dense_ft, splits["continual_facts"], tok, steps=20)
    d_ft_new, _ = eval_dense(dense_ft, splits["continual_facts"], tok)
    d_ft_old_fact, _ = eval_dense(dense_ft, splits["facts_eval"], tok)
    d_ft_old_math, _ = eval_dense(dense_ft, splits["math_test"], tok)

    # Hybrid: Freeze core and insert continual facts into VectorMemoryBank
    hybrid.freeze_core()
    t_ins = time.perf_counter()
    for s in splits["continual_facts"]:
        sid = hybrid.insert_fact(tok.encode_prompt(s.prompt), tok.encode_answer(s.answer), metadata=s.metadata)
        if s.slot_hint:
            slot_registry[s.slot_hint] = sid
    ins_ms = (time.perf_counter() - t_ins) * 1000.0

    h_ft_new = eval_hybrid(hybrid, splits["continual_facts"], tok, use_abstention=True, prefer_dynamic_only=True)
    h_ft_old_fact = eval_hybrid(hybrid, splits["facts_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    h_ft_old_math = eval_hybrid(hybrid, splits["math_test"], tok, use_abstention=False)

    print(f"{'Post-Update Metric':<30} | {'Dense Fine-Tune':>15} | {'Hybrid Frozen-Core':>18}")
    print("-" * 71)
    print(f"{'New Continual Facts':<30} | {d_ft_new:>14.1f}% | {h_ft_new['acc']:>17.1f}%")
    print(f"{'Old Facts Retention':<30} | {d_ft_old_fact:>14.1f}% | {h_ft_old_fact['acc']:>17.1f}%")
    print(f"{'Old Math Retention':<30} | {d_ft_old_math:>14.1f}% | {h_ft_old_math['acc']:>17.1f}%")
    print(f"Hybrid insertion time for {len(splits['continual_facts'])} facts: {ins_ms:.2f}ms (0 gradient steps!)")

    # 7: Closed-Loop Eval -> Diagnose -> Built-in model.repair() -> Re-Verify
    print("\n" + "=" * 74)
    print("CLOSED-LOOP EVAL & BUILT-IN SELF-REPAIR (model.repair)")
    print("=" * 74)

    # 7A: Unseen Paraphrases (False Negatives fixed by add_alias_key)
    para_before = eval_hybrid(hybrid, splits["unseen_paraphrase_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    print(f"Paraphrase Eval BEFORE repair: {para_before['acc']:.1f}% ({len(para_before['failures'])} failed)")

    for s, pred, info in para_before["failures"]:
        target_sid = slot_registry.get(s.slot_hint or "")
        if target_sid is not None:
            hybrid.repair("add_alias_key", prompt_ids=tok.encode_prompt(s.prompt), target_slot_id=target_sid)
            print(f"  [Self-Repair: add_alias_key] Bound paraphrase '{s.prompt}' -> slot #{target_sid} ('{s.answer}')")

    para_after = eval_hybrid(hybrid, splits["unseen_paraphrase_eval"], tok, use_abstention=True, prefer_dynamic_only=True)
    print(f"Paraphrase Eval AFTER  repair: {para_after['acc']:.1f}%")

    # 7B: Stale / Outdated Fact Value Patch (patch_slot)
    stale_prompt = Sample("budget of project alpha", "$5999", "fact", "budget_alpha", {"entity": "alpha", "attr": "budget"})
    before_patch = eval_hybrid(hybrid, [stale_prompt], tok, use_abstention=True, prefer_dynamic_only=True)
    alpha_sid = slot_registry["budget_alpha"]
    hybrid.repair("patch_slot", slot_id=alpha_sid, answer_ids=tok.encode_answer("$5999"))
    after_patch = eval_hybrid(hybrid, [stale_prompt], tok, use_abstention=True, prefer_dynamic_only=True)
    print(f"Stale Fact Patch ('$4520' -> '$5999'): BEFORE={before_patch['acc']:.1f}% -> AFTER={after_patch['acc']:.1f}%")

    # Verify zero regression on Math & Other Facts after all repairs
    post_math = eval_hybrid(hybrid, splits["math_test"], tok, use_abstention=False)
    print(f"Post-Repair Math Retention: {post_math['acc']:.1f}% (vs baseline {h_math['acc']:.1f}%)")


if __name__ == "__main__":
    run_full_benchmark()

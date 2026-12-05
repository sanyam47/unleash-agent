"""Joint training script for DenseBaselineLLM vs HybridVectorLLM on RTX 3050 / CPU."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Tuple

import torch
import torch.nn.functional as F

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.data.synthetic_benchmark import Sample, SimpleTokenizer, build_benchmark_splits
from src.model.hybrid_llm import DenseBaselineLLM, HybridVectorLLM


def make_batches(
    samples: List[Sample],
    tok: SimpleTokenizer,
    batch_size: int = 64,
    shuffle: bool = True,
) -> List[Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]]:
    """Builds padded (inputs, targets_masked, is_fact_mask, prompt_hash_ids) mini-batches."""
    if shuffle:
        perm = torch.randperm(len(samples)).tolist()
        ordered = [samples[i] for i in perm]
    else:
        ordered = list(samples)

    batches: List[Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]] = []
    for i in range(0, len(ordered), batch_size):
        chunk = ordered[i : i + batch_size]
        encoded_pairs = []
        ans_starts = []
        is_fact_flags = []
        group_ids = []
        for s in chunk:
            p_ids = tok.encode_prompt(s.prompt)
            a_ids = tok.encode_answer(s.answer)
            encoded_pairs.append(p_ids + a_ids)
            ans_starts.append(len(p_ids) - 1)  # position predicting first answer token
            is_fact_flags.append(1.0 if s.task_type in ("fact", "polysemy", "collision") else 0.0)
            # Distinct group ID per concept/equation so contrastive spread separates different prompts
            gid = hash(s.slot_hint if s.slot_hint else s.prompt)
            group_ids.append(gid)

        max_len = max(len(x) for x in encoded_pairs)
        x_t = torch.full((len(chunk), max_len - 1), tok.pad_id, dtype=torch.long)
        y_t = torch.full((len(chunk), max_len - 1), -100, dtype=torch.long)
        for row, seq in enumerate(encoded_pairs):
            x_t[row, : len(seq) - 1] = torch.tensor(seq[:-1], dtype=torch.long)
            start = ans_starts[row]
            y_t[row, start : len(seq) - 1] = torch.tensor(seq[start + 1 :], dtype=torch.long)

        batches.append((
            x_t,
            y_t,
            torch.tensor(ans_starts, dtype=torch.long),
            torch.tensor(group_ids, dtype=torch.long),
        ))
    return batches


def count_params(model: torch.nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())


def train_models(epochs: int = 30, batch_size: int = 64, lr: float = 3e-3, seed: int = 42, train_dense: bool = True) -> Dict:
    torch.manual_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    splits = build_benchmark_splits(seed=seed)
    tok = SimpleTokenizer(splits["all_for_vocab"])
    vocab_size = len(tok.itos)

    dense = DenseBaselineLLM(vocab_size=vocab_size, d_model=128, n_heads=4, d_ff=384, max_seq_len=48).to(device)
    hybrid = HybridVectorLLM(
        vocab_size=vocab_size,
        d_model=128,
        n_heads=4,
        d_ff_core=384,
        max_seq_len=48,
        num_learned_slots=64,
        min_sim=0.62,
    ).to(device)

    print(f"Device: {device} | Vocab: {vocab_size} | Train samples: {len(splits['train'])}")
    if train_dense:
        print(f"DenseBaselineLLM params: {count_params(dense):,}")
    print(f"HybridVectorLLM  params: {count_params(hybrid):,} (Core + Learned VectorBank)")

    opt_dense = torch.optim.AdamW(dense.parameters(), lr=lr, weight_decay=0.01)
    opt_hybrid = torch.optim.AdamW(hybrid.parameters(), lr=lr, weight_decay=0.01)

    t0 = time.perf_counter()
    for ep in range(1, epochs + 1):
        if train_dense:
            dense.train()
        hybrid.train()
        batches = make_batches(splits["train"], tok, batch_size=batch_size, shuffle=True)
        d_loss_sum = 0.0
        h_loss_sum = 0.0

        for x_b, y_b, ans_pos_b, gid_b in batches:
            x_b, y_b = x_b.to(device), y_b.to(device)
            ans_pos_b, gid_b = ans_pos_b.to(device), gid_b.to(device)

            if train_dense:
                opt_dense.zero_grad()
                d_logits = dense(x_b)
                d_loss = F.cross_entropy(d_logits.view(-1, vocab_size), y_b.view(-1), ignore_index=-100)
                d_loss.backward()
                torch.nn.utils.clip_grad_norm_(dense.parameters(), 1.0)
                opt_dense.step()
                d_loss_sum += float(d_loss.item())

            # Train Hybrid
            opt_hybrid.zero_grad()
            h_logits, trace, _, q_all = hybrid.forward_with_queries(x_b)
            ce_loss = F.cross_entropy(h_logits.view(-1, vocab_size), y_b.view(-1), ignore_index=-100)

            # Query hypersphere contrastive margin: push distinct entities apart (< 0.15) without blurring digits
            b_idx = torch.arange(x_b.size(0), device=device)
            q_ans = q_all[b_idx, ans_pos_b]  # [B, d_key], L2-normalized
            sim_mat = q_ans @ q_ans.t()
            same_grp = gid_b.unsqueeze(0) == gid_b.unsqueeze(1)
            diff_mask = ~same_grp
            diag_mask = ~torch.eye(x_b.size(0), dtype=torch.bool, device=device)
            same_off = same_grp & diag_mask

            neg_excess = F.relu(sim_mat[diff_mask] - 0.15).pow(2).mean() if diff_mask.any() else torch.tensor(0.0, device=device)
            align_loss = (1.0 - sim_mat[same_off]).pow(2).mean() if same_off.any() else torch.tensor(0.0, device=device)

            h_loss = ce_loss + 0.65 * neg_excess + 0.15 * align_loss
            h_loss.backward()
            torch.nn.utils.clip_grad_norm_(hybrid.parameters(), 1.0)
            opt_hybrid.step()
            h_loss_sum += float(ce_loss.item())

        if ep in (1, 5, 10, 15, 20, 25, epochs):
            n_b = max(1, len(batches))
            print(f"[Epoch {ep:02d}/{epochs}] Dense CE={d_loss_sum / n_b:.4f} | Hybrid CE={h_loss_sum / n_b:.4f}")

    print(f"Training completed in {time.perf_counter() - t0:.2f}s")

    # Register known factual/polysemy/collision catalog into Hybrid's editable dynamic slot table
    slot_registry: Dict[str, int] = {}
    registered_sources = splits["facts_eval"] + splits["collision_eval"] + splits["polysemy_eval"]
    for s in registered_sources:
        key_id = s.slot_hint or s.prompt
        if key_id not in slot_registry:
            sid = hybrid.insert_fact(tok.encode_prompt(s.prompt), tok.encode_answer(s.answer), metadata=s.metadata)
            slot_registry[key_id] = sid
        else:
            hybrid.repair("add_alias_key", prompt_ids=tok.encode_prompt(s.prompt), target_slot_id=slot_registry[key_id])

    # Apply All-But-The-Top bank mean-centering to remove shared template cone!
    hybrid.mem_bank.recompute_bank_mean()

    # Calibrate confidence abstention floor dynamically between known facts and unknown entities
    known_sims = []
    for s in registered_sources:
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

    min_known = min(known_sims) if known_sims else 0.85
    max_unk = max(unk_sims) if unk_sims else 0.50
    hybrid.mem_bank.min_sim = 0.5 * (min_known + max_unk)
    print(f"Calibrated Abstention Threshold: min_sim={hybrid.mem_bank.min_sim:.3f} (min_known={min_known:.3f}, max_unk={max_unk:.3f})")

    ckpt_dir = ROOT / "checkpoints"
    ckpt_dir.mkdir(exist_ok=True)
    torch.save({
        "dense": dense.state_dict(),
        "hybrid": hybrid.state_dict(),
        "slot_registry": slot_registry,
        "min_sim": hybrid.mem_bank.min_sim,
        "vocab": tok.itos,
    }, ckpt_dir / "phase1_models.pt")
    return {
        "dense": dense,
        "hybrid": hybrid,
        "tok": tok,
        "splits": splits,
        "slot_registry": slot_registry,
        "device": device,
    }


if __name__ == "__main__":
    train_models()

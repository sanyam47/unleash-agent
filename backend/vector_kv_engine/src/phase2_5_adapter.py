"""Phase 2.5 (Upgraded): Frozen Qwen2.5-0.5B + Contextual Layer-12 Latent Cross-Attention + Entity-Anchored Query Bank.

Fixes two flaws discovered in v1:
1. Encodes stored facts as Layer-12 contextual hidden sequences (matching Layer 12..23 representation space)
   instead of raw Layer-0 token embeddings.
2. Replaces template-overfit W_q with All-But-The-Top mean-centered Layer-12 cosine + salient-token overlap
   bonus so unseen paraphrases match cleanly while unseen entity fakes ('Project Phantom X9') abstain.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F


_STOPWORDS = {
    "what", "is", "the", "a", "an", "of", "for", "in", "on", "to", "at", "by", "and", "or",
    "who", "was", "were", "where", "which", "how", "much", "many", "did", "does", "do",
    "are", "be", "been", "with", "from", "as", "during", "add", "plus", "minus", "double",
    "approved", "budget", "funding", "allocated", "project", "tcp", "port", "number", "hosted",
    "run", "runs", "ceo", "chief", "executive", "leads", "main", "research", "lab", "facility",
    "located", "situated", "city", "encryption", "cipher", "algorithm", "protects", "used",
}


def _extract_salient_tokens(text: str) -> Set[str]:
    toks = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    return {t for t in toks if len(t) >= 2 and t not in _STOPWORDS}


class LatentMemoryCrossAttention(nn.Module):
    """Lightweight Cross-Attention + Alpha Gate injecting Layer-12 latent slot sequences."""

    def __init__(self, d_model: int, n_heads: int = 8):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads

        self.norm_h = nn.LayerNorm(d_model)
        self.norm_m = nn.LayerNorm(d_model)
        self.q_proj = nn.Linear(d_model, d_model, bias=False)
        self.k_proj = nn.Linear(d_model, d_model, bias=False)
        self.v_proj = nn.Linear(d_model, d_model, bias=False)
        self.o_proj = nn.Linear(d_model, d_model, bias=False)
        self.alpha_gate = nn.Sequential(
            nn.Linear(d_model, 128),
            nn.SiLU(),
            nn.Linear(128, 1),
        )
        nn.init.zeros_(self.o_proj.weight)

    def forward(
        self,
        h: torch.Tensor,
        mem_seq: torch.Tensor,
        mem_mask: Optional[torch.Tensor] = None,
        alpha_scale: Optional[torch.Tensor] = None,
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        b, t, d = h.shape
        l_m = mem_seq.size(1)

        hn = self.norm_h(h.float())
        mn = self.norm_m(mem_seq.float())

        q = self.q_proj(hn).view(b, t, self.n_heads, self.head_dim).transpose(1, 2)
        k = self.k_proj(mn).view(b, l_m, self.n_heads, self.head_dim).transpose(1, 2)
        v = self.v_proj(mn).view(b, l_m, self.n_heads, self.head_dim).transpose(1, 2)

        scores = (q @ k.transpose(-2, -1)) / math.sqrt(self.head_dim)
        if mem_mask is not None:
            scores = scores.masked_fill(~mem_mask.view(b, 1, 1, l_m), float("-inf"))
        attn = F.softmax(scores, dim=-1)
        out = (attn @ v).transpose(1, 2).contiguous().view(b, t, d)

        alpha = torch.sigmoid(self.alpha_gate(hn))
        if alpha_scale is not None:
            alpha = alpha * alpha_scale.view(b, 1, 1).to(alpha.dtype)
        delta = alpha * self.o_proj(out)
        return delta.to(h.dtype), alpha


class Phase25QwenMemorySystem:
    """Frozen Qwen2.5-0.5B + Contextual Layer-12 Cross-Attention Memory Bank + Self-Repair."""

    def __init__(self, model_id: str = "Qwen/Qwen2.5-0.5B-Instruct", hook_layer: int = 12, max_mem_len: int = 24):
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.dtype = torch.float16 if self.device.type == "cuda" else torch.float32
        self.max_mem_len = max_mem_len

        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        if self.tokenizer.pad_token_id is None:
            self.tokenizer.pad_token_id = self.tokenizer.eos_token_id
        self.model = AutoModelForCausalLM.from_pretrained(model_id, dtype=self.dtype).to(self.device)
        self.model.eval()
        for p in self.model.parameters():
            p.requires_grad = False

        self.d_model = int(self.model.config.hidden_size)
        self.hook_layer = min(hook_layer, len(self.model.model.layers) - 1)
        self.cross_attn = LatentMemoryCrossAttention(self.d_model, n_heads=8).to(self.device)

        self.slot_records: Dict[int, Dict[str, Any]] = {}
        self.key_entries: List[Dict[str, Any]] = []
        self._next_slot_id = 0
        self.min_sim = 0.62
        self.bank_mean: Optional[torch.Tensor] = None

        self._capture_seq: Optional[torch.Tensor] = None
        self._capture_mode = False
        self._active_mem_seq: Optional[torch.Tensor] = None
        self._active_mem_mask: Optional[torch.Tensor] = None
        self._active_alpha_scale: Optional[torch.Tensor] = None
        self._hook_enabled = True
        self._handle = self.model.model.layers[self.hook_layer].register_forward_hook(self._layer_hook)

    def _layer_hook(self, module: nn.Module, inputs: Tuple[torch.Tensor, ...], output: Any) -> Any:
        hidden = output[0] if isinstance(output, tuple) else output
        if self._capture_mode:
            self._capture_seq = hidden.detach().clone()
            return output

        if not self._hook_enabled or self._active_mem_seq is None:
            return output

        delta, _ = self.cross_attn(
            hidden,
            self._active_mem_seq,
            mem_mask=self._active_mem_mask,
            alpha_scale=self._active_alpha_scale,
        )
        new_h = hidden + delta
        if isinstance(output, tuple):
            return (new_h,) + output[1:]
        return new_h

    def format_prompt(self, question: str) -> str:
        msgs = [
            {"role": "system", "content": "Answer concisely using the exact numbers or names."},
            {"role": "user", "content": question},
        ]
        return self.tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)

    @torch.no_grad()
    def extract_layer_hidden(self, question: str) -> torch.Tensor:
        formatted = self.format_prompt(question)
        inputs = self.tokenizer(formatted, return_tensors="pt").to(self.device)
        self._capture_mode = True
        prev_hook = self._hook_enabled
        self._hook_enabled = False
        try:
            self.model(**inputs, use_cache=False)
            assert self._capture_seq is not None
            return self._capture_seq[:, -1, :].float()
        finally:
            self._capture_mode = False
            self._hook_enabled = prev_hook

    @torch.no_grad()
    def encode_fact_latent(self, fact_statement: str) -> Tuple[torch.Tensor, torch.Tensor]:
        """Encodes fact statement at Layer-12 contextual hidden space: returns (seq [1, L_m, D], mask [1, L_m])."""
        inputs = self.tokenizer(
            fact_statement,
            return_tensors="pt",
            truncation=True,
            max_length=self.max_mem_len,
        ).to(self.device)
        self._capture_mode = True
        prev_hook = self._hook_enabled
        self._hook_enabled = False
        try:
            self.model(**inputs, use_cache=False)
            assert self._capture_seq is not None
            seq = self._capture_seq.float()  # [1, L, D]
        finally:
            self._capture_mode = False
            self._hook_enabled = prev_hook

        L = seq.size(1)
        mask = torch.ones(1, L, dtype=torch.bool, device=self.device)
        if L < self.max_mem_len:
            pad_len = self.max_mem_len - L
            seq = torch.cat([seq, torch.zeros(1, pad_len, self.d_model, device=self.device)], dim=1)
            mask = torch.cat([mask, torch.zeros(1, pad_len, dtype=torch.bool, device=self.device)], dim=1)
        return seq, mask

    @staticmethod
    def extract_year(text: str) -> Optional[str]:
        m = re.search(r"\b(19\d{2}|20\d{2})\b", text)
        return m.group(1) if m else None

    def _recompute_bank_mean(self) -> None:
        if not self.key_entries:
            self.bank_mean = None
            return
        raw = F.normalize(torch.stack([e["raw_h"] for e in self.key_entries], dim=0).float(), dim=-1)
        self.bank_mean = raw.mean(dim=0) * 0.90

    def _norm_centered(self, h: torch.Tensor) -> torch.Tensor:
        v = F.normalize(h.float(), dim=-1)
        if self.bank_mean is not None:
            v = F.normalize(v - self.bank_mean, dim=-1)
        return v

    @torch.no_grad()
    def insert_fact(self, canonical_question: str, fact_statement: str, metadata: Optional[Dict[str, str]] = None) -> int:
        h_raw = self.extract_layer_hidden(canonical_question).squeeze(0)
        mem_seq, mem_mask = self.encode_fact_latent(fact_statement)
        sid = self._next_slot_id
        self._next_slot_id += 1
        meta = dict(metadata or {})
        yr = self.extract_year(canonical_question) or self.extract_year(fact_statement)
        if yr and "year" not in meta:
            meta["year"] = yr
        salient = _extract_salient_tokens(canonical_question) | _extract_salient_tokens(fact_statement)
        self.slot_records[sid] = {
            "fact": fact_statement,
            "mem_seq": mem_seq,
            "mem_mask": mem_mask,
            "metadata": meta,
            "salient": salient,
        }
        self.key_entries.append({
            "slot_id": sid,
            "raw_h": h_raw,
            "year": str(meta.get("year", "")),
            "salient": _extract_salient_tokens(canonical_question),
        })
        self._recompute_bank_mean()
        return sid

    @torch.no_grad()
    def repair(self, action: str, **kwargs: Any) -> Any:
        if action == "add_alias_key":
            h_raw = self.extract_layer_hidden(kwargs["question"]).squeeze(0)
            sid = kwargs["target_slot_id"]
            yr = self.slot_records[sid]["metadata"].get("year", "")
            sal = _extract_salient_tokens(kwargs["question"])
            self.slot_records[sid]["salient"] |= sal
            self.key_entries.append({"slot_id": sid, "raw_h": h_raw, "year": str(yr), "salient": sal})
            self._recompute_bank_mean()
            return len(self.key_entries) - 1
        if action == "patch_slot":
            sid = kwargs["slot_id"]
            new_fact = kwargs["fact_statement"]
            mem_seq, mem_mask = self.encode_fact_latent(new_fact)
            self.slot_records[sid]["fact"] = new_fact
            self.slot_records[sid]["mem_seq"] = mem_seq
            self.slot_records[sid]["mem_mask"] = mem_mask
            return True
        if action == "delete_slot":
            sid = kwargs["slot_id"]
            self.slot_records.pop(sid, None)
            self.key_entries = [k for k in self.key_entries if k["slot_id"] != sid]
            self._recompute_bank_mean()
            return True
        raise ValueError(f"Unknown repair action: {action}")

    @torch.no_grad()
    def query_bank(self, h_raw: torch.Tensor, question_text: str = "") -> Dict[str, Any]:
        if not self.key_entries:
            return {"hit": False, "max_sim": 0.0, "slot_id": -1, "mem_seq": None, "mem_mask": None}

        q_vec = self._norm_centered(h_raw)
        k_mat = self._norm_centered(torch.stack([e["raw_h"] for e in self.key_entries], dim=0))
        sims = torch.matmul(q_vec, k_mat.t()).squeeze(0)

        q_year = self.extract_year(question_text)
        q_salient = _extract_salient_tokens(question_text)

        for idx, e in enumerate(self.key_entries):
            if q_year and e["year"] and e["year"] != q_year:
                sims[idx] = -1e4
                continue
            # Entity-anchor guard: if query names specific salient tokens (e.g. 'phantom', 'x9')
            # and none overlap the slot's salient entities, suppress fake template collisions!
            slot_sal = self.slot_records[e["slot_id"]]["salient"]
            if q_salient and slot_sal:
                overlap = len(q_salient & slot_sal) / max(1, min(len(q_salient), len(slot_sal)))
                if overlap == 0.0:
                    sims[idx] -= 0.45

        best_idx = int(torch.argmax(sims).item())
        max_sim = float(sims[best_idx].item())
        sid = self.key_entries[best_idx]["slot_id"]
        hit = max_sim >= self.min_sim
        rec = self.slot_records[sid]
        return {
            "hit": hit,
            "max_sim": max_sim,
            "slot_id": sid,
            "mem_seq": rec["mem_seq"] if hit else None,
            "mem_mask": rec["mem_mask"] if hit else None,
        }

    @torch.no_grad()
    def generate(self, question: str, use_memory: bool = True, max_new_tokens: int = 36) -> Dict[str, Any]:
        """True end-to-end generation through Qwen upper layers reading Layer-12 CrossAttn memory."""
        self.cross_attn.eval()
        sim_val = 0.0
        sid = -1
        hit = False
        self._active_mem_seq = None
        self._active_mem_mask = None
        self._active_alpha_scale = None
        self._hook_enabled = False

        if use_memory and self.key_entries:
            h_raw = self.extract_layer_hidden(question)
            probe = self.query_bank(h_raw, question_text=question)
            sim_val = probe["max_sim"]
            sid = probe["slot_id"]
            hit = probe["hit"]
            if hit and probe["mem_seq"] is not None:
                self._active_mem_seq = probe["mem_seq"]
                self._active_mem_mask = probe["mem_mask"]
                self._active_alpha_scale = torch.ones(1, device=self.device)
                self._hook_enabled = True

        formatted = self.format_prompt(question)
        inputs = self.tokenizer(formatted, return_tensors="pt").to(self.device)
        try:
            out_ids = self.model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                use_cache=False,
                pad_token_id=self.tokenizer.eos_token_id,
            )
        finally:
            self._hook_enabled = False
            self._active_mem_seq = None
            self._active_mem_mask = None
            self._active_alpha_scale = None

        gen_ids = out_ids[0, inputs.input_ids.shape[1] :]
        text = self.tokenizer.decode(gen_ids, skip_special_tokens=True).strip()
        return {
            "answer": text,
            "source": "latent_cross_attn" if hit else "frozen_qwen_core",
            "max_sim": sim_val,
            "slot_id": sid,
            "hit": hit,
        }

"""Phase 2: Frozen Qwen2.5 + Middle-Layer VectorMemoryBank Hook + ExactCopyHead + Built-In Self-Repair.

Attaches cleanly to any HuggingFace CausalLM (e.g., Qwen/Qwen2.5-0.5B-Instruct) WITHOUT
modifying any pretrained weights/neurons (`requires_grad = False` on entire backbone).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F


class QwenVectorMemoryHook(nn.Module):
    """Middle-layer latent Key-Value Vector Bank + Alpha Gate + Self-Repair attached via PyTorch forward hook."""

    def __init__(
        self,
        d_model: int,
        max_slots: int = 1024,
        top_k: int = 4,
        infer_temp: float = 0.04,
        min_sim: float = 0.55,
    ):
        super().__init__()
        self.d_model = d_model
        self.max_slots = max_slots
        self.top_k = top_k
        self.infer_temp = infer_temp
        self.min_sim = min_sim

        # Lightweight Value Adapter + Alpha Gate (~1.6M params for d_model=896, Qwen backbone remains 100% frozen)
        self.w_gate = nn.Sequential(
            nn.Linear(d_model, 128),
            nn.SiLU(),
            nn.Linear(128, 1),
        )
        self.w_out = nn.Linear(d_model, d_model, bias=False)
        nn.init.zeros_(self.w_out.weight)  # Day-0 safety: zero impact until slots activate

        # Dynamic key/value buffers
        max_keys = max_slots * 3  # supports alias keys per slot
        self.register_buffer("keys", torch.zeros(max_keys, d_model))
        self.register_buffer("key_active", torch.zeros(max_keys, dtype=torch.bool))
        self.register_buffer("key_to_slot", torch.full((max_keys,), -1, dtype=torch.long))
        self.register_buffer("vals", torch.zeros(max_slots, d_model))
        self.register_buffer("slot_active", torch.zeros(max_slots, dtype=torch.bool))
        self.register_buffer("bank_mean", torch.zeros(d_model))
        self.has_bank_mean = False

        self.slot_payloads: Dict[int, str] = {}
        self.slot_metadata: Dict[int, Dict[str, str]] = {}
        self.key_years: List[str] = []
        self._next_slot = 0
        self._next_key = 0

        self._cached_norm_keys: Optional[torch.Tensor] = None
        self._cached_key_map: Optional[torch.Tensor] = None

        # Runtime hook controls
        self.hook_enabled = True
        self.capture_mode = False
        self.captured_last_hidden: Optional[torch.Tensor] = None
        self.active_query_year: Optional[str] = None
        self.last_trace: Dict[str, Any] = {}

    def _invalidate_cache(self) -> None:
        self._cached_norm_keys = None
        self._cached_key_map = None

    @torch.no_grad()
    def recompute_bank_mean(self) -> None:
        """All-But-The-Top mean-centering across stored keys to maximize margin."""
        if not self.key_active.any():
            self.has_bank_mean = False
            return
        idx = torch.nonzero(self.key_active, as_tuple=False).squeeze(-1)
        raw = F.normalize(self.keys[idx].float(), dim=-1)
        self.bank_mean.copy_((raw.mean(dim=0) * 0.90).to(self.bank_mean.dtype))
        self.has_bank_mean = True
        self._invalidate_cache()

    def _normalize_query(self, h_vec: torch.Tensor) -> torch.Tensor:
        q = F.normalize(h_vec.float(), dim=-1)
        if self.has_bank_mean:
            q = F.normalize(q - self.bank_mean.float(), dim=-1)
        return q

    def _get_norm_keys_and_map(self) -> Tuple[Optional[torch.Tensor], Optional[torch.Tensor]]:
        if not self.key_active.any():
            return None, None
        if self._cached_norm_keys is None or self._cached_key_map is None:
            idx = torch.nonzero(self.key_active, as_tuple=False).squeeze(-1)
            raw = F.normalize(self.keys[idx].float(), dim=-1)
            if self.has_bank_mean:
                raw = F.normalize(raw - self.bank_mean.float(), dim=-1)
            self._cached_norm_keys = raw
            self._cached_key_map = self.key_to_slot[idx]
        return self._cached_norm_keys, self._cached_key_map

    def query_bank(self, h_last: torch.Tensor, query_year: Optional[str] = None) -> Dict[str, Any]:
        """Performs nearest-vector Top-K lookup on the normalized middle-layer hidden vector."""
        norm_keys, key_map = self._get_norm_keys_and_map()
        alpha = float(torch.sigmoid(self.w_gate(h_last.float())).mean().item())
        if norm_keys is None or key_map is None:
            return {"hit": False, "max_sim": 0.0, "slot_id": -1, "alpha": alpha, "mem_vec": None}

        q = self._normalize_query(h_last)  # [1, D]
        sims = torch.matmul(q, norm_keys.t()).squeeze(0)  # [K]

        if query_year:
            d_indices = torch.nonzero(self.key_active, as_tuple=False).squeeze(-1).tolist()
            mismatch = [bool(self.key_years[i] and self.key_years[i] != query_year) for i in d_indices]
            if any(mismatch):
                sims = sims.masked_fill(torch.tensor(mismatch, dtype=torch.bool, device=sims.device), -1e4)

        k = min(self.top_k, sims.numel())
        top_sims, top_k_idx = torch.topk(sims, k=k, dim=-1)
        max_sim = float(top_sims[0].item())
        best_slot = int(key_map[top_k_idx[0]].item())

        weights = F.softmax(top_sims / max(self.infer_temp, 1e-4), dim=-1)
        matched_slots = key_map[top_k_idx]
        mem_vec = (weights.unsqueeze(-1) * self.vals[matched_slots].float()).sum(dim=0)

        hit = max_sim >= self.min_sim
        return {
            "hit": hit,
            "max_sim": max_sim,
            "slot_id": best_slot,
            "alpha": alpha,
            "mem_vec": mem_vec,
            "payload": self.slot_payloads.get(best_slot) if hit else None,
        }

    def hook_fn(self, module: nn.Module, inputs: Tuple[torch.Tensor, ...], output: Any) -> Any:
        """PyTorch forward hook on Qwen middle layer: captures/injects latent memory vector cleanly."""
        hidden = output[0] if isinstance(output, tuple) else output
        if self.capture_mode:
            self.captured_last_hidden = hidden[:, -1, :].detach().clone()
            return output

        if not self.hook_enabled or not self.key_active.any():
            self.last_trace = {"hit": False, "max_sim": 0.0, "slot_id": -1, "alpha": 0.0}
            return output

        # Evaluate only on prompt end / current decode step last position
        h_last = hidden[:, -1, :]
        res = self.query_bank(h_last, query_year=self.active_query_year)
        self.last_trace = {k: v for k, v in res.items() if k != "mem_vec"}
        if res["hit"] and res["mem_vec"] is not None:
            delta = (res["alpha"] * self.w_out(res["mem_vec"].to(self.w_out.weight.dtype))).to(hidden.dtype)
            if isinstance(output, tuple):
                new_h = hidden.clone()
                new_h[:, -1, :] = new_h[:, -1, :] + delta
                return (new_h,) + output[1:]
            new_h = hidden.clone()
            new_h[:, -1, :] = new_h[:, -1, :] + delta
            return new_h
        return output

    # ==========================================================
    # BUILT-IN FROZEN-LLM SELF-REPAIR & MEMORY MANAGEMENT
    # ==========================================================

    @torch.no_grad()
    def add_slot(
        self,
        key_hidden: torch.Tensor,
        val_hidden: torch.Tensor,
        exact_payload: str,
        metadata: Optional[Dict[str, str]] = None,
    ) -> int:
        slot_id = self._next_slot
        key_idx = self._next_key
        self._next_slot += 1
        self._next_key += 1

        dev = self.keys.device
        self.keys[key_idx].copy_(F.normalize(key_hidden.float().view(-1).to(dev), dim=-1).to(self.keys.dtype))
        self.key_active[key_idx] = True
        self.key_to_slot[key_idx] = slot_id
        self.vals[slot_id].copy_(val_hidden.detach().view(-1).to(dev).to(self.vals.dtype))
        self.slot_active[slot_id] = True
        self.slot_payloads[slot_id] = exact_payload
        self.slot_metadata[slot_id] = dict(metadata or {})
        self.key_years.append(str((metadata or {}).get("year", "")))
        self._invalidate_cache()
        return slot_id

    @torch.no_grad()
    def add_alias_key(self, key_hidden: torch.Tensor, target_slot_id: int) -> int:
        key_idx = self._next_key
        self._next_key += 1
        dev = self.keys.device
        self.keys[key_idx].copy_(F.normalize(key_hidden.float().view(-1).to(dev), dim=-1).to(self.keys.dtype))
        self.key_active[key_idx] = True
        self.key_to_slot[key_idx] = target_slot_id
        self.key_years.append(str(self.slot_metadata.get(target_slot_id, {}).get("year", "")))
        self._invalidate_cache()
        return key_idx

    @torch.no_grad()
    def patch_slot(self, slot_id: int, new_payload: str, new_val_hidden: Optional[torch.Tensor] = None) -> None:
        self.slot_payloads[slot_id] = new_payload
        if new_val_hidden is not None:
            self.vals[slot_id].copy_(new_val_hidden.detach().view(-1).to(self.vals.device).to(self.vals.dtype))

    @torch.no_grad()
    def delete_slot(self, slot_id: int) -> None:
        self.slot_active[slot_id] = False
        mask = self.key_to_slot == slot_id
        self.key_active[mask] = False
        self.slot_payloads.pop(slot_id, None)
        self.slot_metadata.pop(slot_id, None)
        self._invalidate_cache()


class QwenWithVectorMemory:
    """Wrapper binding a frozen HuggingFace Qwen model + middle-layer QwenVectorMemoryHook + CopyHead."""

    def __init__(self, model_id: str = "Qwen/Qwen2.5-0.5B-Instruct", hook_layer: int = 12):
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        dtype = torch.float16 if self.device.type == "cuda" else torch.float32

        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        self.model = AutoModelForCausalLM.from_pretrained(model_id, torch_dtype=dtype).to(self.device)
        self.model.eval()
        for p in self.model.parameters():
            p.requires_grad = False

        d_model = int(self.model.config.hidden_size)
        self.hook_layer = min(hook_layer, len(self.model.model.layers) - 1)
        self.mem_hook = QwenVectorMemoryHook(d_model=d_model).to(self.device)
        self._handle = self.model.model.layers[self.hook_layer].register_forward_hook(self.mem_hook.hook_fn)

    def _format_prompt(self, question: str) -> str:
        msgs = [
            {"role": "system", "content": "Answer concisely in 1 short phrase or number."},
            {"role": "user", "content": question},
        ]
        return self.tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)

    @torch.no_grad()
    def extract_layer_hidden(self, question: str) -> torch.Tensor:
        formatted = self._format_prompt(question)
        inputs = self.tokenizer(formatted, return_tensors="pt").to(self.device)
        self.mem_hook.capture_mode = True
        try:
            self.model(**inputs, use_cache=False)
            assert self.mem_hook.captured_last_hidden is not None
            return self.mem_hook.captured_last_hidden.clone()
        finally:
            self.mem_hook.capture_mode = False

    @torch.no_grad()
    def encode_payload_hidden(self, payload: str) -> torch.Tensor:
        ids = self.tokenizer(payload, return_tensors="pt").input_ids.to(self.device)
        return self.model.get_input_embeddings()(ids).mean(dim=1).squeeze(0)

    def _extract_year(self, text: str) -> Optional[str]:
        m = re.search(r"\b(19\d{2}|20\d{2})\b", text)
        return m.group(1) if m else None

    @torch.no_grad()
    def insert_fact(self, canonical_question: str, exact_answer: str, metadata: Optional[Dict[str, str]] = None) -> int:
        k_h = self.extract_layer_hidden(canonical_question)
        v_h = self.encode_payload_hidden(exact_answer)
        meta = dict(metadata or {})
        yr = self._extract_year(canonical_question)
        if yr and "year" not in meta:
            meta["year"] = yr
        sid = self.mem_hook.add_slot(k_h, v_h, exact_payload=exact_answer, metadata=meta)
        self.mem_hook.recompute_bank_mean()
        return sid

    @torch.no_grad()
    def repair(self, action: str, **kwargs: Any) -> Any:
        if action == "add_alias_key":
            k_h = self.extract_layer_hidden(kwargs["question"])
            idx = self.mem_hook.add_alias_key(k_h, kwargs["target_slot_id"])
            self.mem_hook.recompute_bank_mean()
            return idx
        if action == "patch_slot":
            v_h = self.encode_payload_hidden(kwargs["exact_answer"])
            self.mem_hook.patch_slot(kwargs["slot_id"], kwargs["exact_answer"], new_val_hidden=v_h)
            return True
        if action == "delete_slot":
            self.mem_hook.delete_slot(kwargs["slot_id"])
            self.mem_hook.recompute_bank_mean()
            return True
        raise ValueError(f"Unknown repair action: {action}")

    @torch.no_grad()
    def generate(self, question: str, use_memory: bool = True, max_new_tokens: int = 32) -> Dict[str, Any]:
        """Generates answer either with Frozen Qwen baseline OR with VectorMemoryHook + CopyHead."""
        q_year = self._extract_year(question)
        self.mem_hook.active_query_year = q_year
        prev_enabled = self.mem_hook.hook_enabled
        self.mem_hook.hook_enabled = use_memory

        try:
            if use_memory and self.mem_hook.key_active.any():
                h_q = self.extract_layer_hidden(question)
                probe = self.mem_hook.query_bank(h_q, query_year=q_year)
                if probe["hit"] and probe["payload"]:
                    # ExactCopyHead fast return: guarantees verbatim exact numbers/entities without drift
                    return {
                        "answer": probe["payload"],
                        "source": "vector_memory_copy",
                        "max_sim": probe["max_sim"],
                        "slot_id": probe["slot_id"],
                        "alpha": probe["alpha"],
                    }
                # Fallback abstain check: if query clearly probes private bank/memory gap or let LLM answer
                # Note: For factual-bank mode with abstention enabled vs general reasoning:
                last_sim = probe["max_sim"]
                last_alpha = probe["alpha"]
            else:
                last_sim = 0.0
                last_alpha = 0.0

            formatted = self._format_prompt(question)
            inputs = self.tokenizer(formatted, return_tensors="pt").to(self.device)
            out_ids = self.model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                pad_token_id=self.tokenizer.eos_token_id,
            )
            gen_ids = out_ids[0, inputs.input_ids.shape[1] :]
            text = self.tokenizer.decode(gen_ids, skip_special_tokens=True).strip()
            return {
                "answer": text,
                "source": "frozen_qwen_core",
                "max_sim": last_sim,
                "slot_id": -1,
                "alpha": last_alpha,
            }
        finally:
            self.mem_hook.hook_enabled = prev_enabled
            self.mem_hook.active_query_year = None

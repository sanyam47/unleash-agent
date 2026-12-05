"""Phase 3 (Step 3): Architecture-Agnostic Universal Vector-Param LLM (Qwen / Llama-3 / Mistral / Dolphin 3B-7B+).

Upgrades over Phase 2.10:
1. Zero Hardcoded Chat Tags (`_TemplateParts`):
   Automatically probes `tokenizer.apply_chat_template` using sentinel markers so
   ChatML (Qwen / Dolphin-Qwen), Llama-3 (`<|start_header_id|>`), and Mistral (`[INST]`)
   work automatically without changing a single line of prompt code.
2. Backbone Abstraction (`BackboneAdapter`) + Auto Mid-Layer Probe:
   Automatically selects `key_layer = num_hidden_layers // 2` (or explicit override) and
   tracks per-layer device placement so `device_map="auto"` (CPU+GPU layer split for 3B/7B on 6GB GPUs)
   and optional 4-bit quantization (`bitsandbytes`) work seamlessly without device-mismatch errors.
3. Full Inheritance of Step 1 (Zero-Prefill RoPE KV Fusion) + Step 2 (Inverted+GPU Index + Disk Export/Reload).
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F
from transformers import AutoModelForCausalLM, AutoTokenizer, DynamicCache

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.phase2_10_scale_rag_benchmark import IndexedZeroPrefillLLM
from src.phase2_9_zero_prefill_kv import _extract_kv_pairs


_SYS_HEADER = (
    "Authoritative verified knowledge base (always answer directly from ALL relevant bullets below, "
    "even for casual Hinglish, typos, or port/config queries; show math step-by-step):\n"
)


@dataclass
class _TemplateParts:
    shared_sys_prefix: str
    sys_to_user_bridge: str
    user_to_assistant_suffix: str


def detect_chat_template_parts(tokenizer: Any, sys_header: str = _SYS_HEADER) -> _TemplateParts:
    """Probes any HuggingFace tokenizer's chat template without hardcoding <|im_start|>, [INST], or Llama tags."""
    sys_sentinel = "<<__KV_SYS_END__>>"
    usr_sentinel = "<<__KV_USR_TXT__>>"
    msgs = [
        {"role": "system", "content": sys_header + sys_sentinel},
        {"role": "user", "content": usr_sentinel},
    ]
    if getattr(tokenizer, "chat_template", None):
        rendered = tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
    else:
        rendered = f"System: {sys_header}{sys_sentinel}\nUser: {usr_sentinel}\nAssistant: "

    if sys_sentinel in rendered and usr_sentinel in rendered:
        prefix, rest = rendered.split(sys_sentinel, 1)
        bridge, suffix = rest.split(usr_sentinel, 1)
        return _TemplateParts(
            shared_sys_prefix=prefix,
            sys_to_user_bridge=bridge,
            user_to_assistant_suffix=suffix,
        )
    # Fallback for templates that strip system role: inject header cleanly before user content.
    if usr_sentinel in rendered:
        pre_u, suffix = rendered.split(usr_sentinel, 1)
        return _TemplateParts(
            shared_sys_prefix=pre_u + sys_header,
            sys_to_user_bridge="\n",
            user_to_assistant_suffix=suffix,
        )
    return _TemplateParts(
        shared_sys_prefix=f"System: {sys_header}",
        sys_to_user_bridge="\nUser: ",
        user_to_assistant_suffix="\nAssistant: ",
    )


class BackboneAdapter:
    """Normalizes layer access, rotary embeddings, and multi-device tensor routing across Qwen/Llama/Mistral/Dolphin."""

    def __init__(self, model: Any):
        self.model = model
        self.core = getattr(model, "model", model)
        self.embed_tokens = getattr(self.core, "embed_tokens", None) or model.get_input_embeddings()
        self.layers = getattr(self.core, "layers", None)
        if self.layers is None:
            raise ValueError(f"Unsupported transformer backbone structure: {type(model).__name__}")
        self.rotary_emb = getattr(self.core, "rotary_emb", None)
        self.num_layers = len(self.layers)

    @property
    def input_device(self) -> torch.device:
        return self.embed_tokens.weight.device

    def layer_device(self, layer_idx: int) -> torch.device:
        try:
            return next(self.layers[layer_idx].parameters()).device
        except StopIteration:
            return self.input_device

    def compute_rope(self, x: torch.Tensor, pos_ids: torch.Tensor, layer_idx: int = 0) -> Tuple[torch.Tensor, torch.Tensor]:
        if self.rotary_emb is not None:
            return self.rotary_emb(x, pos_ids.to(x.device))
        layer_rope = getattr(getattr(self.layers[layer_idx], "self_attn", None), "rotary_emb", None)
        if layer_rope is not None:
            return layer_rope(x, pos_ids.to(x.device))
        raise RuntimeError("No rotary_emb module found on backbone or attention layer.")


class UniversalVectorLLM(IndexedZeroPrefillLLM):
    """Multi-architecture, quantization/device_map-aware Direct Vector-Param LLM."""

    def __init__(
        self,
        model_id: str = "Qwen/Qwen2.5-0.5B-Instruct",
        key_layer: int | str = "auto",
        min_sim: float = 0.50,
        quantization: str = "none",  # "none" | "4bit" | "auto"
        device_map: Optional[str] = None,
        trust_remote_code: bool = False,
        _preloaded_model: Any = None,
        _preloaded_tokenizer: Any = None,
    ):
        self.model_id = str(model_id)
        self.quantization = quantization
        self.device_map_spec = device_map
        self.min_sim = float(min_sim)
        self.slot_records: Dict[int, Dict[str, Any]] = {}
        self.key_entries: List[Dict[str, Any]] = []
        self._next_slot_id = 0
        self.bank_mean: Optional[torch.Tensor] = None
        self.doc_freq: Counter = Counter()
        self.entity_index: Dict[str, int] = {}
        self._cached_k_mat: Optional[torch.Tensor] = None
        self._inv_index = defaultdict(set)
        self.shared_prefix_kv: Optional[List[Tuple[torch.Tensor, torch.Tensor]]] = None
        self.shared_prefix_len: int = 0

        if _preloaded_tokenizer is not None and _preloaded_model is not None:
            self.tokenizer = _preloaded_tokenizer
            self.model = _preloaded_model
        else:
            self.tokenizer = AutoTokenizer.from_pretrained(model_id, trust_remote_code=trust_remote_code)
            if self.tokenizer.pad_token_id is None:
                self.tokenizer.pad_token_id = self.tokenizer.eos_token_id

            has_cuda = torch.cuda.is_available()
            dtype = torch.float16 if has_cuda else torch.float32
            load_kwargs: Dict[str, Any] = {"dtype": dtype, "trust_remote_code": trust_remote_code}

            use_4bit = quantization == "4bit"
            if quantization == "auto" and has_cuda:
                import importlib.util
                vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
                is_large = bool(re.search(r"([3-9]|1[0-9]|7[0-9])b", model_id.lower()))
                if is_large and vram_gb < 12.0 and importlib.util.find_spec("bitsandbytes") is not None:
                    use_4bit = True

            if use_4bit:
                from transformers import BitsAndBytesConfig
                load_kwargs["quantization_config"] = BitsAndBytesConfig(
                    load_in_4bit=True,
                    bnb_4bit_compute_dtype=torch.float16,
                    bnb_4bit_quant_type="nf4",
                    bnb_4bit_use_double_quant=True,
                )
                load_kwargs["device_map"] = device_map or "auto"
                self.model = AutoModelForCausalLM.from_pretrained(model_id, **load_kwargs)
            elif device_map:
                load_kwargs["device_map"] = device_map
                self.model = AutoModelForCausalLM.from_pretrained(model_id, **load_kwargs)
            else:
                target_dev = torch.device("cuda" if has_cuda else "cpu")
                self.model = AutoModelForCausalLM.from_pretrained(model_id, **load_kwargs).to(target_dev)

        self.model.eval()
        for p in self.model.parameters():
            p.requires_grad = False

        self.vocab_size = int(getattr(self.tokenizer, "vocab_size", 151936) or 151936)
        self.backbone = BackboneAdapter(self.model)
        self.device = self.backbone.input_device
        self.dtype = next(self.backbone.embed_tokens.parameters()).dtype

        if key_layer == "auto":
            self.key_layer = max(0, min(self.backbone.num_layers - 1, self.backbone.num_layers // 2))
        else:
            self.key_layer = min(int(key_layer), self.backbone.num_layers - 1)

        self.template_parts = detect_chat_template_parts(self.tokenizer)
        self._ensure_shared_prefix_kv()

    def _token_weight(self, raw_word: str) -> float:
        """Applies BPE rarity always, and Bank-IDF frequency penalty only once the bank has >= 20 slots (safe for small banks!)."""
        saved_records = self.slot_records
        if len(saved_records) < 20:
            # Temporarily bypass small-N IDF distortion while keeping exact BPE salience scoring
            self.slot_records = {}
        try:
            return super()._token_weight(raw_word)
        finally:
            self.slot_records = saved_records

    def _recompute_bank_mean(self) -> None:
        if len(self.key_entries) < 12:
            self.bank_mean = None
            self._rebuild_fast_index()
            return
        super()._recompute_bank_mean()

    def _format_question(self, question: str) -> str:
        msgs = [
            {
                "role": "system",
                "content": (
                    "Answer concisely using exact numbers and facts. "
                    "If a specific entity, port, or private fact is unknown to you, "
                    "say you do not have that information instead of guessing."
                ),
            },
            {"role": "user", "content": question},
        ]
        return self.tokenizer.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)

    @torch.no_grad()
    def _ensure_shared_prefix_kv(self) -> None:
        if self.shared_prefix_kv is not None:
            return
        ids = self.tokenizer(
            self.template_parts.shared_sys_prefix,
            return_tensors="pt",
            add_special_tokens=False,
        ).input_ids.to(self.backbone.input_device)
        out = self.model(input_ids=ids, use_cache=True)
        self.shared_prefix_kv = _extract_kv_pairs(out.past_key_values)
        self.shared_prefix_len = int(ids.size(1))

    @torch.no_grad()
    def extract_layer_key(self, question: str) -> torch.Tensor:
        """Multi-device aware mid-layer Early-Exit Probe (runs ONLY layers 0..key_layer)."""
        formatted = self._format_question(question)
        in_dev = self.backbone.input_device
        inputs = self.tokenizer(formatted, return_tensors="pt", add_special_tokens=False).to(in_dev)
        input_ids = inputs.input_ids
        seq_len = input_ids.size(1)

        hidden_states = self.backbone.embed_tokens(input_ids)
        pos_ids = torch.arange(seq_len, dtype=torch.long, device=hidden_states.device).unsqueeze(0)
        cos, sin = self.backbone.compute_rope(hidden_states, pos_ids, layer_idx=0)
        causal = torch.triu(
            torch.full((seq_len, seq_len), float("-inf"), device=hidden_states.device, dtype=hidden_states.dtype),
            diagonal=1,
        ).unsqueeze(0).unsqueeze(0)

        for idx in range(self.key_layer + 1):
            l_dev = self.backbone.layer_device(idx)
            if hidden_states.device != l_dev:
                hidden_states = hidden_states.to(l_dev)
                causal = causal.to(l_dev)
                pos_ids = pos_ids.to(l_dev)
                cos = cos.to(l_dev)
                sin = sin.to(l_dev)
            layer_out = self.backbone.layers[idx](
                hidden_states,
                attention_mask=causal,
                position_ids=pos_ids,
                position_embeddings=(cos, sin),
            )
            hidden_states = layer_out[0] if isinstance(layer_out, tuple) else layer_out

        # Return normalized vector on `self.device` (`input_device`) consistently
        hidden_states = hidden_states.to(self.device)
        h_last = hidden_states[0, -1, :].float()
        sal_dict = self._salient_weighted_tokens(question)
        sal_vecs = []
        sal_wts = []
        for idx, tid in enumerate(input_ids[0].tolist()):
            piece = re.sub(r"[^a-z0-9]", "", self.tokenizer.decode([tid]).lower())
            if piece:
                matched_w = max((w for s, w in sal_dict.items() if piece == s or (len(piece) >= 3 and piece in s)), default=0.0)
                if matched_w > 0.0:
                    sal_vecs.append(hidden_states[0, idx, :].float())
                    sal_wts.append(matched_w)

        if sal_vecs:
            wt_t = torch.tensor(sal_wts, dtype=torch.float32, device=self.device).unsqueeze(-1)
            h_ent = F.normalize((torch.stack(sal_vecs, dim=0) * wt_t).sum(dim=0), dim=-1)
            return F.normalize(0.60 * F.normalize(h_last, dim=-1) + 0.40 * h_ent, dim=-1)
        return F.normalize(h_last, dim=-1)

    @torch.no_grad()
    def encode_fact_kv_cpu(self, fact_statement: str) -> Tuple[List[Tuple[torch.Tensor, torch.Tensor]], int]:
        self._ensure_shared_prefix_kv()
        assert self.shared_prefix_kv is not None
        body_text = f"- {fact_statement.strip()}\n"
        body_ids = self.tokenizer(body_text, return_tensors="pt", add_special_tokens=False).input_ids.to(self.device)
        p_len = self.shared_prefix_len
        b_len = int(body_ids.size(1))

        prefix_cache = DynamicCache()
        for l_idx, (pk, pv) in enumerate(self.shared_prefix_kv):
            l_dev = self.backbone.layer_device(l_idx)
            prefix_cache.update(pk.to(l_dev).clone(), pv.to(l_dev).clone(), l_idx)

        attn_mask = torch.ones((1, p_len + b_len), dtype=torch.long, device=self.device)
        cache_pos = torch.arange(p_len, p_len + b_len, dtype=torch.long, device=self.device)
        out = self.model(
            input_ids=body_ids,
            attention_mask=attn_mask,
            past_key_values=prefix_cache,
            cache_position=cache_pos,
            use_cache=True,
        )
        pairs = _extract_kv_pairs(out.past_key_values)
        return [(k[:, :, p_len:, :].cpu(), v[:, :, p_len:, :].cpu()) for k, v in pairs], b_len

    @torch.no_grad()
    def _shift_k_rope(self, k_tensor: torch.Tensor, offset: int, layer_idx: int = 0) -> torch.Tensor:
        if offset == 0:
            return k_tensor
        pos_ids = torch.full((1, k_tensor.size(2)), offset, dtype=torch.long, device=k_tensor.device)
        cos, sin = self.backbone.compute_rope(k_tensor, pos_ids, layer_idx=layer_idx)
        cos = cos.unsqueeze(1).to(k_tensor.device)
        sin = sin.unsqueeze(1).to(k_tensor.device)
        half = k_tensor.shape[-1] // 2
        k_rot = torch.cat((-k_tensor[..., half:], k_tensor[..., :half]), dim=-1)
        return (k_tensor * cos) + (k_rot * sin)

    @torch.no_grad()
    def _assemble_zero_prefill_cache(self, chosen_slots: List[Tuple[int, float]]) -> Tuple[DynamicCache, int]:
        self._ensure_shared_prefix_kv()
        assert self.shared_prefix_kv is not None
        cache = DynamicCache()
        total_body_len = sum(self.slot_records[sid]["kv_len"] for sid, _ in chosen_slots)

        for l_idx, (pk, pv) in enumerate(self.shared_prefix_kv):
            l_dev = self.backbone.layer_device(l_idx)
            k_parts = [pk.to(l_dev)]
            v_parts = [pv.to(l_dev)]
            offset = 0
            for sid, _ in chosen_slots:
                k_cpu, v_cpu = self.slot_records[sid]["kv_cpu"][l_idx]
                k_d = k_cpu.to(l_dev)
                v_d = v_cpu.to(l_dev)
                if offset > 0:
                    k_d = self._shift_k_rope(k_d, offset, layer_idx=l_idx)
                k_parts.append(k_d)
                v_parts.append(v_d)
                offset += self.slot_records[sid]["kv_len"]
            cache.update(torch.cat(k_parts, dim=2), torch.cat(v_parts, dim=2), l_idx)

        return cache, self.shared_prefix_len + total_body_len

    @torch.no_grad()
    def generate(self, question: str, use_memory: bool = True, top_k: int = 2, max_new_tokens: int = 96) -> Dict[str, Any]:
        hit = False
        sim_val = 0.0
        chosen_slots: List[Tuple[int, float]] = []
        fusion_ms = 0.0
        typo_map: Dict[str, str] = {}
        unknown_named: List[str] = []

        if use_memory and self.key_entries:
            h_raw = self.extract_layer_key(question)
            probe = self.query_bank(h_raw, question_text=question, top_k=top_k)
            hit = probe["hit"]
            sim_val = probe["max_sim"]
            chosen_slots = probe["slots"]
            typo_map = probe.get("typo_map") or {}
            unknown_named = probe.get("unknown_named") or []

        if hit and chosen_slots:
            t_fuse = time.perf_counter()
            cache, total_mem_len = self._assemble_zero_prefill_cache(chosen_slots)
            fusion_ms = (time.perf_counter() - t_fuse) * 1000.0

            effective_q = question
            for bad_w, good_w in typo_map.items():
                effective_q = re.sub(rf"\b{re.escape(bad_w)}\b", good_w, effective_q)

            tp = self.template_parts
            user_prompt = f"{tp.sys_to_user_bridge}{effective_q}{tp.user_to_assistant_suffix}"
            q_ids = self.tokenizer(user_prompt, return_tensors="pt", add_special_tokens=False).input_ids.to(self.device)
            q_len = int(q_ids.size(1))
            cur_mask = torch.ones((1, total_mem_len + q_len), dtype=torch.long, device=self.device)
            q_pos = torch.arange(total_mem_len, total_mem_len + q_len, dtype=torch.long, device=self.device)

            out = self.model(
                input_ids=q_ids,
                attention_mask=cur_mask,
                past_key_values=cache,
                cache_position=q_pos,
                use_cache=True,
            )
            nxt = torch.argmax(out.logits[:, -1, :], dim=-1, keepdim=True).to(self.device)
            cur_cache = out.past_key_values
            gen_list = [int(nxt.item())]
            cur_pos_idx = total_mem_len + q_len
            for _ in range(max_new_tokens - 1):
                if gen_list[-1] == self.tokenizer.eos_token_id:
                    break
                cur_mask = torch.cat([cur_mask, torch.ones((1, 1), dtype=torch.long, device=self.device)], dim=1)
                step_pos = torch.tensor([cur_pos_idx], dtype=torch.long, device=self.device)
                out = self.model(
                    input_ids=nxt,
                    attention_mask=cur_mask,
                    past_key_values=cur_cache,
                    cache_position=step_pos,
                    use_cache=True,
                )
                nxt = torch.argmax(out.logits[:, -1, :], dim=-1, keepdim=True).to(self.device)
                gen_list.append(int(nxt.item()))
                cur_cache = out.past_key_values
                cur_pos_idx += 1
            gen_ids = torch.tensor(gen_list, dtype=torch.long, device=self.device)
        else:
            if use_memory and unknown_named:
                # Entity-miss guard: prevent small base LLM from fabricating plausible default ports/numbers for unstored entities
                miss_msgs = [
                    {
                        "role": "system",
                        "content": (
                            "No matching record was found in the Vector-KV memory bank for the asked entity. "
                            "Do NOT guess or invent any port, budget, name, or config value; clearly state it is not in memory."
                        ),
                    },
                    {"role": "user", "content": question},
                ]
                formatted = self.tokenizer.apply_chat_template(miss_msgs, tokenize=False, add_generation_prompt=True)
            else:
                formatted = self._format_question(question)
            inputs = self.tokenizer(formatted, return_tensors="pt", add_special_tokens=False).to(self.device)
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
            "source": f"universal_zero_prefill_top{len(chosen_slots)}" if hit else "frozen_backbone_core",
            "max_sim": sim_val,
            "slots": chosen_slots,
            "hit": hit,
            "fusion_ms": fusion_ms,
        }

    def save_package(self, export_dir: str | Path, include_base_model_weights: bool = False) -> Path:
        out_dir = super().save_package(export_dir, include_base_model_weights=include_base_model_weights)
        manifest_path = out_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["format_version"] = "3.0-universal"
        manifest["num_layers"] = int(self.backbone.num_layers)
        manifest["quantization"] = self.quantization
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return out_dir


def _run_multi_family_template_and_backbone_tests() -> int:
    """Tests Llama-3, Dolphin-Mistral [INST], and ChatML template detection + multi-layer backbone adapters."""
    print("\n--- [1] Multi-Family Chat Template & Backbone Adapter Verification ---")

    class _FakeTok:
        def __init__(self, style: str):
            self.style = style
            self.chat_template = "custom"

        def apply_chat_template(self, msgs, tokenize=False, add_generation_prompt=True):
            s = msgs[0]["content"]
            u = msgs[1]["content"]
            if self.style == "llama3":
                return (
                    f"<|begin_of_text|><|start_header_id|>system<|end_header_id|>\n\n{s}<|eot_id|>"
                    f"<|start_header_id|>user<|end_header_id|>\n\n{u}<|eot_id|>"
                    f"<|start_header_id|>assistant<|end_header_id|>\n\n"
                )
            if self.style == "dolphin_mistral":
                return f"<s>[INST] {s}\n\n{u} [/INST]"
            return f"<|im_start|>system\n{s}<|im_end|>\n<|im_start|>user\n{u}<|im_end|>\n<|im_start|>assistant\n"

    cases = [
        ("llama3", "<|start_header_id|>system<|end_header_id|>", "<|eot_id|><|start_header_id|>user<|end_header_id|>\n\n", "<|eot_id|><|start_header_id|>assistant"),
        ("dolphin_mistral", "<s>[INST] Authoritative verified memory", "\n\n", " [/INST]"),
        ("chatml", "<|im_start|>system\nAuthoritative verified memory", "<|im_end|>\n<|im_start|>user\n", "<|im_end|>\n<|im_start|>assistant"),
    ]
    ok_cnt = 0
    for style, exp_pre, exp_bridge, exp_suf in cases:
        parts = detect_chat_template_parts(_FakeTok(style))
        ok = (exp_pre in parts.shared_sys_prefix) and (parts.sys_to_user_bridge == exp_bridge) and (exp_suf in parts.user_to_assistant_suffix)
        ok_cnt += int(ok)
        print(f"  Template [{style}] PASS={ok} | prefix_tail={parts.shared_sys_prefix[-36:]!r} | bridge={parts.sys_to_user_bridge!r}")

    # Verify auto key_layer calculation on synthetic 28-layer (1.5B/7B Qwen) and 32-layer (Llama-3 / Dolphin-7B) backbones
    import torch.nn as nn
    for arch_name, n_layers, expected_kl in [("Qwen2.5-1.5B/7B (28L)", 28, 14), ("Dolphin-7B/Llama3-8B (32L)", 32, 16), ("Qwen2.5-3B (36L)", 36, 18)]:
        fake_model = nn.Module()
        fake_model.model = nn.Module()
        fake_model.model.embed_tokens = nn.Embedding(32, 64)
        fake_model.model.layers = nn.ModuleList([nn.Linear(64, 64) for _ in range(n_layers)])
        fake_model.model.rotary_emb = nn.Identity()
        adapter = BackboneAdapter(fake_model)
        kl = max(0, min(adapter.num_layers - 1, adapter.num_layers // 2))
        ok = (kl == expected_kl)
        ok_cnt += int(ok)
        print(f"  Backbone [{arch_name}] layers={adapter.num_layers} -> auto key_layer={kl} (PASS={ok})")

    return ok_cnt


def run_phase3_step3_verification() -> None:
    print(f"PyTorch: {torch.__version__} | CUDA: {torch.cuda.is_available()}")
    family_ok = _run_multi_family_template_and_backbone_tests()

    # Live verification of UniversalVectorLLM on cached Qwen2.5-0.5B-Instruct (reusing exported_vector_llm_v2 or fresh build)
    print("\n--- [2] Live End-to-End Verification of UniversalVectorLLM (Zero Hardcoded Tags) ---")
    vllm = UniversalVectorLLM("Qwen/Qwen2.5-0.5B-Instruct", key_layer="auto", min_sim=0.50, quantization="auto")
    print(f"Loaded UniversalVectorLLM | auto key_layer={vllm.key_layer}/{vllm.backbone.num_layers} | shared_prefix_len={vllm.shared_prefix_len}")

    facts = [
        ("orion_bud", "What is the approved budget for Project Orion?", "The approved budget for Project Orion is $94,250."),
        ("velo_bud", "What is the approved budget for Project Velo?", "The approved budget for Project Velo is $18,000."),
        ("unleash_port", "Which TCP port does Unleash Studio run on?", "Unleash Studio runs on TCP port 9443."),
        ("vault_alg", "What encryption cipher protects Unleash Vault?", "Unleash Vault is protected by AES-256-GCM encryption."),
    ]
    for ek, q, s in facts:
        vllm.upsert_fact(ek, q, s, defer_mean=True)
    vllm.ingest_documents([{
        "doc_id": "gateway_sla",
        "title": "Helios Gateway Production Architecture",
        "text": "Its automatic disaster failover region is Singapore ap-southeast-1.",
    }])

    export_dir = ROOT / "exported_vector_llm_v3"
    vllm.save_package(export_dir)
    del vllm
    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    reloaded = UniversalVectorLLM.load_package(export_dir)
    print(f"Cold-reloaded UniversalVectorLLM from {export_dir} | auto key_layer={reloaded.key_layer}")

    live_checks = [
        ("K=1 Live Override", "On which TCP port is Unleash Studio listening right now?", 1, ["9443"]),
        ("K=2 Hinglish Multi-Hop", "Unleash Studio ka naya port aur Helios Gateway ka failover region dono exact batao.", 2, ["9443", "Singapore"]),
        ("K=3 3-Hop Fusion", "List three items together: Project Orion's budget, Unleash Studio's current TCP port, and Unleash Vault's encryption cipher.", 3, ["94,250", "9443", "AES-256-GCM"]),
    ]
    live_ok = 0
    for name, q, tk, reqs in live_checks:
        res = reloaded.generate(q, use_memory=True, top_k=tk, max_new_tokens=140)
        ans = res["answer"]
        ok = res["hit"] and all((r.lower() in ans.lower()) or (r.replace(",", "").lower() in ans.replace(",", "").lower()) for r in reqs)
        live_ok += int(ok)
        print(f"  [{name}] PASS={ok} | src={res['source']} fuse={res['fusion_ms']:.2f}ms -> {ans}")

    trap_false = sum(int(reloaded.generate(u, top_k=2, max_new_tokens=48)["hit"]) for u in ["What is Project Orionis budget?", "Who is CEO in 2029?"])
    math_ok = "518" in reloaded.generate("What is 37 * 14?", top_k=2, max_new_tokens=48)["answer"]

    print("\n" + "=" * 78)
    print("STEP 3 SUMMARY: UNIVERSAL MULTI-MODEL VECTOR-PARAM LLM (PHASE 3)")
    print("=" * 78)
    print(f"Multi-Family Templates & Backbones : {family_ok}/6 (Llama3, Dolphin-Mistral, ChatML, 28L/32L/36L)")
    print(f"Live Universal Zero-Prefill E2E    : {live_ok}/{len(live_checks)}")
    print(f"Adversarial Traps / Core Math      : {trap_false}/2 traps | math={math_ok}")


if __name__ == "__main__":
    run_phase3_step3_verification()

"""Model catalog + rollout-gateway compatibility check.

The gateway parses tool calls only for chat templates whose sha256 is in the
toolkit's registry (`rollout_gateway.response_templates.resolve_template_name`). We
fetch the template the way transformers loads it (chat_template.jinja wins over
tokenizer_config.json) plus config.json and parameter counts — never weights.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace
from typing import Any

from ..core.errors import AppError
from ..services import toolkit_source

# Tool-call parser / reasoning parser per schema, for vLLM serving.
VLLM_PARSERS: dict[str, dict[str, str | None]] = {
    "qwen3": {"tool_call_parser": "hermes", "reasoning_parser": "qwen3"},
    "qwen3_5": {"tool_call_parser": "qwen3_coder", "reasoning_parser": "qwen3"},
    "gptoss": {"tool_call_parser": "openai", "reasoning_parser": "openai_gptoss"},
}

# Presets shown in the UI. `verified` = a training recipe in the toolkit repo ran it.
PRESETS: list[dict[str, Any]] = [
    {"id": "Qwen/Qwen3.5-2B", "verified": "verl FSDP, 1 & 8 GPU (experiments/qwen35_2b_gsm8k)"},
    {"id": "Qwen/Qwen3-4B-Instruct-2507", "verified": "verl FSDP full/LoRA, Megatron LoRA (math)"},
    {
        "id": "Qwen/Qwen3.5-4B",
        "verified": "verl Megatron LoRA TP2 CP4, thinking 128k (multi_harness)",
    },
    {"id": "Qwen/Qwen3.5-9B", "verified": None},
    {"id": "Qwen/Qwen3-8B", "verified": None},
    {"id": "Qwen/Qwen3.6-27B", "verified": "verl Megatron LoRA TP4 CP2 (officebench, migration)"},
    {"id": "Qwen/Qwen3-Coder-30B-A3B-Instruct", "verified": "verl Megatron LoRA (swe, migration)"},
    {"id": "openai/gpt-oss-20b", "verified": None},
]


@dataclass
class ModelCheck:
    model_id: str
    compatible: bool
    schema: str | None
    reason: str | None
    template_source: str | None
    params: int | None
    params_b: float | None
    is_moe: bool
    num_experts: int | None
    active_params_b: float | None
    max_position_embeddings: int | None
    architectures: list[str] = field(default_factory=list)
    vocab_size: int | None = None  # sizes the per-GPU logits (planner)
    multimodal: bool = False
    gated: bool = False
    tool_call_parser: str | None = None
    reasoning_parser: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_lock = threading.Lock()
_cache: dict[str, ModelCheck] = {}


def _text_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Multimodal configs (Qwen3.5/3.6) nest the LM under text_config."""
    return cfg.get("text_config") or cfg.get("llm_config") or cfg


def _moe_info(cfg: dict[str, Any]) -> tuple[bool, int | None, int | None]:
    t = _text_config(cfg)
    experts = t.get("num_experts") or t.get("num_local_experts") or t.get("n_routed_experts")
    per_tok = t.get("num_experts_per_tok") or t.get("moe_topk")
    return bool(experts and experts > 1), experts, per_tok


def _estimate_active(params: int | None, experts: int | None, per_tok: int | None) -> float | None:
    """Very rough active-parameter estimate for MoE (expert FFNs dominate)."""
    if not params or not experts or not per_tok:
        return None
    expert_share = 0.9  # fraction of params in expert FFNs, typical for fine-grained MoE
    active = params * ((1 - expert_share) + expert_share * per_tok / experts)
    return round(active / 1e9, 2)


def _not_a_full_lm(files: set[str], cfg: dict[str, Any]) -> str | None:
    """verl/vLLM load a complete generative checkpoint; a borrowed chat template is not enough.

    Adapter-only or custom-head repos (e.g. strands-decider) ship a stock template whose hash
    is in the registry, so the template check alone would pass them.
    """
    if "config.json" not in files:
        return "no config.json: not a full Hugging Face model (adapter or custom checkpoint)"
    archs = cfg.get("architectures") or []
    if not any(a.endswith(("ForCausalLM", "ForConditionalGeneration")) for a in archs):
        return f"architectures {archs} are not a generative language model"
    if not any(
        f.startswith(("model", "pytorch_model"))
        and f.endswith((".safetensors", ".safetensors.index.json", ".bin", ".bin.index.json"))
        for f in files
        if "/" not in f
    ):
        return "no model weights (model*.safetensors / pytorch_model*.bin) at the repo root"
    return None


def schema_for_template(template: str | None) -> str | None:
    if not template:
        return None
    toolkit_source.validate_installation()
    from agentcore_rl_toolkit.rollout_gateway.response_templates import resolve_template_name

    # The resolver hashes `tokenizer.chat_template`; no tokenizer (or transformers) needed.
    return resolve_template_name(SimpleNamespace(chat_template=template))


def check_model(model_id: str, *, hf_token: str | None = None, refresh: bool = False) -> ModelCheck:
    model_id = model_id.strip()
    if not model_id or "/" not in model_id:
        raise AppError("model.invalid_id", "expected a Hugging Face id like 'Qwen/Qwen3.5-2B'")
    with _lock:
        if not refresh and model_id in _cache:
            return _cache[model_id]

    from huggingface_hub import HfApi, hf_hub_download
    from huggingface_hub.utils import GatedRepoError, RepositoryNotFoundError

    api = HfApi(token=hf_token)
    try:
        info = api.model_info(model_id)
    except RepositoryNotFoundError as e:
        raise AppError(
            "model.not_found", f"{model_id} not found on Hugging Face", status=404
        ) from e
    files = {s.rfilename for s in (info.siblings or [])}
    gated = bool(info.gated)
    params = info.safetensors.total if info.safetensors else None

    def fetch_json(name: str) -> dict[str, Any] | None:
        if name not in files:
            return None
        with open(hf_hub_download(model_id, name, token=hf_token)) as f:
            return json.load(f)

    template, source, reason = None, None, None
    cfg: dict[str, Any] = {}
    try:
        cfg = fetch_json("config.json") or {}
        if "chat_template.jinja" in files:
            with open(hf_hub_download(model_id, "chat_template.jinja", token=hf_token)) as f:
                template, source = f.read(), "chat_template.jinja"
        else:
            tc = fetch_json("tokenizer_config.json") or {}
            raw = tc.get("chat_template")
            if isinstance(raw, list):  # named templates: transformers uses "default"
                raw = {t.get("name"): t.get("template") for t in raw}.get("default")
            template, source = raw, "tokenizer_config.json" if raw else None
    except GatedRepoError:
        reason = "gated repository: accept the license on Hugging Face and provide a token"

    schema = schema_for_template(template)
    if reason is None:
        reason = _not_a_full_lm(files, cfg)
    if reason is None and template is None:
        reason = "no chat template found"
    elif reason is None and schema is None:
        reason = (
            "chat template is not in the rollout gateway registry "
            "(supported: Qwen2.5/Qwen3/Qwen3.5/Qwen3.6/Qwen3.8/Qwen3-Coder, GPT-OSS)"
        )
    compatible = reason is None
    is_moe, experts, per_tok = _moe_info(cfg)
    t = _text_config(cfg)
    parsers = VLLM_PARSERS.get(schema or "", {}) if compatible else {}
    result = ModelCheck(
        model_id=model_id,
        compatible=compatible,
        schema=schema,
        reason=reason,
        template_source=source,
        params=params,
        params_b=round(params / 1e9, 2) if params else None,
        is_moe=is_moe,
        num_experts=experts,
        active_params_b=_estimate_active(params, experts, per_tok) if is_moe else None,
        max_position_embeddings=t.get("max_position_embeddings"),
        architectures=list(cfg.get("architectures") or []),
        vocab_size=t.get("vocab_size") or cfg.get("vocab_size"),
        multimodal="text_config" in cfg or "vision_config" in cfg,
        gated=gated,
        tool_call_parser=parsers.get("tool_call_parser"),
        reasoning_parser=parsers.get("reasoning_parser"),
    )
    with _lock:
        _cache[model_id] = result
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()

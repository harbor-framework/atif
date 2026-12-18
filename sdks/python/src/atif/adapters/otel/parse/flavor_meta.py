# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Ecosystem flavor metadata extractors: ADK usage, model params, and raw tool defs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .salvage import attr_float, attr_get, attr_int, decode_payload, is_pure_digits

_ADK_REQUEST_KEY = "gcp.vertex.agent.llm_request"
_ADK_RESPONSE_KEY = "gcp.vertex.agent.llm_response"
_INVOCATION_PARAM_KEYS = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "max_tokens",
        "frequency_penalty",
        "presence_penalty",
        "seed",
    }
)


_KNOWN_MODALITIES = frozenset({"image", "audio", "video", "document"})
_INT64_MAX = (1 << 63) - 1


def _adk_usage_mapping(amap: Mapping[str, Any]) -> Mapping[str, Any] | None:
    dec = decode_payload(attr_get(amap, _ADK_RESPONSE_KEY))
    if dec is None or not isinstance(dec.value, Mapping):
        return None
    usage = dec.value.get("usage_metadata")
    if not isinstance(usage, Mapping):
        usage = dec.value.get("usageMetadata")
    return usage if isinstance(usage, Mapping) else None


def extract_adk_usage(maps: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Extracts token counts from ADK `gcp.vertex.agent.llm_response` `usage_metadata`."""
    for amap in maps:
        usage = _adk_usage_mapping(amap)
        if usage is None:
            continue
        out: dict[str, int] = {}
        for dst, keys in (
            ("input_tokens", ("prompt_token_count", "promptTokenCount")),
            ("output_tokens", ("candidates_token_count", "candidatesTokenCount")),
            ("cache_read_tokens", ("cached_content_token_count", "cachedContentTokenCount")),
            ("reasoning_tokens", ("thoughts_token_count", "thoughtsTokenCount")),
        ):
            val = attr_int(usage, keys)
            if val is not None:
                out[dst] = val
        if out:
            return out
    return {}


def _norm_modality(raw: Any) -> str:
    s = str(raw or "text").strip().lower().removeprefix("modality_")
    return s if s in _KNOWN_MODALITIES else "text"


def extract_adk_granular_usage(
    maps: Sequence[Mapping[str, Any]],
    *,
    model_name: str | None = None,
) -> list[dict[str, Any]]:
    """Extracts per-modality `GranularTokenUsage` entries from ADK `usage_metadata` details."""
    for amap in maps:
        usage = _adk_usage_mapping(amap)
        if usage is None:
            continue
        prompt_det = usage.get("prompt_tokens_details") or usage.get("promptTokensDetails")
        cand_det = usage.get("candidates_tokens_details") or usage.get("candidatesTokensDetails")
        if not isinstance(prompt_det, list) and not isinstance(cand_det, list):
            continue
        by_mod: dict[str, list[int]] = {}
        for item in prompt_det if isinstance(prompt_det, list) else ():
            if not isinstance(item, Mapping):
                continue
            tok = attr_int(item, ("token_count", "tokenCount"))
            if tok is not None and tok > 0:
                slot = by_mod.setdefault(_norm_modality(item.get("modality")), [0, 0])
                slot[0] += tok
        for item in cand_det if isinstance(cand_det, list) else ():
            if not isinstance(item, Mapping):
                continue
            tok = attr_int(item, ("token_count", "tokenCount"))
            if tok is not None and tok > 0:
                slot = by_mod.setdefault(_norm_modality(item.get("modality")), [0, 0])
                slot[1] += tok
        if not by_mod:
            continue
        out: list[dict[str, Any]] = []
        for mod in sorted(by_mod):
            in_t, out_t = by_mod[mod]
            entry: dict[str, Any] = {"modality": mod}
            if model_name:
                entry["model_name"] = model_name
            if in_t > 0:
                entry["input_tokens"] = min(_INT64_MAX, in_t)
            if out_t > 0:
                entry["output_tokens"] = min(_INT64_MAX, out_t)
            out.append(entry)
        return out
    return []


def extract_flavor_model_params(attrs: Mapping[str, Any]) -> dict[str, Any]:
    """Extracts OpenInference `llm.invocation_parameters` and Vercel `ai.settings.*` params."""
    params: dict[str, Any] = {}
    inv = decode_payload(attr_get(attrs, "llm.invocation_parameters"))
    if inv is not None and isinstance(inv.value, Mapping):
        for k, v in inv.value.items():
            if k in _INVOCATION_PARAM_KEYS and v is not None:
                params[k] = v
    int_specs = (
        ("max_tokens", ("ai.settings.maxOutputTokens", "ai.settings.maxTokens")),
        ("top_k", ("ai.settings.topK",)),
        ("seed", ("ai.settings.seed",)),
    )
    for dst, keys in int_specs:
        if dst not in params:
            iv = attr_int(attrs, keys)
            if iv is not None:
                params[dst] = iv
    flt_specs = (
        ("temperature", ("ai.settings.temperature",)),
        ("top_p", ("ai.settings.topP",)),
        ("frequency_penalty", ("ai.settings.frequencyPenalty",)),
        ("presence_penalty", ("ai.settings.presencePenalty",)),
    )
    for dst, keys in flt_specs:
        if dst not in params:
            fv = attr_float(attrs, keys)
            if fv is not None:
                params[dst] = fv
    return params


def extract_flavor_raw_tools(attrs: Mapping[str, Any]) -> list[Any]:
    """Extracts raw tool definition dicts from Vercel, OpenInference, OpenLLMetry, and ADK."""
    raw_items: list[Any] = []
    vercel = decode_payload(attr_get(attrs, "ai.prompt.tools"))
    if vercel is not None and isinstance(vercel.value, list):
        raw_items.extend(vercel.value)

    oi_tools: dict[int, Any] = {}
    ol_funcs: dict[int, dict[str, Any]] = {}
    for k, v in attrs.items():
        norm_k = k.removeprefix("gcp.label.")
        if norm_k.startswith("llm.tools.") and norm_k.endswith(".tool.json_schema"):
            mid = norm_k[len("llm.tools.") : -len(".tool.json_schema")]
            if is_pure_digits(mid):
                idx = int(mid)
                if k == norm_k or idx not in oi_tools:
                    oi_tools[idx] = v
        elif norm_k.startswith("llm.request.functions."):
            rest = norm_k[len("llm.request.functions.") :]
            idx_s, _, tail = rest.partition(".")
            if is_pure_digits(idx_s) and tail:
                slot = ol_funcs.setdefault(int(idx_s), {})
                if k == norm_k or tail not in slot:
                    slot[tail] = v

    for idx in sorted(oi_tools):
        dec = decode_payload(oi_tools[idx])
        if dec is not None:
            raw_items.append(dec.value)
    for idx in sorted(ol_funcs):
        obj: dict[str, Any] = {}
        for fk, fv in ol_funcs[idx].items():
            dec = decode_payload(fv)
            obj[fk] = dec.value if dec is not None else fv
        raw_items.append(obj)

    adk_req = decode_payload(attr_get(attrs, _ADK_REQUEST_KEY))
    if adk_req is not None and isinstance(adk_req.value, Mapping):
        cfg = adk_req.value.get("config")
        if isinstance(cfg, Mapping) and isinstance(cfg.get("tools"), list):
            for tool in cfg["tools"]:
                if isinstance(tool, Mapping) and isinstance(
                    tool.get("function_declarations"), list
                ):
                    raw_items.extend(tool["function_declarations"])
    return raw_items

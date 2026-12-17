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

"""Token usage, cost, and latency metric extraction from OTel GenAI/ecosystem attributes."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from atif.adapters._common.normalize import normalize_token_metrics

from .flavor_meta import extract_adk_granular_usage, extract_adk_usage
from .salvage import attr_float, attr_int, attr_str

_ADDITIVE_INPUT_TOKEN_KEYS = (
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.prompt_tokens",
    "ai.usage.promptTokens",
)
_INCLUSIVE_INPUT_TOKEN_KEYS = ("ai.usage.inputTokens", "llm.token_count.prompt")
_GENAI_OUTPUT_TOKEN_KEYS = ("gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens")
_INCLUSIVE_OUTPUT_TOKEN_KEYS = (
    "llm.token_count.completion",
    "ai.usage.completionTokens",
    "ai.usage.outputTokens",
)
_INCLUSIVE_REASONING_KEYS = (
    "gen_ai.usage.reasoning.output_tokens",
    "gen_ai.usage.output_tokens_details.reasoning",
    "gen_ai.usage.completion_tokens_details.reasoning_tokens",
    "llm.token_count.completion_details.reasoning",
    "ai.usage.reasoningTokens",
)
_SEMCONV_CACHE_KEYS = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
)
_LEGACY_CACHE_KEYS = (
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
)
_SEMCONV_REASONING_KEYS = (
    "gen_ai.usage.reasoning.output_tokens",
    "gen_ai.usage.text.output_tokens",
)
_INT64_MAX = (1 << 63) - 1
_GOOGLE_GEMINI_PROVIDERS = frozenset(
    {
        "google",
        "google_genai",
        "google_vertex",
        "vertex_ai",
        "gcp.vertex_ai",
        "gcp.gen_ai",
        "gcp.gemini",
        "gcp.vertex.agent",
        "gemini",
    }
)
_CACHE_READ_KEYS = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "gen_ai.usage.experimental.cache_read.input_tokens",
    "gen_ai.usage.cached_tokens",
    "gen_ai.usage.cached_content_tokens",
    "gen_ai.usage.input_tokens_details.cached",
    "llm.token_count.prompt_details.cache_read",
    "ai.usage.cachedInputTokens",
)
_CACHE_WRITE_KEYS = (
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
    "gen_ai.usage.experimental.cache_creation.input_tokens",
    "llm.token_count.prompt_details.cache_write",
)
_REASONING_TOKEN_KEYS = (
    "gen_ai.usage.reasoning.output_tokens",
    "gen_ai.usage.reasoning_tokens",
    "gen_ai.usage.experimental.reasoning_tokens",
    "gen_ai.usage.thoughts_tokens",
    "gen_ai.usage.output_tokens_details.reasoning",
    "gen_ai.usage.completion_tokens_details.reasoning_tokens",
    "llm.token_count.completion_details.reasoning",
    "ai.usage.reasoningTokens",
)
_COST_KEYS = ("gen_ai.usage.cost", "gen_ai.cost.total", "llm.cost.total", "gen_ai.cost.usd")
_TTFT_SECS_KEYS = ("gen_ai.server.time_to_first_token", "gen_ai.client.time_to_first_token")
_TTFT_MS_KEYS = (
    "gen_ai.client.time_to_first_token_ms",
    "gen_ai.latency.time_to_first_token_ms",
    "llm.latency.time_to_first_token_ms",
    "ai.response.msToFirstChunk",
)
_RESPONSE_ID_KEYS = ("gen_ai.response.id", "llm.response.id", "ai.response.id")


def _clamp_non_neg(val: int | None) -> int | None:
    return min(_INT64_MAX, max(0, val)) if val is not None else None


def extract_step_metrics(
    eff_attrs: Mapping[str, Any],
    *,
    duration_ms: float | None,
    response_id: str | None,
) -> dict[str, Any] | None:
    """Extracts ATIF v2.0 `StepMetrics` from span, log, or ADK dump attributes."""
    provider = (
        attr_str(
            eff_attrs,
            ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "ai.model.provider"),
        )
        or ""
    ).lower()
    raw_model = attr_str(
        eff_attrs,
        ("gen_ai.response.model", "gen_ai.request.model", "llm.model_name", "ai.model.id"),
    )
    model = (raw_model or "").lower()

    adk_usage = extract_adk_usage((eff_attrs,))
    raw_in = _clamp_non_neg(attr_int(eff_attrs, _ADDITIVE_INPUT_TOKEN_KEYS))
    inclusive_in = _clamp_non_neg(attr_int(eff_attrs, _INCLUSIVE_INPUT_TOKEN_KEYS))
    raw_out = _clamp_non_neg(attr_int(eff_attrs, _GENAI_OUTPUT_TOKEN_KEYS))
    inclusive_out = _clamp_non_neg(attr_int(eff_attrs, _INCLUSIVE_OUTPUT_TOKEN_KEYS))
    out_tok = raw_out if raw_out is not None else inclusive_out
    out_from_adk = False
    if out_tok is None and "output_tokens" in adk_usage:
        out_tok = _clamp_non_neg(adk_usage.get("output_tokens"))
        out_from_adk = out_tok is not None
    cache_read = _clamp_non_neg(attr_int(eff_attrs, _CACHE_READ_KEYS))
    if cache_read is None:
        cache_read = _clamp_non_neg(adk_usage.get("cache_read_tokens"))
    cache_write = _clamp_non_neg(attr_int(eff_attrs, _CACHE_WRITE_KEYS))
    reasoning_tok = _clamp_non_neg(attr_int(eff_attrs, _REASONING_TOKEN_KEYS))
    if reasoning_tok is None:
        reasoning_tok = _clamp_non_neg(adk_usage.get("reasoning_tokens"))

    cost_usd = attr_float(eff_attrs, _COST_KEYS)
    ttft_sec = attr_float(eff_attrs, _TTFT_SECS_KEYS)
    ttft_ms: float | None = None
    if ttft_sec is not None and ttft_sec >= 0:
        scaled_ttft = ttft_sec * 1000.0
        if math.isfinite(scaled_ttft):
            ttft_ms = round(scaled_ttft, 3)
    if ttft_ms is None:
        ttft_ms = attr_float(eff_attrs, _TTFT_MS_KEYS)
    eff_resp_id = response_id or attr_str(eff_attrs, _RESPONSE_ID_KEYS)

    base_in: int | None = raw_in if raw_in is not None else inclusive_in
    if base_in is None:
        base_in = _clamp_non_neg(adk_usage.get("input_tokens"))
    is_anthropic_or_bedrock = (
        provider in ("anthropic", "aws.bedrock")
        or "anthropic" in provider
        or "bedrock" in provider
        or (
            (not provider or provider in ("vertex_ai", "gcp.vertex_ai", "google_cloud"))
            and "claude" in model
        )
    )
    has_semconv_cache = attr_int(eff_attrs, _SEMCONV_CACHE_KEYS) is not None
    has_legacy_cache = attr_int(eff_attrs, _LEGACY_CACHE_KEYS) is not None
    if cache_write is not None and (cache_read or 0) + cache_write > _INT64_MAX:
        cache_write = max(0, _INT64_MAX - (cache_read or 0))
    cache_sum = min(_INT64_MAX, (cache_read or 0) + (cache_write or 0))
    additive_cache = (
        base_in is not None
        and cache_sum > 0
        and (
            base_in < cache_sum
            or (
                raw_in is not None
                and is_anthropic_or_bedrock
                and has_legacy_cache
                and not has_semconv_cache
            )
        )
    )

    has_semconv_reasoning = attr_int(eff_attrs, _SEMCONV_REASONING_KEYS) is not None
    has_inclusive_reasoning = attr_int(eff_attrs, _INCLUSIVE_REASONING_KEYS) is not None
    is_google_or_gemini = not is_anthropic_or_bedrock and (
        provider in _GOOGLE_GEMINI_PROVIDERS
        or (provider in ("", "google_cloud") and "gemini" in model)
    )
    out_from_exclusive_source = raw_out is not None or out_from_adk
    additive_reasoning = (
        out_tok is not None
        and reasoning_tok is not None
        and reasoning_tok > 0
        and (
            out_tok < reasoning_tok
            or (
                out_from_exclusive_source
                and (is_google_or_gemini or out_from_adk)
                and not has_semconv_reasoning
                and not has_inclusive_reasoning
            )
        )
    )

    metrics: dict[str, Any] = dict(
        normalize_token_metrics(
            base_in,
            out_tok,
            cache_read=cache_read,
            cache_write=cache_write,
            reasoning=reasoning_tok,
            additive_cache=additive_cache,
            additive_reasoning=additive_reasoning,
        )
    )
    for tok_k in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
    ):
        if tok_k in metrics:
            metrics[tok_k] = min(_INT64_MAX, metrics[tok_k])
    if cost_usd is not None and cost_usd >= 0:
        metrics["cost_usd"] = cost_usd
        metrics["cost_source"] = "reported"
    if ttft_ms is not None and math.isfinite(ttft_ms) and ttft_ms >= 0:
        metrics["time_to_first_token_ms"] = ttft_ms
    if duration_ms is not None and math.isfinite(duration_ms) and duration_ms >= 0:
        metrics["duration_ms"] = round(duration_ms, 3)
    if eff_resp_id:
        metrics["response_id"] = eff_resp_id
    granular = extract_adk_granular_usage((eff_attrs,), model_name=raw_model)
    if granular:
        metrics["granular"] = granular
    return metrics or None

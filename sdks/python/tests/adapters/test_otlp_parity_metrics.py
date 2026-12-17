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

"""Parity tests for SemConv-gated cache, reasoning, and granular token accounting."""

from __future__ import annotations

import json

from atif.adapters.otel.parse.metrics import extract_step_metrics
from atif.v2 import StepMetrics


def test_anthropic_and_bedrock_semconv_gated_cache_accounting() -> None:
    # SemConv dotted cache attr on Anthropic with raw_in >= cache_sum: already inclusive.
    semconv = extract_step_metrics(
        {
            "gen_ai.provider.name": "anthropic",
            "gen_ai.request.model": "claude-sonnet-4-6",
            "gen_ai.usage.input_tokens": 200,
            "gen_ai.usage.cache_read.input_tokens": 120,
            "gen_ai.usage.cache_creation.input_tokens": 30,
        },
        duration_ms=None,
        response_id=None,
    )
    assert semconv is not None
    assert StepMetrics.model_validate(semconv).input_tokens == 200

    # SemConv dotted cache attr when raw_in < cache_sum: adds to keep ATIF inclusive invariant.
    small_in = extract_step_metrics(
        {
            "gen_ai.provider.name": "anthropic",
            "gen_ai.usage.input_tokens": 100,
            "gen_ai.usage.cache_read.input_tokens": 500,
            "gen_ai.usage.cache_creation.input_tokens": 50,
        },
        duration_ms=None,
        response_id=None,
    )
    assert small_in is not None and StepMetrics.model_validate(small_in).input_tokens == 650

    # Legacy underscored cache attrs on Bedrock / Claude without SemConv: additive.
    for attrs in (
        {
            "gen_ai.provider.name": "aws.bedrock",
            "gen_ai.usage.input_tokens": 200,
            "gen_ai.usage.cache_read_input_tokens": 100,
            "gen_ai.usage.cache_creation_input_tokens": 25,
        },
        {
            "gen_ai.provider.name": "bedrock_runtime",
            "gen_ai.usage.input_tokens": 200,
            "gen_ai.usage.cache_read_input_tokens": 60,
        },
        {
            "gen_ai.request.model": "claude-3-7-sonnet",
            "gen_ai.usage.input_tokens": 200,
            "gen_ai.usage.cache_read_input_tokens": 80,
        },
    ):
        legacy = extract_step_metrics(attrs, duration_ms=None, response_id=None)
        assert legacy is not None
        expected = (
            200 + (legacy.get("cache_read_tokens") or 0) + (legacy.get("cache_write_tokens") or 0)
        )
        assert StepMetrics.model_validate(legacy).input_tokens == expected

    # Both SemConv dotted and legacy underscored present: SemConv gates off double-counting.
    mixed = extract_step_metrics(
        {
            "gen_ai.provider.name": "anthropic",
            "gen_ai.usage.input_tokens": 300,
            "gen_ai.usage.cache_read.input_tokens": 100,
            "gen_ai.usage.cache_read_input_tokens": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert mixed is not None and mixed["input_tokens"] == 300

    # Non-Anthropic provider with legacy attr and raw_in >= cache_sum: not additive.
    openai = extract_step_metrics(
        {
            "gen_ai.provider.name": "openai",
            "gen_ai.usage.input_tokens": 300,
            "gen_ai.usage.cache_read_input_tokens": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert openai is not None and openai["input_tokens"] == 300


def test_gemini_vertex_and_adk_semconv_gated_reasoning_and_granular() -> None:
    # Google/Gemini with legacy thoughts_tokens (no SemConv reasoning/text attr): additive.
    gem_legacy = extract_step_metrics(
        {
            "gen_ai.provider.name": "google_genai",
            "gen_ai.request.model": "gemini-4-neon",
            "gen_ai.usage.output_tokens": 100,
            "gen_ai.usage.thoughts_tokens": 40,
            "gen_ai.cost.usd": 0.005,
            "gen_ai.latency.time_to_first_token_ms": 125.5,
            "llm.response.id": "resp-llm-1",
        },
        duration_ms=None,
        response_id=None,
    )
    assert gem_legacy is not None
    v_leg = StepMetrics.model_validate(gem_legacy)
    assert v_leg.output_tokens == 140
    assert v_leg.reasoning_tokens == 40
    assert v_leg.cost_usd == 0.005
    assert v_leg.time_to_first_token_ms == 125.5
    assert v_leg.response_id == "resp-llm-1"

    # Gemini with SemConv reasoning.output_tokens and raw_out >= reasoning: inclusive.
    gem_semconv = extract_step_metrics(
        {
            "gen_ai.provider.name": "vertex_ai",
            "gen_ai.request.model": "gemini-4-neon",
            "gen_ai.usage.output_tokens": 100,
            "gen_ai.usage.reasoning.output_tokens": 40,
        },
        duration_ms=None,
        response_id=None,
    )
    assert gem_semconv is not None and gem_semconv["output_tokens"] == 100

    # Gemini with SemConv text.output_tokens present alongside thoughts_tokens: inclusive.
    gem_text_semconv = extract_step_metrics(
        {
            "gen_ai.provider.name": "google",
            "gen_ai.usage.output_tokens": 100,
            "gen_ai.usage.text.output_tokens": 60,
            "gen_ai.usage.thoughts_tokens": 40,
        },
        duration_ms=None,
        response_id=None,
    )
    assert gem_text_semconv is not None and gem_text_semconv["output_tokens"] == 100

    # Any provider when raw_out < reasoning: additive.
    small_out = extract_step_metrics(
        {
            "gen_ai.provider.name": "openai",
            "gen_ai.usage.output_tokens": 20,
            "gen_ai.usage.reasoning.output_tokens": 50,
        },
        duration_ms=None,
        response_id=None,
    )
    assert small_out is not None and small_out["output_tokens"] == 70

    # OpenAI with raw_out >= reasoning: already inclusive.
    oai_out = extract_step_metrics(
        {
            "gen_ai.provider.name": "openai",
            "gen_ai.request.model": "o3",
            "gen_ai.usage.output_tokens": 120,
            "gen_ai.usage.reasoning_tokens": 40,
        },
        duration_ms=None,
        response_id=None,
    )
    assert oai_out is not None and oai_out["output_tokens"] == 120

    # ADK camelCase usageMetadata with per-modality granular usage details.
    adk_resp = {
        "usageMetadata": {
            "promptTokenCount": 300,
            "candidatesTokenCount": 60,
            "thoughtsTokenCount": 25,
            "promptTokensDetails": [
                {"modality": "TEXT", "tokenCount": 200},
                {"modality": "MODALITY_IMAGE", "tokenCount": 100},
            ],
            "candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": 60}],
        }
    }
    adk_m = extract_step_metrics(
        {
            "gen_ai.request.model": "gemini-4-neon",
            "gcp.vertex.agent.llm_response": json.dumps(adk_resp),
        },
        duration_ms=None,
        response_id=None,
    )
    assert adk_m is not None
    v_adk = StepMetrics.model_validate(adk_m)
    assert v_adk.output_tokens == 85
    assert v_adk.granular is not None and len(v_adk.granular) == 2
    by_mod = {g.modality: g for g in v_adk.granular}
    assert by_mod["image"].input_tokens == 100
    assert by_mod["text"].input_tokens == 200 and by_mod["text"].output_tokens == 60


def test_inclusive_exporters_do_not_double_count_and_adk_only_adds_reasoning() -> None:
    """OpenAI/OpenInference/Vercel inclusive keys never double-count; ADK-only adds thoughts."""
    # OpenAI-compatible exporter reporting a Gemini model with inclusive reasoning breakdown.
    oai_gem = extract_step_metrics(
        {
            "gen_ai.provider.name": "openai",
            "gen_ai.response.model": "gemini-4-neon",
            "gen_ai.usage.completion_tokens": 300,
            "gen_ai.usage.completion_tokens_details.reasoning_tokens": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert oai_gem is not None and oai_gem["output_tokens"] == 300

    # OpenInference exporter reporting a Gemini model with inclusive completion + reasoning detail.
    oi_gem = extract_step_metrics(
        {
            "llm.model_name": "gemini-4-hydrogen",
            "llm.token_count.completion": 300,
            "llm.token_count.completion_details.reasoning": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert oi_gem is not None and oi_gem["output_tokens"] == 300

    # Vercel AI SDK reporting a Gemini model with inclusive outputTokens + reasoningTokens.
    vercel_gem = extract_step_metrics(
        {
            "ai.model.id": "gemini-4-neon",
            "ai.usage.outputTokens": 300,
            "ai.usage.reasoningTokens": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert vercel_gem is not None and vercel_gem["output_tokens"] == 300

    # OpenInference inclusive prompt count on Claude with legacy cache attr: no double-counting.
    oi_claude = extract_step_metrics(
        {
            "llm.model_name": "claude-3-5-sonnet",
            "llm.token_count.prompt": 2000,
            "gen_ai.usage.cache_read_input_tokens": 1500,
        },
        duration_ms=None,
        response_id=None,
    )
    assert oi_claude is not None and oi_claude["input_tokens"] == 2000

    # ADK usage_metadata without any provider/model attrs still adds thoughts_token_count.
    adk_only = extract_step_metrics(
        {
            "gcp.vertex.agent.llm_response": json.dumps(
                {
                    "usage_metadata": {
                        "prompt_token_count": 100,
                        "candidates_token_count": 60,
                        "thoughts_token_count": 25,
                    }
                }
            )
        },
        duration_ms=None,
        response_id=None,
    )
    assert adk_only is not None
    v_adk_only = StepMetrics.model_validate(adk_only)
    assert v_adk_only.reasoning_tokens == 25
    assert v_adk_only.output_tokens == 85

    # Vertex-hosted Claude with legacy cache attrs (inclusive reasoning not double-counted)
    # and `gcp.gemini` with thoughts_tokens.
    vertex_claude = extract_step_metrics(
        {
            "gen_ai.provider.name": "vertex_ai",
            "gen_ai.request.model": "claude-3-7-sonnet",
            "gen_ai.usage.input_tokens": 500,
            "gen_ai.usage.cache_read_input_tokens": 200,
            "gen_ai.usage.output_tokens": 300,
            "gen_ai.usage.reasoning_tokens": 100,
        },
        duration_ms=None,
        response_id=None,
    )
    assert vertex_claude is not None
    assert vertex_claude["input_tokens"] == 700 and vertex_claude["output_tokens"] == 300
    gcp_gem = extract_step_metrics(
        {
            "gen_ai.provider.name": "gcp.gemini",
            "gen_ai.request.model": "gemini-4-neon",
            "gen_ai.usage.output_tokens": 100,
            "gen_ai.usage.thoughts_tokens": 40,
        },
        duration_ms=None,
        response_id=None,
    )
    assert gcp_gem is not None and gcp_gem["output_tokens"] == 140

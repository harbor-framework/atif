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

"""Fixture builders for the 5 semantic OTel flavors tested in `test_otel_conformance.py`."""

from __future__ import annotations

from typing import Any

from .helpers_otel_flavors_idx import (
    FINAL_ANSWER,
    MODEL_NAME,
    SYSTEM_PROMPT,
    TOOL_NAME,
    USER_PROMPT,
    build_adk_gcp_labels_payload,
    build_openinference_payload,
    build_openllmetry_payload,
)
from .helpers_otlp_pb import kv_double, kv_int, kv_json, kv_str

__all__ = [
    "FINAL_ANSWER",
    "MODEL_NAME",
    "SYSTEM_PROMPT",
    "TOOL_NAME",
    "USER_PROMPT",
    "build_flavor_payload",
    "wrap_spans",
]

_T0 = 1764000000_000000000
_S_ROOT = "1000000000000001"
_S_LLM1 = "1000000000000002"
_S_TOOL = "1000000000000003"
_S_LLM2 = "1000000000000004"


def _sp(
    tid: str,
    sid: str,
    name: str,
    start_off: int,
    end_off: int,
    attrs: list[dict[str, Any]],
    parent: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "traceId": tid,
        "spanId": sid,
        "name": name,
        "startTimeUnixNano": str(_T0 + start_off),
        "endTimeUnixNano": str(_T0 + end_off),
        "attributes": attrs,
    }
    if parent:
        out["parentSpanId"] = parent
    return out


def wrap_spans(
    spans: list[dict[str, Any]], service_name: str = "weather_assistant"
) -> dict[str, Any]:
    """Wraps a list of spans into a single-resource OTLP/JSON trace envelope."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [kv_str("service.name", service_name)]},
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }


def _genai_v2(tid: str) -> tuple[dict[str, Any], None]:
    u_msg = {"role": "user", "parts": [{"type": "text", "content": USER_PROMPT}]}
    t_call = {
        "role": "assistant",
        "finish_reason": "tool_calls",
        "parts": [
            {
                "type": "tool_call",
                "id": "call_1",
                "name": TOOL_NAME,
                "arguments": {"city": "Lisbon"},
            }
        ],
    }
    t_resp = {
        "role": "tool",
        "parts": [{"type": "tool_call_response", "id": "call_1", "response": "sunny"}],
    }
    final_msg = {
        "role": "assistant",
        "finish_reason": "stop",
        "parts": [{"type": "text", "content": FINAL_ANSWER}],
    }
    spans = [
        _sp(
            tid,
            _S_ROOT,
            "invoke_agent weather_assistant",
            0,
            4_000_000_000,
            [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "weather_assistant"),
                kv_str("gen_ai.conversation.id", "sess-genai"),
            ],
        ),
        _sp(
            tid,
            _S_LLM1,
            f"chat {MODEL_NAME}",
            100_000_000,
            900_000_000,
            [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_json("gen_ai.system_instructions", [{"type": "text", "content": SYSTEM_PROMPT}]),
                kv_json("gen_ai.input.messages", [u_msg]),
                kv_json("gen_ai.output.messages", [t_call]),
                kv_int("gen_ai.usage.input_tokens", 120),
                kv_int("gen_ai.usage.output_tokens", 30),
            ],
            parent=_S_ROOT,
        ),
        _sp(
            tid,
            _S_TOOL,
            f"execute_tool {TOOL_NAME}",
            1_000_000_000,
            1_500_000_000,
            [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", TOOL_NAME),
                kv_str("gen_ai.tool.call.id", "call_1"),
                kv_json("gen_ai.tool.call.arguments", {"city": "Lisbon"}),
                kv_json("gen_ai.tool.call.result", {"temp_c": 22, "condition": "sunny"}),
            ],
            parent=_S_ROOT,
        ),
        _sp(
            tid,
            _S_LLM2,
            f"chat {MODEL_NAME}",
            2_000_000_000,
            3_000_000_000,
            [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_json("gen_ai.input.messages", [u_msg, t_resp]),
                kv_json("gen_ai.output.messages", [final_msg]),
                kv_int("gen_ai.usage.input_tokens", 180),
                kv_int("gen_ai.usage.output_tokens", 20),
            ],
            parent=_S_ROOT,
        ),
    ]
    return wrap_spans(spans), None


def _vercel_ai(tid: str) -> tuple[dict[str, Any], None]:
    spans = [
        _sp(
            tid,
            _S_ROOT,
            "ai.generateText",
            0,
            4_000_000_000,
            [
                kv_str("ai.operationId", "ai.generateText"),
                kv_str("ai.telemetry.functionId", "weather_assistant"),
                kv_str("ai.model.id", MODEL_NAME),
                kv_str("ai.model.provider", "google.vertex"),
                kv_double("ai.settings.temperature", 0.2),
            ],
        ),
        _sp(
            tid,
            _S_LLM1,
            "ai.generateText.doGenerate",
            100_000_000,
            900_000_000,
            [
                kv_str("ai.operationId", "ai.generateText.doGenerate"),
                kv_str("ai.model.id", MODEL_NAME),
                kv_json(
                    "ai.prompt.messages",
                    [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": USER_PROMPT},
                    ],
                ),
                kv_json("ai.prompt.tools", [{"type": "function", "name": TOOL_NAME}]),
                kv_json(
                    "ai.response.toolCalls",
                    [{"toolCallId": "call_1", "toolName": TOOL_NAME, "args": '{"city":"Lisbon"}'}],
                ),
                kv_str("ai.response.finishReason", "tool-calls"),
                kv_int("ai.usage.promptTokens", 120),
                kv_int("ai.usage.completionTokens", 30),
            ],
            parent=_S_ROOT,
        ),
        _sp(
            tid,
            _S_TOOL,
            "ai.toolCall",
            1_000_000_000,
            1_500_000_000,
            [
                kv_str("ai.operationId", "ai.toolCall"),
                kv_str("ai.toolCall.name", TOOL_NAME),
                kv_str("ai.toolCall.id", "call_1"),
                kv_str("ai.toolCall.args", '{"city":"Lisbon"}'),
                kv_str("ai.toolCall.result", '{"condition":"sunny"}'),
            ],
            parent=_S_ROOT,
        ),
        _sp(
            tid,
            _S_LLM2,
            "ai.generateText.doGenerate",
            2_000_000_000,
            3_000_000_000,
            [
                kv_str("ai.operationId", "ai.generateText.doGenerate"),
                kv_str("ai.model.id", MODEL_NAME),
                kv_json("ai.prompt.messages", [{"role": "user", "content": USER_PROMPT}]),
                kv_str("ai.response.text", FINAL_ANSWER),
                kv_str("ai.response.finishReason", "stop"),
                kv_int("ai.usage.promptTokens", 180),
                kv_int("ai.usage.completionTokens", 20),
            ],
            parent=_S_ROOT,
        ),
    ]
    return wrap_spans(spans), None


def build_flavor_payload(
    flavor: str, trace_id: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Builds `(traces_json, logs_json_or_None)` for a named semantic OTel flavor."""
    if flavor == "openinference":
        return build_openinference_payload(trace_id, _sp, wrap_spans)
    if flavor == "openllmetry_traceloop":
        return build_openllmetry_payload(trace_id, _sp, wrap_spans)
    if flavor == "adk_gcp_labels":
        return build_adk_gcp_labels_payload(trace_id, _T0, _sp, wrap_spans)
    builders = {"genai_semconv_v2": _genai_v2, "vercel_ai_sdk": _vercel_ai}
    return builders[flavor](trace_id)

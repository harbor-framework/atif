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

"""OpenInference, OpenLLMetry/Traceloop, and ADK `gcp.label` OTel flavor fixtures."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .helpers_otlp_pb import kv_int, kv_json, kv_str

USER_PROMPT = "What is the weather in Lisbon?"
SYSTEM_PROMPT = "You are a concise weather assistant."
FINAL_ANSWER = "Lisbon is 22C and sunny."
TOOL_NAME = "get_weather"
MODEL_NAME = "gemini-4-neon"

_S_ROOT = "1000000000000001"
_S_LLM1 = "1000000000000002"
_S_TOOL = "1000000000000003"
_S_LLM2 = "1000000000000004"

SpanFn = Callable[[str, str, str, int, int, list[dict[str, Any]], str], dict[str, Any]]
WrapFn = Callable[[list[dict[str, Any]]], dict[str, Any]]


def build_openinference_payload(
    tid: str, sp_fn: SpanFn, wrap_fn: WrapFn
) -> tuple[dict[str, Any], None]:
    """Builds an OpenInference (Arize/LangGraph) 2-hop trace with multimodal input & tools."""
    spans = [
        sp_fn(
            tid,
            _S_ROOT,
            "weather_assistant",
            0,
            4_000_000_000,
            [kv_str("openinference.span.kind", "AGENT"), kv_str("session.id", "sess-oi")],
            "",
        ),
        sp_fn(
            tid,
            _S_LLM1,
            "ChatVertexAI",
            100_000_000,
            900_000_000,
            [
                kv_str("openinference.span.kind", "LLM"),
                kv_str("llm.model_name", MODEL_NAME),
                kv_str("llm.invocation_parameters", '{"temperature":0.1,"max_tokens":512}'),
                kv_str("llm.tools.0.tool.json_schema", json.dumps({"name": TOOL_NAME})),
                kv_str("llm.input_messages.0.message.role", "system"),
                kv_str("llm.input_messages.0.message.content", SYSTEM_PROMPT),
                kv_str("llm.input_messages.1.message.role", "user"),
                kv_str("llm.input_messages.1.message.contents.0.message_content.type", "text"),
                kv_str("llm.input_messages.1.message.contents.0.message_content.text", USER_PROMPT),
                kv_str("llm.input_messages.1.message.contents.1.message_content.type", "image"),
                kv_str(
                    "llm.input_messages.1.message.contents.1.message_content.image.image.url",
                    "https://example.com/lisbon.png",
                ),
                kv_str("llm.output_messages.0.message.role", "assistant"),
                kv_str("llm.output_messages.0.message.tool_calls.0.tool_call.id", "call_1"),
                kv_str(
                    "llm.output_messages.0.message.tool_calls.0.tool_call.function.name", TOOL_NAME
                ),
                kv_str(
                    "llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments",
                    '{"city":"Lisbon"}',
                ),
                kv_int("llm.token_count.prompt", 120),
                kv_int("llm.token_count.completion", 30),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_TOOL,
            TOOL_NAME,
            1_000_000_000,
            1_500_000_000,
            [
                kv_str("openinference.span.kind", "TOOL"),
                kv_str("tool.name", TOOL_NAME),
                kv_str("tool.parameters", '{"city":"Lisbon"}'),
                kv_str("output.value", "22C sunny"),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_LLM2,
            "ChatVertexAI",
            2_000_000_000,
            3_000_000_000,
            [
                kv_str("openinference.span.kind", "LLM"),
                kv_str("llm.model_name", MODEL_NAME),
                kv_str("llm.input_messages.0.message.role", "user"),
                kv_str("llm.input_messages.0.message.content", USER_PROMPT),
                kv_str("llm.output_messages.0.message.role", "assistant"),
                kv_str("llm.output_messages.0.message.content", FINAL_ANSWER),
                kv_int("llm.token_count.prompt", 180),
                kv_int("llm.token_count.completion", 20),
            ],
            _S_ROOT,
        ),
    ]
    return wrap_fn(spans), None


def build_openllmetry_payload(
    tid: str, sp_fn: SpanFn, wrap_fn: WrapFn
) -> tuple[dict[str, Any], None]:
    """Builds an OpenLLMetry/Traceloop 2-hop trace with indexed prompt/completion & functions."""
    spans = [
        sp_fn(
            tid,
            _S_ROOT,
            "weather_assistant.workflow",
            0,
            4_000_000_000,
            [
                kv_str("traceloop.workflow.name", "weather_assistant"),
                kv_str("traceloop.span.kind", "workflow"),
            ],
            "",
        ),
        sp_fn(
            tid,
            _S_LLM1,
            "openai.chat",
            100_000_000,
            900_000_000,
            [
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_str("llm.request.functions.0.name", TOOL_NAME),
                kv_str("gen_ai.prompt.0.role", "system"),
                kv_str("gen_ai.prompt.0.content", SYSTEM_PROMPT),
                kv_str("gen_ai.prompt.1.role", "user"),
                kv_str("gen_ai.prompt.1.content", USER_PROMPT),
                kv_str("gen_ai.completion.0.role", "assistant"),
                kv_str("gen_ai.completion.0.finish_reason", "tool_calls"),
                kv_str("gen_ai.completion.0.tool_calls.0.id", "call_1"),
                kv_str("gen_ai.completion.0.tool_calls.0.name", TOOL_NAME),
                kv_str("gen_ai.completion.0.tool_calls.0.arguments", '{"city":"Lisbon"}'),
                kv_int("llm.usage.prompt_tokens", 120),
                kv_int("llm.usage.completion_tokens", 30),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_TOOL,
            f"{TOOL_NAME}.tool",
            1_000_000_000,
            1_500_000_000,
            [
                kv_str("traceloop.span.kind", "tool"),
                kv_str("traceloop.entity.name", TOOL_NAME),
                kv_str("traceloop.entity.input", '{"city":"Lisbon"}'),
                kv_str("traceloop.entity.output", "sunny 22C"),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_LLM2,
            "openai.chat",
            2_000_000_000,
            3_000_000_000,
            [
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_str("gen_ai.prompt.0.role", "user"),
                kv_str("gen_ai.prompt.0.content", USER_PROMPT),
                kv_str("gen_ai.completion.0.role", "assistant"),
                kv_str("gen_ai.completion.0.finish_reason", "stop"),
                kv_str("gen_ai.completion.0.content", FINAL_ANSWER),
                kv_int("llm.usage.prompt_tokens", 180),
                kv_int("llm.usage.completion_tokens", 20),
            ],
            _S_ROOT,
        ),
    ]
    return wrap_fn(spans), None


def build_adk_gcp_labels_payload(
    tid: str, t0: int, sp_fn: SpanFn, wrap_fn: WrapFn
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Builds an ADK `call_llm` + `gcp.label.event.name` correlated logs 2-hop trace."""
    spans = [
        sp_fn(
            tid,
            _S_ROOT,
            "invoke_agent weather_assistant",
            0,
            4_000_000_000,
            [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "weather_assistant"),
            ],
            "",
        ),
        sp_fn(
            tid,
            _S_LLM1,
            "call_llm",
            100_000_000,
            900_000_000,
            [
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_int("gen_ai.usage.input_tokens", 120),
                kv_int("gen_ai.usage.output_tokens", 30),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_TOOL,
            f"execute_tool {TOOL_NAME}",
            1_000_000_000,
            1_500_000_000,
            [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", TOOL_NAME),
                kv_str("gcp.vertex.agent.tool_call_args", '{"city":"Lisbon"}'),
                kv_str("gcp.vertex.agent.tool_response", '{"condition":"sunny"}'),
            ],
            _S_ROOT,
        ),
        sp_fn(
            tid,
            _S_LLM2,
            "call_llm",
            2_000_000_000,
            3_000_000_000,
            [
                kv_str("gen_ai.request.model", MODEL_NAME),
                kv_int("gen_ai.usage.input_tokens", 180),
                kv_int("gen_ai.usage.output_tokens", 20),
            ],
            _S_ROOT,
        ),
    ]
    call_msg = {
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
    details_attrs = [
        kv_str("gcp.label.event.name", "gen_ai.client.inference.operation.details"),
        kv_json("gen_ai.system_instructions", [{"type": "text", "content": SYSTEM_PROMPT}]),
        kv_json(
            "gen_ai.input.messages",
            [{"role": "user", "parts": [{"type": "text", "content": USER_PROMPT}]}],
        ),
        kv_json("gen_ai.output.messages", [call_msg]),
    ]
    choice_body = json.dumps(
        {"message": {"role": "assistant", "content": FINAL_ANSWER}, "finish_reason": "stop"}
    )
    logs = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "traceId": tid,
                                "spanId": _S_LLM1,
                                "timeUnixNano": str(t0 + 150_000_000),
                                "attributes": details_attrs,
                            },
                            {
                                "traceId": tid,
                                "spanId": _S_LLM2,
                                "timeUnixNano": str(t0 + 2_100_000_000),
                                "attributes": [kv_str("gcp.label.event.name", "gen_ai.choice")],
                                "body": {"stringValue": choice_body},
                            },
                        ]
                    }
                ]
            }
        ]
    }
    return wrap_fn(spans), logs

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

"""Coverage tests for OTLP message merging, GenAI parts, LLM, and tool emitters."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.parse.messages import extract_details_payload

from .helpers_otlp_pb import (
    TRACE_ID,
    assert_all_events_valid,
    kv_json,
    kv_str,
    translate_json_spans,
)


def _llm_span(
    span_id: str,
    attrs: list[dict[str, Any]],
    *,
    i: int = 0,
    events: list[dict[str, Any]] | None = None,
    status: dict[str, Any] | None = None,
    parent: str = "",
) -> dict[str, Any]:
    sp: dict[str, Any] = {
        "traceId": TRACE_ID,
        "spanId": span_id,
        "name": "chat",
        "startTimeUnixNano": str(1_700_000_000_000_000_000 + i * 100),
        "endTimeUnixNano": str(1_700_000_000_000_000_000 + i * 100 + 50),
        "attributes": [kv_str("gen_ai.operation.name", "chat"), *attrs],
    }
    if parent:
        sp["parentSpanId"] = parent
    if events is not None:
        sp["events"] = events
    if status is not None:
        sp["status"] = status
    return sp


def test_indexed_attrs_and_system_instructions_variants() -> None:
    sp1 = _llm_span(
        "0000000000000101",
        [
            kv_json("gen_ai.system_instructions", [{"type": "text", "content": "sys-a"}]),
            kv_str("gen_ai.prompt.bad.role", "ignored"),
            kv_str("gen_ai.prompt.0.role", "developer"),
            kv_str("gen_ai.prompt.0.content", "dev rule"),
            kv_str("gen_ai.prompt.1.role", "user"),
            kv_str("gen_ai.prompt.1.content", "check"),
            kv_str("gen_ai.completion.0.role", "assistant"),
            kv_str("gen_ai.completion.0.content", "running tool"),
            kv_str("gen_ai.completion.0.tool_calls.bad.id", "ignored"),
            kv_str("gen_ai.completion.0.tool_calls.0.id", "tc-1"),
            kv_str("gen_ai.completion.0.tool_calls.0.function.name", "custom_tool"),
            kv_str("gen_ai.completion.0.tool_calls.0.function.arguments", "not-json"),
            kv_str("gen_ai.completion.0.finish_reason", "tool_calls"),
        ],
        i=0,
    )
    sp2 = _llm_span(
        "0000000000000102",
        [
            kv_str("gen_ai.system_instructions", "plain system text"),
            kv_str("llm.input_messages.0.message.role", "user"),
            kv_str("llm.input_messages.0.message.content", "hi openinference"),
            kv_str("llm.output_messages.0.message.role", "assistant"),
            kv_str("llm.output_messages.0.message.content", "oi reply"),
        ],
        i=1,
    )
    events = translate_json_spans([sp1, sp2])
    assert_all_events_valid(events)
    sys_steps = [
        e["event"]["step"]
        for e in events
        if e.get("event", {}).get("step", {}).get("source") == "system"
    ]
    assert len(sys_steps) == 2


def test_input_output_value_and_details_events() -> None:
    sp1 = _llm_span(
        "0000000000000103",
        [
            kv_json("input.value", {"messages": [{"role": "user", "content": "json in"}]}),
            kv_json(
                "output.value",
                {"choices": [{"message": {"role": "assistant", "content": "json out"}}]},
            ),
            kv_str("gen_ai.response.finish_reasons", "stop"),
        ],
        i=0,
    )
    sp2 = _llm_span(
        "0000000000000104",
        [kv_str("input.value", "raw in"), kv_str("output.value", "raw out")],
        i=1,
    )
    sp3 = _llm_span(
        "0000000000000105",
        [kv_str("error.type", "RateLimit")],
        i=2,
        events=[
            {"name": "gen_ai.user.message", "attributes": [kv_str("content", "ev usr")]},
            {"name": "gen_ai.system.message", "attributes": [kv_str("content", "ev sys")]},
            {
                "name": "gen_ai.choice",
                "attributes": [kv_json("message", {"content": "ev choice"})],
            },
            {
                "name": "gen_ai.tool.message",
                "attributes": [kv_str("id", "tc-miss"), kv_str("content", "ignored")],
            },
            {
                "name": "gen_ai.client.inference.operation.details",
                "attributes": {"gen_ai.request.model": "m", "ignored_none": None},
            },
        ],
        status={"code": 2, "message": ""},
    )
    sp4 = {
        "traceId": TRACE_ID,
        "spanId": "0000000000000109",
        "name": "chat",
        "startTimeUnixNano": "1700000000000000400",
        "endTimeUnixNano": "1700000000000000450",
        "attributes": {
            "gen_ai.operation.name": "chat",
            "gen_ai.system_instructions": [{"type": "text", "text": "raw-list-sys"}],
            "input.value": "q4",
            "output.value": "a4",
        },
    }
    events = translate_json_spans([sp1, sp2, sp3, sp4])
    assert_all_events_valid(events)
    assert any(e.get("event", {}).get("step", {}).get("error") for e in events)
    assert extract_details_payload("not-json") == {}
    assert extract_details_payload(123) == {}


def test_parts_and_tool_response_variants() -> None:
    in_msgs = [
        "raw user text",
        json.dumps({"role": "user", "parts": "string-parts"}),
        {"role": "user", "parts": json.dumps([{"type": "text", "text": "json-parts-arr"}])},
        {"role": "user", "parts": {"type": "text", "text": "single-dict-part"}},
        {"role": "user", "parts": 42},
        {"role": "user", "content": {"structured": 1}},
        {"role": "user", "parts": [{"type": "text", "text": ""}, "", "str-item", 99]},
        123,  # non-mapping ignored
    ]
    out_msgs = [
        {
            "role": "assistant",
            "parts": [
                {"type": "reasoning", "reasoning": "think", "text": "think", "signature": "sig1"},
                {
                    "type": "function_call",
                    "call_id": "fc-1",
                    "name": "bash",
                    "input": {"command": "id"},
                },
                {"type": "image", "uri": "gs://b/i.png", "media_type": "image/png", "digest": "d1"},
                {"type": "document", "mime_type": "application/pdf", "content": "JVBERi0="},
                {"type": "uri", "uri": "gs://b/doc", "mime_type": "text/plain"},
                {"custom": "opaque"},
            ],
            "tool_calls": [
                "not-a-dict",
                {"id": "", "function": {"name": "custom_noop", "arguments": {"x": 1}}},
            ],
        }
    ]
    turn1 = _llm_span(
        "0000000000000106",
        [kv_json("gen_ai.input.messages", in_msgs), kv_json("gen_ai.output.messages", out_msgs)],
        i=0,
    )
    turn2 = _llm_span(
        "0000000000000107",
        [
            kv_json(
                "gen_ai.input.messages",
                [
                    {
                        "role": "tool",
                        "parts": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "fc-1",
                                "result": {"ok": True},
                                "is_error": True,
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "fc-unknown", "content": {"k": 1}},
                ],
            ),
            kv_json(
                "gen_ai.output.messages",
                [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}],
            ),
        ],
        i=1,
    )
    turn3 = _llm_span(
        "0000000000000108",
        [
            kv_json(
                "gen_ai.input.messages",
                [{"role": "tool", "tool_call_id": "fc-1", "content": "duplicate"}],
            ),
            kv_json("gen_ai.output.messages", []),
        ],
        i=2,
    )
    events = translate_json_spans([turn1, turn2, turn3])
    assert_all_events_valid(events)
    actions = [
        e["event"]["action"]
        for e in events
        if e.get("event", {}).get("action") and "output" in e["event"]["action"]
    ]
    assert any(a["action_id"] == "fc-1" and a["errored"] is True for a in actions)


def test_tool_span_outputs_and_standalone_wrapper() -> None:
    standalone = {
        "traceId": TRACE_ID,
        "spanId": "0000000000000201",
        "name": "execute_tool bash",
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000000000000010",
        "attributes": {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "bash",
            "gen_ai.tool.call.arguments": {"command": "ls"},
            "gen_ai.tool.call.result": {"exit_code": 2, "stdout": "err"},
        },
    }
    llm = _llm_span("0000000000000202", [kv_str("input.value", "q")], i=1)
    list_tool = {
        "traceId": TRACE_ID,
        "spanId": "0000000000000203",
        "name": "execute_tool unknown_list",
        "startTimeUnixNano": "1700000000000000200",
        "endTimeUnixNano": "1700000000000000210",
        "attributes": {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "unknown_list",
            "gen_ai.tool.call.result": ["r1", "r2"],
        },
    }
    empty_tool = {
        "traceId": TRACE_ID,
        "spanId": "0000000000000204",
        "name": "execute_tool unknown_empty",
        "startTimeUnixNano": "1700000000000000300",
        "endTimeUnixNano": "1700000000000000310",
        "attributes": [
            kv_str("gen_ai.operation.name", "execute_tool"),
            kv_str("gen_ai.tool.name", "unknown_empty"),
        ],
    }
    events = translate_json_spans([standalone, llm, list_tool, empty_tool])
    assert_all_events_valid(events)
    assert any(
        e.get("event", {})
        .get("step", {})
        .get("actions", [{}])[0]
        .get("canonical", {})
        .get("shell_command", {})
        .get("exit_code")
        == 2
        for e in events
        if e.get("event", {}).get("step", {}).get("actions")
    )

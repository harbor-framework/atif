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

"""Unit tests for OTLP/JSON GenAI trace translation, subagents, dedup, and Anthropic math."""

from __future__ import annotations

import base64
from typing import Any

from atif.adapters.otel.translator import (
    consolidate_otlp_events_to_bundles,
    translate_otlp_traces_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument

from .helpers_otlp_pb import (
    assert_all_events_valid,
    kv_double,
    kv_int,
    kv_json,
    kv_str,
)


def _build_json_genai_trace_payload(trace_id_hex: str) -> dict[str, Any]:
    trace_id_b64 = base64.b64encode(bytes.fromhex(trace_id_hex)).decode("ascii")
    root_id = "1111111111111111"
    llm1_id = "2222222222222222"
    tool_id = "3333333333333333"
    sub_agent_id = "4444444444444444"
    sub_llm_id = "5555555555555555"
    llm2_id = "6666666666666666"
    first_user = [
        {"role": "user", "parts": [{"type": "text", "content": "Inspect README and review tests"}]}
    ]
    llm1_out = [
        {
            "role": "assistant",
            "finish_reason": "tool_use",
            "parts": [
                {"type": "thinking", "content": "Need to run pytest first."},
                {
                    "type": "tool_call",
                    "id": "call_shell_1",
                    "name": "bash",
                    "arguments": {"command": "pytest -q"},
                },
            ],
        }
    ]
    llm2_in = [
        *first_user,
        {
            "role": "tool",
            "parts": [
                {"type": "tool_call_response", "id": "call_shell_1", "response": "12 passed"}
            ],
        },
    ]
    spans = [
        {
            "traceId": trace_id_b64,
            "spanId": root_id,
            "name": "invoke_agent orchestrator",
            "startTimeUnixNano": "1760000000000000000",
            "endTimeUnixNano": "1760000010000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "orchestrator"),
                kv_str("gen_ai.conversation.id", "conv-otel-1"),
            ],
        },
        {
            "traceId": trace_id_hex,
            "spanId": llm1_id,
            "parentSpanId": root_id,
            "name": "chat claude-sonnet-4-6",
            "startTimeUnixNano": "1760000000100000000",
            "endTimeUnixNano": "1760000002000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.provider.name", "anthropic"),
                kv_str("gen_ai.request.model", "claude-sonnet-4-6"),
                kv_str("gen_ai.response.id", "resp_llm_1"),
                kv_str("gen_ai.system_instructions", "Be helpful and concise."),
                kv_json("gen_ai.input.messages", first_user),
                kv_json("gen_ai.output.messages", llm1_out),
                kv_int("gen_ai.usage.input_tokens", "100"),
                kv_int("gen_ai.usage.cache_read.input_tokens", "500"),
                kv_int("gen_ai.usage.cache_creation.input_tokens", "50"),
                kv_int("gen_ai.usage.output_tokens", "40"),
                kv_double("gen_ai.usage.cost", 0.012),
            ],
        },
        {
            "traceId": trace_id_hex,
            "spanId": tool_id,
            "parentSpanId": root_id,
            "name": "execute_tool bash",
            "startTimeUnixNano": "1760000002100000000",
            "endTimeUnixNano": "1760000003500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", "bash"),
                kv_str("gen_ai.tool.call.id", "call_shell_1"),
                kv_str("gen_ai.tool.call.arguments", '{"command": "pytest -q"}'),
                kv_str("gen_ai.tool.call.result", "12 passed in 0.4s"),
                kv_int("process.exit_code", 0),
            ],
        },
        {
            "traceId": trace_id_hex,
            "spanId": sub_agent_id,
            "parentSpanId": tool_id,
            "name": "invoke_agent reviewer",
            "startTimeUnixNano": "1760000004000000000",
            "endTimeUnixNano": "1760000006000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "reviewer"),
            ],
        },
        {
            "traceId": trace_id_hex,
            "spanId": sub_llm_id,
            "parentSpanId": sub_agent_id,
            "name": "chat gpt-5",
            "startTimeUnixNano": "1760000004200000000",
            "endTimeUnixNano": "1760000005800000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.provider.name", "openai"),
                kv_str("gen_ai.request.model", "gpt-5"),
                kv_json("gen_ai.input.messages", [{"role": "user", "content": "Review diff"}]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "LGTM"}]),
                kv_int("gen_ai.usage.input_tokens", 200),
                kv_int("gen_ai.usage.cache_read.input_tokens", 120),
                kv_int("gen_ai.usage.output_tokens", 15),
            ],
        },
        {
            "traceId": trace_id_hex,
            "spanId": llm2_id,
            "parentSpanId": root_id,
            "name": "chat claude-sonnet-4-6",
            "startTimeUnixNano": "1760000007000000000",
            "endTimeUnixNano": "1760000009000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.provider.name", "anthropic"),
                kv_str("gen_ai.request.model", "claude-sonnet-4-6"),
                kv_str("gen_ai.response.id", "resp_llm_2"),
                # Cumulative repeat of system + first user message must be deduplicated!
                kv_str("gen_ai.system_instructions", "Be helpful and concise."),
                kv_json("gen_ai.input.messages", llm2_in),
                kv_json(
                    "gen_ai.output.messages",
                    [
                        {
                            "role": "assistant",
                            "parts": [{"type": "text", "content": "All 12 tests pass."}],
                        }
                    ],
                ),
                kv_int("gen_ai.usage.input_tokens", 180),
                kv_int("gen_ai.usage.output_tokens", 25),
            ],
        },
    ]
    resource = {
        "attributes": [
            kv_str("service.name", "coding-harness"),
            kv_str("process.working_directory", "/workspace/app"),
        ]
    }
    scope = {"name": "genai-tracer", "version": "1.2.0"}
    return {
        "resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": scope, "spans": spans}]}]
    }


def test_otlp_json_genai_spans_subagent_and_consolidation() -> None:
    trace_id_hex = "0102030405060708090a0b0c0d0e0f10"
    payload = _build_json_genai_trace_payload(trace_id_hex)

    events = translate_otlp_traces_to_atif_events(payload)
    assert_all_events_valid(events)

    # Verify cumulative user & system messages were only emitted once on root trajectory.
    root_user_steps = [
        ev
        for ev in events
        if ev["trajectory_id"] == "conv-otel-1"
        and ev.get("event", {}).get("step", {}).get("source") == "user"
    ]
    assert len(root_user_steps) == 1

    bundles = consolidate_otlp_events_to_bundles(events)
    assert len(bundles) == 1
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    assert doc.sessions and doc.sessions[0].session_id == "conv-otel-1"
    assert len(doc.trajectories) == 2

    root_traj = doc.trajectories[0]
    sub_traj = doc.trajectories[1]
    assert root_traj.trajectory_id == "conv-otel-1"
    assert sub_traj.trajectory.parent_trajectory_id == "conv-otel-1"
    assert sub_traj.trajectory.parent_action_id == "call_shell_1"
    assert sub_traj.trajectory.parent_reason == "subagent"
    assert sub_traj.trajectory.agent is not None and sub_traj.trajectory.agent.name == "reviewer"

    # Anthropic inclusive input tokens: 100 + 500 + 50 = 650 on first agent step.
    agent_steps = [s for s in root_traj.steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert agent_steps[0].metrics is not None
    assert agent_steps[0].metrics.input_tokens == 650
    assert agent_steps[0].metrics.cache_read_tokens == 500
    assert agent_steps[0].metrics.cache_write_tokens == 50
    assert agent_steps[0].actions is not None
    act = agent_steps[0].actions[0]
    assert act.action_id == "call_shell_1"
    assert act.output_text == "12 passed in 0.4s"
    assert act.canonical is not None
    assert act.canonical.shell_command is not None
    assert act.canonical.shell_command.command == "pytest -q"
    assert act.canonical.shell_command.exit_code == 0

    # OpenAI inclusive input tokens: already includes cache_read (200 >= 120)
    sub_agent_steps = [s for s in sub_traj.steps if s.source == "agent"]
    assert len(sub_agent_steps) == 1
    assert sub_agent_steps[0].metrics is not None
    assert sub_agent_steps[0].metrics.input_tokens == 200
    assert sub_agent_steps[0].metrics.cache_read_tokens == 120

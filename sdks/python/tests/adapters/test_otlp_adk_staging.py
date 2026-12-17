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

"""Tests for GenAI SemConv v2, ADK span collapse, staging round-trip, and lazy loading."""

from __future__ import annotations

import importlib
import sys
from typing import Any

import pytest

from atif.adapters.otel import extract_otel_log_records, extract_otel_span_records
from atif.adapters.otel.reconstruct import translate_staged_otel_to_bundles
from atif.v2 import AtifTrajectoriesDocument

from .helpers_otlp_pb import kv_double, kv_int, kv_json, kv_str


def _build_adk_traces_payload() -> dict[str, Any]:
    trace_id = "cccccccccccccccccccccccccccccccc"
    wf_span = "1000000000000001"
    ag_span = "1000000000000002"
    call_llm_1 = "1000000000000003"
    gen_llm_1 = "1000000000000004"
    merged_tool_span = "1000000000000005"
    emb_span = "1000000000000006"
    gen_llm_2 = "1000000000000007"
    session_res = "projects/demo/locations/global/reasoningEngines/9/sessions/adk-conv-42"

    tool_defs = [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read file contents",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "List files",
                "parameters": {"type": "object"},
            },
        },
    ]
    user_msg = {"role": "user", "parts": [{"type": "text", "content": "Check a.py and b.py"}]}
    gen1_out = [
        {
            "role": "assistant",
            "parts": [
                {
                    "type": "tool_call",
                    "id": "tc_a",
                    "name": "read_file",
                    "arguments": {"path": "a.py"},
                },
                {
                    "type": "tool_call",
                    "id": "tc_b",
                    "name": "read_file",
                    "arguments": {"path": "b.py"},
                },
            ],
        }
    ]
    gen2_in = [
        user_msg,
        {
            "role": "user",
            "parts": [
                {"type": "tool_call_response", "id": "tc_a", "response": "print('a')"},
                {"type": "tool_call_response", "id": "tc_b", "response": "print('b')"},
            ],
        },
    ]
    spans = [
        {
            "traceId": trace_id,
            "spanId": wf_span,
            "name": "invoke_workflow code_helper",
            "startTimeUnixNano": "1761000000000000000",
            "endTimeUnixNano": "1761000010000000000",
            "status": {"code": 1},
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_workflow"),
                kv_str("gcp.vertex.agent.session_id", session_res),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": ag_span,
            "parentSpanId": wf_span,
            "name": "invoke_agent code_helper",
            "startTimeUnixNano": "1761000000050000000",
            "endTimeUnixNano": "1761000009900000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "code_helper"),
                kv_str("gen_ai.skill.name", "pytest-runner"),
                kv_str("gen_ai.skill.description", "Runs pytest targets"),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": call_llm_1,
            "parentSpanId": ag_span,
            "name": "call_llm",
            "startTimeUnixNano": "1761000000100000000",
            "endTimeUnixNano": "1761000002100000000",
            "attributes": [
                kv_str("gen_ai.system", "gcp.vertex.agent"),
                kv_json("gen_ai.tool.definitions", tool_defs),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": gen_llm_1,
            "parentSpanId": call_llm_1,
            "name": "generate_content gemini-3.8-flash",
            "startTimeUnixNano": "1761000000200000000",
            "endTimeUnixNano": "1761000002000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "generate_content"),
                kv_str("gen_ai.provider.name", "google"),
                kv_str("gen_ai.request.model", "gemini-3.8-flash"),
                kv_double("gen_ai.request.temperature", 0.2),
                kv_int("gen_ai.request.max_tokens", 4096),
                kv_str("gen_ai.request.reasoning_effort", "high"),
                kv_double("gen_ai.server.time_to_first_token", 0.35),
                kv_int("gen_ai.usage.input_tokens", 400),
                kv_int("gen_ai.usage.output_tokens", 60),
                kv_int("gen_ai.usage.output_tokens_details.reasoning", 18),
                kv_json("gen_ai.input.messages", [user_msg]),
                kv_json("gen_ai.output.messages", gen1_out),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": merged_tool_span,
            "parentSpanId": ag_span,
            "name": "execute_tool (merged)",
            "startTimeUnixNano": "1761000002200000000",
            "endTimeUnixNano": "1761000002500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", "(merged tools)"),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": emb_span,
            "parentSpanId": ag_span,
            "name": "embeddings text-embedding-004",
            "startTimeUnixNano": "1761000002600000000",
            "endTimeUnixNano": "1761000002800000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "embeddings"),
                kv_str("gen_ai.request.model", "text-embedding-004"),
                kv_int("gen_ai.usage.input_tokens", 999),
            ],
        },
        {
            "traceId": trace_id,
            "spanId": gen_llm_2,
            "parentSpanId": ag_span,
            "name": "generate_content gemini-3.8-flash",
            "startTimeUnixNano": "1761000003000000000",
            "endTimeUnixNano": "1761000004500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "generate_content"),
                kv_str("gen_ai.provider.name", "google"),
                kv_str("gen_ai.request.model", "gemini-3.8-flash"),
                kv_int("gen_ai.usage.input_tokens", 520),
                kv_int("gen_ai.usage.output_tokens", 30),
                kv_json("gen_ai.input.messages", gen2_in),
                kv_json(
                    "gen_ai.output.messages",
                    [
                        {
                            "role": "assistant",
                            "parts": [{"type": "text", "content": "Checked both files."}],
                        }
                    ],
                ),
            ],
        },
    ]
    resource = {
        "attributes": [
            kv_str("service.name", "local-adk-service"),
            kv_str("gen_ai.agent.id", "agent-local-01"),
        ]
    }
    scope = {"name": "gcp.vertex.agent", "version": "2.12.0"}
    return {
        "resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": scope, "spans": spans}]}]
    }


def test_otlp_genai_semconv_v2_adk_nested_llm_parallel_tools_and_staging() -> None:
    """Verifies GenAI SemConv v2 metadata, ADK nested `call_llm` dedup, tools, and staging."""
    traces_payload = _build_adk_traces_payload()
    noise_logs_payload = {
        "resourceLogs": [
            {
                "resource": {"attributes": [kv_str("service.name", "infra-daemon")]},
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": "1761000001000000000",
                                "severityNumber": 9,
                                "severityText": "INFO",
                                "body": {"stringValue": "Plain application health check OK"},
                            }
                        ]
                    }
                ],
            }
        ]
    }

    span_records = extract_otel_span_records(traces_payload)
    log_records = extract_otel_log_records(noise_logs_payload)
    assert len(span_records) == 7
    assert len(log_records) == 1
    assert all(sp.session_id == "adk-conv-42" for sp in span_records)

    bundles = translate_staged_otel_to_bundles(span_records, log_records)
    # Non-GenAI infra log must NOT emit a second ghost bundle/trajectory!
    assert len(bundles) == 1
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    assert doc.sessions and doc.sessions[0].session_id == "adk-conv-42"
    # `invoke_workflow` -> `invoke_agent code_helper` collapsed onto single root trajectory!
    assert len(doc.trajectories) == 1

    tws = doc.trajectories[0]
    traj = tws.trajectory
    assert traj.agent is not None
    assert traj.agent.name == "code_helper"
    assert traj.agent.identifier == "agent-local-01"
    assert traj.agent.tools is not None
    assert [t.name for t in traj.agent.tools] == ["read_file", "list_dir"]
    assert traj.agent.skills is not None
    assert traj.agent.skills[0].name == "pytest-runner"
    assert traj.agent.model is not None
    assert traj.agent.model.reasoning_effort == "high"
    assert traj.agent.model.parameters == {"temperature": 0.2, "max_tokens": 4096}

    # Nested `call_llm` + `generate_content` emitted 1 step (not 2), and `embeddings` was skipped!
    agent_steps = [s for s in tws.steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert agent_steps[0].metrics is not None
    assert agent_steps[0].metrics.input_tokens == 400
    assert agent_steps[0].metrics.reasoning_tokens == 18
    assert agent_steps[0].metrics.time_to_first_token_ms == 350.0

    # Synthetic `(merged tools)` span skipped; both parallel tool responses attached cleanly!
    actions_1 = agent_steps[0].actions or []
    assert [a.action_id for a in actions_1] == ["tc_a", "tc_b"]
    assert [a.output_text for a in actions_1] == ["print('a')", "print('b')"]


def test_adapters_init_lazy_loads_otlp_receiver() -> None:
    saved = dict(sys.modules)
    try:
        for mod_name in list(sys.modules):
            if mod_name == "atif.adapters" or mod_name.startswith("atif.adapters."):
                sys.modules.pop(mod_name, None)
        adapters_mod = importlib.import_module("atif.adapters")
        assert "atif.adapters.otel" not in sys.modules
        assert "OtelAdapter" in dir(adapters_mod)
        assert "OtlpBuffer" not in adapters_mod.__all__
        resolved = adapters_mod.OtelAdapter
        assert "atif.adapters.otel" in sys.modules
        assert resolved.__name__ == "OtelAdapter"
        with pytest.raises(AttributeError):
            _ = adapters_mod.NoSuchAdapterSymbol
    finally:
        sys.modules.clear()
        sys.modules.update(saved)

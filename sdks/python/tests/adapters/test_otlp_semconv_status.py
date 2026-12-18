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

"""Unit tests for OTLP trajectory status, model/version fallback, and stop_reason mapping."""

from __future__ import annotations

from typing import Any

from atif.adapters.otel.translator import translate_otlp_traces
from atif.v2 import AtifTrajectoriesDocument

from .helpers_otlp_pb import kv_json, kv_str, kv_str_arr


def _build_ok_payload() -> dict[str, Any]:
    tool_call_out = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "c1", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}
            ],
        }
    ]
    spans = [
        {
            "traceId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "spanId": "1111111111111111",
            "name": "invoke_agent coder",
            "startTimeUnixNano": "1760000200000000000",
            "endTimeUnixNano": "1760000205000000000",
            "status": {"code": 1},
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "coder"),
            ],
        },
        {
            "traceId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "spanId": "2222222222222222",
            "parentSpanId": "1111111111111111",
            "name": "chat gpt-4.1",
            "startTimeUnixNano": "1760000201000000000",
            "endTimeUnixNano": "1760000202000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.provider.name", "openai"),
                kv_str("gen_ai.request.model", "gpt-4.1"),
                kv_str_arr("gen_ai.response.finish_reasons", ["tool_calls"]),
                kv_json("gen_ai.input.messages", [{"role": "user", "content": "Run ls"}]),
                kv_json("gen_ai.output.messages", tool_call_out),
            ],
        },
        {
            "traceId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "spanId": "3333333333333333",
            "parentSpanId": "1111111111111111",
            "name": "execute_tool bash",
            "startTimeUnixNano": "1760000202100000000",
            "endTimeUnixNano": "1760000202500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", "bash"),
                kv_str("gen_ai.tool.call.id", "c1"),
                kv_str("gen_ai.tool.call.result", "README.md"),
            ],
        },
        {
            "traceId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "spanId": "4444444444444444",
            "parentSpanId": "1111111111111111",
            "name": "chat gpt-4.1",
            "startTimeUnixNano": "1760000203000000000",
            "endTimeUnixNano": "1760000204500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.provider.name", "openai"),
                kv_str("gen_ai.request.model", "gpt-4.1"),
                kv_str_arr("gen_ai.response.finish_reasons", ["stop"]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "Done."}]),
            ],
        },
    ]
    scope = {"name": "opentelemetry.instrumentation.openai_v2", "version": "0.1"}
    resource = {"attributes": [kv_str("service.name", "coder-agent")]}
    return {
        "resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": scope, "spans": spans}]}]
    }


def _build_fail_payload() -> dict[str, Any]:
    spans = [
        {
            "traceId": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "spanId": "5555555555555555",
            "name": "invoke_agent coder",
            "startTimeUnixNano": "1760000300000000000",
            "endTimeUnixNano": "1760000301000000000",
            "status": {"code": 2, "message": "Quota exceeded"},
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "coder"),
                kv_str("gen_ai.request.model", "gpt-4.1"),
                kv_str("gen_ai.provider.name", "openai"),
            ],
        },
        {
            "traceId": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "spanId": "6666666666666666",
            "parentSpanId": "5555555555555555",
            "name": "chat gpt-4.1",
            "startTimeUnixNano": "1760000300100000000",
            "endTimeUnixNano": "1760000300500000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str_arr("gen_ai.response.finish_reasons", ["length"]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "Partial"}]),
            ],
        },
        {
            "traceId": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "spanId": "7777777777777777",
            "parentSpanId": "5555555555555555",
            "name": "chat gpt-4.1",
            "startTimeUnixNano": "1760000300600000000",
            "endTimeUnixNano": "1760000300900000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str_arr("gen_ai.response.finish_reasons", ["content_filter"]),
                kv_json("gen_ai.input.messages", [{"role": "user", "content": "Continue"}]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": ""}]),
            ],
        },
    ]
    resource = {
        "attributes": [
            kv_str("service.name", "coder-agent"),
            kv_str("service.version", "2.4.0"),
        ]
    }
    scope = {"name": "opentelemetry.instrumentation.openai_v2", "version": "0.1"}
    return {
        "resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": scope, "spans": spans}]}]
    }


def test_otlp_verifier_status_model_version_and_stop_reason() -> None:
    # Verifies completed vs failed trajectory status, root/chat agent.model fallback,
    # scope.version exclusion from agent.version, and RFC 0004 stop_reason mapping.
    bundles_ok = translate_otlp_traces(_build_ok_payload())
    b_ok = AtifTrajectoriesDocument.model_validate(bundles_ok[0])
    tws_ok = b_ok.trajectories[0]
    traj_ok = tws_ok.trajectory
    assert traj_ok.status == "completed"
    assert traj_ok.agent is not None
    assert traj_ok.agent.version is None
    assert traj_ok.agent.model is not None
    assert traj_ok.agent.model.name == "gpt-4.1"
    assert traj_ok.agent.model.provider == "openai"
    ag_steps = [s for s in tws_ok.steps if s.source == "agent"]
    assert [s.stop_reason for s in ag_steps] == ["tools", "completed"]

    b_fail = AtifTrajectoriesDocument.model_validate(
        translate_otlp_traces(_build_fail_payload())[0]
    )
    tws_fail = b_fail.trajectories[0]
    traj_fail = tws_fail.trajectory
    assert traj_fail.status == "failed"
    assert traj_fail.error is not None and traj_fail.error.message == "Quota exceeded"
    assert traj_fail.agent is not None
    assert traj_fail.agent.version == "2.4.0"
    assert traj_fail.agent.model is not None and traj_fail.agent.model.name == "gpt-4.1"
    assert [s.stop_reason for s in tws_fail.steps if s.source == "agent"] == [
        "max_tokens",
        "refused",
    ]


def test_otlp_lifts_child_gateway_mcp_attributes_and_preserves_skill_name() -> None:
    spans = [
        {
            "traceId": "0102030405060708090a0b0c0d0e0f10",
            "spanId": "0000000000000001",
            "name": "invoke_agent root",
            "startTimeUnixNano": "1730000000000000000",
            "endTimeUnixNano": "1730000005000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "main-agent"),
            ],
        },
        {
            "traceId": "0102030405060708090a0b0c0d0e0f10",
            "spanId": "0000000000000002",
            "parentSpanId": "0000000000000001",
            "name": "execute_tool query_issues",
            "startTimeUnixNano": "1730000001000000000",
            "endTimeUnixNano": "1730000003000000000",
            "attributes": [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", "query_issues"),
                kv_str("gen_ai.tool.call.arguments", '{"repo":"core"}'),
                kv_str("gen_ai.skill.name", "triage-skill"),
            ],
        },
        {
            "traceId": "0102030405060708090a0b0c0d0e0f10",
            "spanId": "0000000000000003",
            "parentSpanId": "0000000000000002",
            "name": "tools/call list_open_issues",
            "startTimeUnixNano": "1730000001200000000",
            "endTimeUnixNano": "1730000002800000000",
            "attributes": [
                kv_str("mcp.method.name", "tools/call"),
                kv_str("mcp.server.name", "github-mcp"),
                kv_str("server.address", "mcp.internal:8443"),
                kv_str("gen_ai.tool.name", "list_open_issues"),
            ],
        },
    ]
    trace_payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [kv_str("service.name", "otel-agent")]},
                "scopeSpans": [{"spans": spans}],
            }
        ]
    }
    bundles = translate_otlp_traces(trace_payload)
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    tws = doc.trajectories[0]
    traj = tws.trajectory
    assert traj.agent is not None
    assert traj.agent.skills is not None
    assert any(sk.name == "triage-skill" for sk in traj.agent.skills)
    all_acts = [a for s in tws.steps for a in s.actions or []]
    # Child gateway span was lifted onto parent tool span, NOT duplicated.
    assert len(all_acts) == 1
    act = all_acts[0]
    assert act.canonical is not None and act.canonical.mcp is not None
    assert act.canonical.mcp.server_name == "github-mcp"
    assert act.canonical.mcp.server_identifier == "mcp.internal:8443"
    assert act.canonical.mcp.tool_name == "list_open_issues"
    assert act.extensions is not None
    assert act.extensions["io.opentelemetry"]["skill_name"] == "triage-skill"
    assert "io.opentelemetry.skill" not in act.extensions
    assert "com.harborframework.otel.skill" not in act.extensions

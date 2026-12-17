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

"""Unit tests for binary OTLP protobuf decoding, log details hydration, and standalone logs."""

from __future__ import annotations

from atif.adapters.otel.translator import (
    consolidate_otlp_events_to_bundles,
    translate_otlp_logs_to_atif_events,
    translate_otlp_traces,
)
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.v2 import AtifTrajectoriesDocument

from .helpers_otlp_pb import (
    PB,
    assert_all_events_valid,
    kv_int,
    kv_json,
    kv_str,
    pb_any_value,
    pb_attrs,
    pb_fixed64_u64,
    pb_len,
    pb_span,
    pb_str,
)


def test_otlp_binary_protobuf_and_log_details_correlation() -> None:
    trace_bytes = bytes.fromhex("abcdef0123456789abcdef0123456789")
    span_id_bytes = bytes.fromhex("1234567890abcdef")
    tool_span_bytes = bytes.fromhex("fedcba0987654321")

    llm_span_pb = pb_span(
        trace_id=trace_bytes,
        span_id=span_id_bytes,
        name="generate_content gemini-4-neon",
        start_ns=1_760_000_000_000_000_000,
        end_ns=1_760_000_001_500_000_000,
        attrs={
            "gen_ai.operation.name": "generate_content",
            "gen_ai.provider.name": "gemini",
            "gen_ai.request.model": "gemini-4-neon",
            "gen_ai.usage.input_tokens": 300,
            "gen_ai.usage.output_tokens": 75,
            "gen_ai.usage.reasoning_tokens": 20,
            "gen_ai.conversation.id": "sess-pb-1",
            # Deliberately truncated input preview on span; full log record below hydrates it.
            "gen_ai.input.messages": "",
        },
        status=(1, ""),
    )
    tool_span_pb = pb_span(
        trace_id=trace_bytes,
        span_id=tool_span_bytes,
        parent_span_id=span_id_bytes,
        name="execute_tool read_file",
        start_ns=1_760_000_001_600_000_000,
        end_ns=1_760_000_001_800_000_000,
        attrs={
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "read_file",
            "gen_ai.tool.call.arguments": {"path": "/workspace/app/main.py"},
            "mcp.server.name": "filesystem",
        },
        status=(2, "Permission denied"),
    )

    scope_spans_pb = (
        pb_len(1, pb_str(1, "otel-sdk") + pb_str(2, "0.9.0"))
        + pb_len(2, llm_span_pb)
        + pb_len(2, tool_span_pb)
    )
    resource_spans_pb = pb_len(1, pb_attrs({"service.name": "gemini-runner"}, 1)) + pb_len(
        2, scope_spans_pb
    )
    trace_req_pb = pb_len(1, resource_spans_pb)

    decoded_trace = decode_otlp_traces_payload(trace_req_pb, content_type=PB)
    assert len(decoded_trace["resource_spans"]) == 1

    # Construct matching ExportLogsServiceRequest in protobuf with
    # `gen_ai.client.inference.operation.details` hydrating the LLM span.
    details_body = {
        "gen_ai.input.messages": [{"role": "user", "content": "Open main.py"}],
        "gen_ai.output.messages": [{"role": "assistant", "content": "Reading main.py now."}],
    }
    correlated_log_pb = (
        pb_fixed64_u64(1, 1_760_000_000_900_000_000)
        + pb_len(5, pb_any_value(details_body))
        + pb_len(9, trace_bytes)
        + pb_len(10, span_id_bytes)
        + pb_str(12, "gen_ai.client.inference.operation.details")
    )
    logs_req_pb = pb_len(
        1,
        pb_len(1, pb_attrs({"service.name": "gemini-runner"}, 1))
        + pb_len(2, pb_len(2, correlated_log_pb)),
    )

    decoded_logs = decode_otlp_logs_payload(logs_req_pb, content_type=PB)
    assert len(decoded_logs["resource_logs"]) == 1

    bundles = translate_otlp_traces(
        trace_req_pb,
        logs=logs_req_pb,
        content_type=PB,
        logs_content_type=PB,
    )
    assert len(bundles) == 1
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    assert doc.sessions and doc.sessions[0].session_id == "sess-pb-1"
    steps = doc.trajectories[0].steps
    assert [s.source for s in steps] == ["user", "agent"]
    assert steps[0].message_text == "Open main.py"
    assert steps[1].message_text == "Reading main.py now."
    assert steps[1].metrics is not None
    assert steps[1].metrics.reasoning_tokens == 20
    assert steps[1].actions is not None
    assert len(steps[1].actions) == 1
    act = steps[1].actions[0]
    assert act.errored is True
    assert act.canonical is not None
    assert act.canonical.file_read is not None
    assert act.canonical.file_read.path == "/workspace/app/main.py"
    assert act.canonical.mcp is not None
    assert act.canonical.mcp.server_name == "filesystem"
    assert act.canonical.mcp.tool_name == "read_file"


def test_otlp_standalone_logs_translation() -> None:
    logs_payload = {
        "resourceLogs": [
            {
                "resource": {"attributes": [kv_str("service.name", "log-only-agent")]},
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": "1760000100000000000",
                                "traceId": "11111111111111111111111111111111",
                                "spanId": "aaaaaaaaaaaaaaaa",
                                "eventName": "gen_ai.client.inference.operation.details",
                                "attributes": [
                                    kv_str("gen_ai.conversation.id", "sess-logs-only"),
                                    kv_str("gen_ai.request.model", "gpt-5-mini"),
                                    kv_int("gen_ai.usage.input_tokens", 42),
                                    kv_int("gen_ai.usage.output_tokens", 9),
                                ],
                                "body": {
                                    "kvlistValue": {
                                        "values": [
                                            kv_json(
                                                "gen_ai.input.messages",
                                                [{"role": "user", "content": "Hello from logs"}],
                                            ),
                                            kv_json(
                                                "gen_ai.output.messages",
                                                [{"role": "assistant", "content": "Hi there!"}],
                                            ),
                                        ]
                                    }
                                },
                            }
                        ]
                    }
                ],
            }
        ]
    }
    events = translate_otlp_logs_to_atif_events(logs_payload)
    assert_all_events_valid(events)
    bundles = consolidate_otlp_events_to_bundles(events)
    assert len(bundles) == 1
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    assert doc.sessions and doc.sessions[0].session_id == "sess-logs-only"
    assert [s.source for s in doc.trajectories[0].steps] == ["user", "agent"]
    assert doc.trajectories[0].steps[1].message_text == "Hi there!"
    assert doc.trajectories[0].trajectory.agent is not None
    assert doc.trajectories[0].trajectory.agent.model is not None
    assert doc.trajectories[0].trajectory.agent.model.name == "gpt-5-mini"

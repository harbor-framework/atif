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

"""Parity tests for bounded descendant error lifting, log errors, and cancellation."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    consolidate_otlp_events_to_bundles,
)
from atif.adapters.otel.wire.decode import (
    decode_otlp_logs_payload,
    decode_otlp_traces_payload,
)
from atif.v2 import (
    AtifEventsDocument,
    AtifTrajectoriesDocument,
    DocumentMeta,
    EventRecord,
)

from ._compat import (
    validate_events_document_strict,
    validate_raw_record_strict,
    validate_trajectories_document_strict,
)


def _kv(key: str, val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _wire_span(
    tid: str,
    sid: str,
    name: str,
    start_s: int,
    end_s: int,
    *,
    parent: str = "",
    status: dict[str, Any] | None = None,
    attrs: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "traceId": tid,
        "spanId": sid,
        "name": name,
        "startTimeUnixNano": str(1760000000_000000000 + start_s * 100_000_000),
        "endTimeUnixNano": str(1760000000_000000000 + end_s * 100_000_000),
    }
    if parent:
        out["parentSpanId"] = parent
    if status:
        out["status"] = status
    if attrs:
        out["attributes"] = [_kv(k, v) for k, v in attrs.items()]
    if events:
        out["events"] = events
    return out


def _translate_strict(
    spans: list[dict[str, Any]],
    logs: list[dict[str, Any]] | None = None,
) -> AtifTrajectoriesDocument:
    traces_dec = decode_otlp_traces_payload({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})
    logs_dec = (
        decode_otlp_logs_payload({"resourceLogs": [{"scopeLogs": [{"logRecords": logs}]}]})
        if logs
        else None
    )
    events = OtlpAtifTranslator().translate(traces=traces_dec, logs=logs_dec)
    assert events
    parsed: list[EventRecord] = []
    for raw in events:
        validate_raw_record_strict(raw)
        if raw.get("type") == "event":
            parsed.append(EventRecord.model_validate(raw))
    validate_events_document_strict(
        AtifEventsDocument(
            meta=DocumentMeta(document_type="events", create_time="2026-10-30T18:00:00Z"),
            events=parsed,
        )
    )
    bundles = consolidate_otlp_events_to_bundles(events)
    assert len(bundles) == 1
    validate_raw_record_strict(bundles[0])
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    validate_trajectories_document_strict(doc)
    return doc


def test_descendant_traversal_limits_logs_and_cancelled_clears_error() -> None:
    tid = "22" * 16
    tool_call_out = json.dumps(
        [
            {
                "role": "assistant",
                "tool_calls": [{"id": "call_1", "function": {"name": "fetch", "arguments": "{}"}}],
            }
        ]
    )
    spans = [
        _wire_span(
            tid,
            "0000000000000001",
            "invoke_agent helper",
            0,
            100,
            attrs={
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": "helper",
                "gen_ai.conversation.id": "sess-diag",
            },
        ),
        _wire_span(
            tid,
            "0000000000000002",
            "chat model",
            10,
            20,
            parent="0000000000000001",
            status={"code": 2, "message": "Internal error"},
            attrs={
                "gen_ai.operation.name": "chat",
                "gen_ai.input.messages": json.dumps([{"role": "user", "content": "run"}]),
                "gen_ai.output.messages": tool_call_out,
            },
        ),
        _wire_span(tid, "0000000000000003", "http.retry", 11, 19, parent="0000000000000002"),
        _wire_span(
            tid,
            "0000000000000004",
            "http.post",
            12,
            18,
            parent="0000000000000003",
            status={"code": 2, "message": "Error"},
            attrs={"http.response.status_code": 503},
            events=[
                {
                    "name": "exception",
                    "attributes": [
                        _kv("exception.type", "ServiceUnavailable"),
                        _kv("exception.message", "upstream backend 503"),
                    ],
                }
            ],
        ),
        _wire_span(
            tid,
            "0000000000000005",
            "deep.socket",
            13,
            17,
            parent="0000000000000004",
            status={"code": 2, "message": "should not lift at hop 3"},
        ),
        _wire_span(
            tid,
            "0000000000000010",
            "execute_tool fetch",
            21,
            40,
            parent="0000000000000001",
            attrs={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "fetch",
                "gen_ai.tool.call.id": "call_1",
            },
        ),
        _wire_span(tid, "0000000000000011", "client.l1", 22, 39, parent="0000000000000010"),
        _wire_span(tid, "0000000000000012", "client.l2", 23, 38, parent="0000000000000011"),
        _wire_span(tid, "0000000000000013", "client.l3", 24, 37, parent="0000000000000012"),
        _wire_span(
            tid,
            "0000000000000014",
            "tcp.connect",
            25,
            36,
            parent="0000000000000013",
            status={"code": 2, "message": "connection refused on port 443"},
            attrs={"rpc.grpc.status_code": 14},
        ),
        _wire_span(
            tid,
            "0000000000000020",
            "chat model",
            50,
            60,
            parent="0000000000000001",
            status={"code": 2, "message": "Span failed"},
            attrs={"gen_ai.operation.name": "chat"},
        ),
    ]
    logs = [
        {
            "traceId": tid,
            "spanId": "0000000000000020",
            "timeUnixNano": "1760000005500000000",
            "severityText": "CRITICAL",
            "body": {"stringValue": "token budget exhausted for backend"},
        }
    ]
    doc = _translate_strict(spans, logs=logs)
    ag_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(ag_steps) == 2
    assert ag_steps[0].error is not None
    assert ag_steps[0].error.message == "upstream backend 503"
    assert ag_steps[0].error.code == "ServiceUnavailable"
    assert ag_steps[0].actions and ag_steps[0].actions[0].errored is True
    assert ag_steps[0].actions[0].error is not None
    assert ag_steps[0].actions[0].error.message == "connection refused on port 443"
    assert ag_steps[0].actions[0].error.code == "UNAVAILABLE"
    assert ag_steps[1].error is not None
    assert ag_steps[1].error.message == "token budget exhausted for backend"

    # Cancelled step clears step.error and consolidates trajectory.status == "cancelled".
    doc_c = _translate_strict(
        [
            _wire_span(
                "33" * 16,
                "33" * 8,
                "chat model",
                0,
                10,
                status={"code": 2, "message": "request cancelled by caller"},
                attrs={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.conversation.id": "sess-cancel",
                    "rpc.grpc.status_code": 1,
                    "gen_ai.input.messages": json.dumps([{"role": "user", "content": "stop"}]),
                },
            )
        ]
    )
    tws_c = doc_c.trajectories[0]
    assert tws_c.trajectory.status == "cancelled"
    assert tws_c.trajectory.error is None
    assert tws_c.steps[-1].stop_reason == "cancelled"
    assert tws_c.steps[-1].error is None


def test_descendant_traversal_stops_at_boundaries_and_depth_caps() -> None:
    tid = "24" * 16
    spans = [
        _wire_span(
            tid,
            "0000000000000001",
            "chat model",
            0,
            50,
            attrs={
                "gen_ai.operation.name": "chat",
                "gen_ai.conversation.id": "sess-bound",
                "gen_ai.input.messages": json.dumps([{"role": "user", "content": "check"}]),
                "gen_ai.output.messages": json.dumps(
                    [
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "c_deep", "function": {"name": "deep_op", "arguments": "{}"}}
                            ],
                        }
                    ]
                ),
            },
        ),
        _wire_span(
            tid,
            "0000000000000002",
            "execute_tool deep_op",
            10,
            40,
            parent="0000000000000001",
            attrs={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "deep_op",
                "gen_ai.tool.call.id": "c_deep",
                "gen_ai.tool.call.result": "ok",
            },
        ),
        _wire_span(tid, "0000000000000003", "l1", 11, 39, parent="0000000000000002"),
        _wire_span(tid, "0000000000000004", "l2", 12, 38, parent="0000000000000003"),
        _wire_span(tid, "0000000000000005", "l3", 13, 37, parent="0000000000000004"),
        _wire_span(tid, "0000000000000006", "l4", 14, 36, parent="0000000000000005"),
        _wire_span(
            tid,
            "0000000000000007",
            "l5.err",
            15,
            35,
            parent="0000000000000006",
            status={"code": 2, "message": "too deep at hop 5"},
        ),
    ]
    doc = _translate_strict(spans)
    step = next(s for s in doc.trajectories[0].steps if s.source == "agent")
    assert step.error is None
    assert step.actions and step.actions[0].errored is False


def test_llm_descendant_error_ignored_beyond_2_hops() -> None:
    """Failing non-boundary descendant at depth 3 under an LLM hop must not lift onto the hop."""
    tid = "e8" * 16
    out = json.dumps([{"role": "assistant", "content": "ok"}])
    spans = [
        _wire_span(
            tid,
            "0000000000000001",
            "chat",
            0,
            20,
            attrs={"gen_ai.operation.name": "chat", "gen_ai.output.messages": out},
        ),
        _wire_span(tid, "0000000000000002", "d1", 1, 19, parent="0000000000000001"),
        _wire_span(tid, "0000000000000003", "d2", 2, 18, parent="0000000000000002"),
        _wire_span(
            tid,
            "0000000000000004",
            "d3.err",
            3,
            17,
            parent="0000000000000003",
            status={"code": 2, "message": "too deep"},
        ),
    ]
    doc = _translate_strict(spans)
    assert next(s for s in doc.trajectories[0].steps if s.source == "agent").error is None

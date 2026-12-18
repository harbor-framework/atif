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

"""Coverage tests for OTLP correlated and standalone GenAI log translation."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.translator import OtlpAtifTranslator, translate_otlp_traces_to_atif_events
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload

from .helpers_otlp_pb import (
    TRACE_ID,
    assert_all_events_valid,
    json_span,
    json_trace_request,
    kv_int,
    kv_json,
    kv_str,
)


def test_correlated_and_standalone_log_events() -> None:
    span = json_span("0000000000000301", llm=True, i=0)
    traces = decode_otlp_traces_payload(json_trace_request([span]))
    corr_logs = decode_otlp_logs_payload(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": TRACE_ID,
                                    "spanId": "0000000000000301",
                                    "eventName": "gen_ai.system.message",
                                    "body": {"stringValue": json.dumps({"content": "corr sys"})},
                                },
                                {
                                    "traceId": TRACE_ID,
                                    "spanId": "0000000000000301",
                                    "eventName": "gen_ai.user.message",
                                    "body": {"stringValue": "corr usr"},
                                },
                                {
                                    "traceId": TRACE_ID,
                                    "spanId": "0000000000000301",
                                    "eventName": "gen_ai.choice",
                                    "body": {
                                        "stringValue": json.dumps(
                                            {"message": {"content": "corr reply"}}
                                        )
                                    },
                                },
                                {
                                    "traceId": TRACE_ID,
                                    "spanId": "0000000000000301",
                                    "eventName": "gen_ai.tool.message",
                                    "body": {
                                        "stringValue": json.dumps({"id": "c1", "content": "ok"})
                                    },
                                },
                            ]
                        }
                    ]
                }
            ]
        }
    )
    standalone_tid = "0" * 31 + "9"
    standalone_logs = decode_otlp_logs_payload(
        {
            "resourceLogs": [
                {
                    "resource": {"attributes": [kv_str("gen_ai.agent.version", "1.2.3")]},
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "unrecognized.log",
                                    "body": {"stringValue": "skip"},
                                },
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.user.message",
                                    "attributes": [
                                        kv_json("gen_ai.tool.definitions", [{"name": "ping"}])
                                    ],
                                },
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.assistant.message",
                                    "body": {
                                        "stringValue": json.dumps(
                                            {
                                                "content": "calling",
                                                "finish_reason": "tool_calls",
                                                "tool_calls": [
                                                    {
                                                        "id": "log-tc-1",
                                                        "function": {
                                                            "name": "ping",
                                                            "arguments": '{"x": 1}',
                                                        },
                                                    }
                                                ],
                                            }
                                        )
                                    },
                                },
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.tool.message",
                                    "body": {
                                        "stringValue": json.dumps(
                                            {"tool_call_id": "log-tc-1", "content": "pong"}
                                        )
                                    },
                                },
                            ]
                        }
                    ],
                }
            ]
        }
    )
    events = OtlpAtifTranslator().translate(traces=traces, logs=corr_logs)
    events_s = OtlpAtifTranslator().translate(logs=standalone_logs)
    assert_all_events_valid(events)
    assert_all_events_valid(events_s)
    assert any(
        e.get("event", {}).get("action", {}).get("action_id") == "log-tc-1"
        and "output" in e["event"]["action"]
        for e in events_s
    )
    assert any(
        e.get("event", {}).get("trajectory", {}).get("agent", {}).get("version") == "1.2.3"
        for e in events_s
    )

    # Known log trajectory session_id backfill + missing raw_c skipped
    backfill_logs = decode_otlp_logs_payload(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.user.message",
                                    "body": {"stringValue": "first"},
                                },
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.user.message",
                                    "attributes": [kv_str("session.id", "sid-late")],
                                },
                                {
                                    "traceId": standalone_tid,
                                    "eventName": "gen_ai.user.message",
                                    "body": {"stringValue": "second"},
                                },
                            ]
                        }
                    ]
                }
            ]
        }
    )
    events_bf = OtlpAtifTranslator().translate(logs=backfill_logs)
    assert events_bf[-1]["session_id"] == "sid-late"

    body_dict = {"resourceSpans": [{"scopeSpans": [{"spans": [{"attributes": [kv_int("x", 1)]}]}]}]}
    fallback_ev = translate_otlp_traces_to_atif_events(body_dict)
    assert fallback_ev and fallback_ev[0]["trajectory_id"] == "trace-1"
    assert translate_otlp_traces_to_atif_events({"resourceSpans": []}) == []


def test_native_subagent_step_and_patch_preserve_agent_name_under_override() -> None:
    def _native(eid: str, tid: str, ts: str, t_ns: int, body_ev: dict[str, Any]) -> dict[str, Any]:
        return {
            "event_name": "atif.event",
            "time_unix_nano": t_ns,
            "attributes": {},
            "body": {
                "type": "event",
                "session_id": "orig-sess",
                "trajectory_id": tid,
                "event": {"event_id": eid, "timestamp": ts, **body_ev},
            },
        }

    records = [
        _native(
            "r-init",
            "traj-root",
            "2026-01-01T00:00:00Z",
            100,
            {"trajectory": {"agent": {"name": "orig-root"}}},
        ),
        _native(
            "r-step",
            "traj-root",
            "2026-01-01T00:00:01Z",
            150,
            {"step": {"source": "agent", "agent_name": "orig-root", "content": [{"text": "r"}]}},
        ),
        _native(
            "s-early",
            "traj-sub",
            "2026-01-01T00:00:02Z",
            200,
            {"step": {"source": "agent", "agent_name": "orig-sub", "content": [{"text": "s1"}]}},
        ),
        _native(
            "s-init",
            "traj-sub",
            "2026-01-01T00:00:03Z",
            300,
            {"trajectory": {"parent_trajectory_id": "traj-root", "agent": {"name": "orig-sub"}}},
        ),
        _native(
            "s-patch",
            "traj-sub",
            "2026-01-01T00:00:04Z",
            400,
            {"trajectory": {"agent": {"name": "orig-sub", "version": "2.0"}}},
        ),
        _native(
            "s-late",
            "traj-sub",
            "2026-01-01T00:00:05Z",
            500,
            {"step": {"source": "agent", "agent_name": "orig-sub", "content": [{"text": "s2"}]}},
        ),
    ]
    decoded = {"resource_logs": [{"scope_logs": [{"scope": {}, "log_records": records}]}]}
    evs = OtlpAtifTranslator().translate(logs=decoded, agent_name_override="override-root")
    assert_all_events_valid(evs)
    by_id = {e["event"]["event_id"]: e["event"] for e in evs}
    assert by_id["r-init"]["trajectory"]["agent"]["name"] == "override-root"
    assert by_id["r-step"]["step"]["agent_name"] == "override-root"
    assert by_id["s-early"]["step"]["agent_name"] == "orig-sub"
    assert by_id["s-init"]["trajectory"]["agent"]["name"] == "orig-sub"
    assert by_id["s-patch"]["trajectory"]["agent"] == {"name": "orig-sub", "version": "2.0"}
    assert by_id["s-late"]["step"]["agent_name"] == "orig-sub"

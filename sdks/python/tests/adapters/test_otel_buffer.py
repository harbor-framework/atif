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

"""Tests for OtlpBuffer, looks_like_otel, registry integration, and zero-pydantic log parsing."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from atif import Finding, adapters, consolidate
from atif.adapters.otel import OtlpBuffer
from atif.adapters.otel.buffer import looks_like_otel, translate_otel_to_atif_events
from atif.adapters.otel.emit.emit_logs import _try_native_atif_log
from atif.adapters.otel.parse.span_model import ParsedOtelLogRecord
from atif.adapters.otel.translator import (
    _fill_missing_action_names,
    consolidate_otlp_events_to_bundles,
)
from atif.cli import main as cli_main
from atif.v2 import EventRecord

from ._compat import validate_events_strict, validate_trajectories_document_strict
from .helpers_otlp_pb import kv_int, kv_json, kv_str

_TRACE_ID = "abcdef0123456789abcdef0123456789"


def _parent_batch() -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [kv_str("service.name", "demo-svc")]},
                "scopeSpans": [
                    {
                        "scope": {"name": "demo-tracer"},
                        "spans": [
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "1111111111111111",
                                "name": "invoke_agent planner",
                                "startTimeUnixNano": "1760000000000000000",
                                "endTimeUnixNano": "1760000005000000000",
                                "status": {"code": 1},
                                "attributes": [
                                    kv_str("gen_ai.operation.name", "invoke_agent"),
                                    kv_str("gen_ai.agent.name", "planner"),
                                    kv_str("gen_ai.conversation.id", "sess-buf-1"),
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _child_batch() -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [kv_str("service.name", "demo-svc")]},
                "scopeSpans": [
                    {
                        "scope": {"name": "demo-tracer"},
                        "spans": [
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "2222222222222222",
                                "parentSpanId": "1111111111111111",
                                "name": "chat gemini-4-neon",
                                "startTimeUnixNano": "1760000001000000000",
                                "endTimeUnixNano": "1760000003000000000",
                                "attributes": [
                                    kv_str("gen_ai.operation.name", "chat"),
                                    kv_str("gen_ai.provider.name", "google"),
                                    kv_str("gen_ai.request.model", "gemini-4-neon"),
                                    kv_int("gen_ai.usage.input_tokens", 100),
                                    kv_int("gen_ai.usage.output_tokens", 20),
                                    kv_json(
                                        "gen_ai.input.messages",
                                        [
                                            {
                                                "role": "user",
                                                "parts": [{"type": "text", "content": "Hi"}],
                                            }
                                        ],
                                    ),
                                    kv_json(
                                        "gen_ai.output.messages",
                                        [
                                            {
                                                "role": "assistant",
                                                "finish_reason": "stop",
                                                "parts": [{"type": "text", "content": "Hello!"}],
                                            }
                                        ],
                                    ),
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }


def test_looks_like_otel_and_exclusions() -> None:
    assert looks_like_otel('{"resourceSpans": []}') is True
    assert looks_like_otel(b'{"resource_logs": []}') is True
    assert looks_like_otel('{"resourceSpans": []}\n{"resourceLogs": []}\n') is True
    assert looks_like_otel('[{"resourceLogs": []}]') is True
    assert (
        looks_like_otel('{"type":"meta","schema_version":"ATIF-v2.0","resourceSpans":[]}') is False
    )
    assert looks_like_otel('{"type":"user","sessionId":"s1","message":{"content":"hi"}}') is False
    assert looks_like_otel('{"role":"user","message":{"content":"hi"}}') is False
    assert looks_like_otel('{"step_index":0,"type":"USER_INPUT","content":"hi"}') is False
    assert looks_like_otel(b"\x0a\x02\x12\x00") is False


def test_otlp_buffer_out_of_order_dedup_and_flush() -> None:
    buf = OtlpBuffer()
    assert buf.flush() == []
    # Child span arrives BEFORE parent span, then is sent again as a duplicate.
    assert buf.add_traces(_child_batch()) == 1
    assert buf.add_traces(_child_batch()) == 1
    assert buf.add_traces(_parent_batch()) == 1
    assert buf.span_count == 2
    assert buf.log_count == 0

    events = buf.flush()
    assert buf.span_count == 0
    validate_events_strict(events)
    assert any(
        ev["event"].get("trajectory", {}).get("agent", {}).get("name") == "planner" for ev in events
    )


def test_otel_registry_jsonl_and_cli_convert(tmp_path: Path) -> None:
    jsonl = json.dumps(_child_batch()) + "\n" + json.dumps(_parent_batch()) + "\n"
    inp = tmp_path / "split.jsonl"
    inp.write_text(jsonl, encoding="utf-8")

    assert adapters.detect_adapter(inp) == "otel"
    events = translate_otel_to_atif_events(jsonl)
    validate_events_strict(events)
    doc = adapters.load(inp)
    validate_trajectories_document_strict(doc)
    assert len(doc.trajectories) == 1
    traj = doc.trajectories[0].trajectory
    assert traj.agent is not None and traj.agent.name == "planner"
    assert traj.agent.model is not None and traj.agent.model.name == "gemini-4-neon"

    out_atif = tmp_path / "out.atif.jsonl"
    assert cli_main(["convert", str(inp), "-o", str(out_atif)]) == 0
    assert out_atif.exists()


def test_native_atif_log_structural_fallback_without_pydantic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setitem(sys.modules, "atif.v2", None)

    def _rec(body: dict[str, Any]) -> ParsedOtelLogRecord:
        return ParsedOtelLogRecord(
            trace_id=_TRACE_ID,
            span_id="",
            time_ns=1_760_000_000_000_000_000,
            ts="2026-10-30T10:00:00Z",
            event_name="atif.event",
            body=json.dumps(body),
            attrs={},
            resource_attrs={},
            scope_name="",
            severity_number=9,
            severity_text="INFO",
        )

    valid_step = {
        "type": "event",
        "trajectory_id": "t1",
        "event": {
            "event_id": "e1",
            "timestamp": "2026-10-30T10:00:00Z",
            "step": {"source": "user"},
        },
    }
    valid_sess = {
        "type": "event",
        "session_id": "s1",
        "event": {"event_id": "e0", "timestamp": "2026-10-30T10:00:00Z", "session": {}},
    }
    bad_sess = {**valid_sess, "trajectory_id": "t1"}
    bad_step = {
        "type": "event",
        "event": {
            "event_id": "e2",
            "timestamp": "2026-10-30T10:00:00Z",
            "step": {"source": "user"},
        },
    }
    assert _try_native_atif_log(_rec(valid_step), "atif.event") == valid_step
    assert _try_native_atif_log(_rec(valid_sess), "atif.event") == valid_sess
    assert _try_native_atif_log(_rec(bad_sess), "atif.event") is None
    assert _try_native_atif_log(_rec(bad_step), "atif.event") is None


def test_native_atif_logs_preserved_when_correlated_with_span() -> None:
    def _native_event(event_id: str, text: str) -> dict[str, Any]:
        return {
            "type": "event",
            "session_id": "sess-buf-1",
            "trajectory_id": _TRACE_ID,
            "event": {
                "event_id": event_id,
                "timestamp": "2026-10-30T10:00:02Z",
                "step": {"source": "system", "content": [{"text": text}]},
            },
        }

    ev_atif = _native_event("native-atif-1", "from atif.event")
    ev_genai = _native_event("native-genai-2", "from gen_ai.trajectory.event")
    ev_unnamed = _native_event("native-unnamed-3", "from unnamed native log")
    ev_tool_payload = _native_event("tool-body-not-native", "inside tool output")

    logs_batch = {
        "resourceLogs": [
            {
                "resource": {"attributes": [kv_str("service.name", "demo-svc")]},
                "scopeLogs": [
                    {
                        "scope": {"name": "demo-logger"},
                        "logRecords": [
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "1111111111111111",
                                "timeUnixNano": "1760000002000000000",
                                "eventName": "atif.event",
                                "body": {"stringValue": json.dumps(ev_atif)},
                            },
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "1111111111111111",
                                "timeUnixNano": "1760000002100000000",
                                "eventName": "gen_ai.trajectory.event",
                                "body": {"stringValue": json.dumps(ev_genai)},
                            },
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "1111111111111111",
                                "timeUnixNano": "1760000002200000000",
                                "body": {"stringValue": json.dumps(ev_unnamed)},
                            },
                            {
                                "traceId": _TRACE_ID,
                                "spanId": "2222222222222222",
                                "timeUnixNano": "1760000002300000000",
                                "eventName": "gen_ai.tool.message",
                                "body": {"stringValue": json.dumps(ev_tool_payload)},
                            },
                        ],
                    }
                ],
            }
        ]
    }

    buf = OtlpBuffer()
    buf.add_traces(_parent_batch())
    buf.add_traces(_child_batch())
    buf.add_logs(logs_batch)
    events = buf.flush()
    validate_events_strict(events)

    event_ids = {ev["event"]["event_id"] for ev in events if ev.get("type") == "event"}
    assert {"native-atif-1", "native-genai-2", "native-unnamed-3"} <= event_ids
    assert "tool-body-not-native" not in event_ids


def test_fill_missing_action_names_scoped_by_trajectory() -> None:
    trace_a = "11111111111111111111111111111111"
    trace_b = "22222222222222222222222222222222"
    logs_batch = {
        "resourceLogs": [
            {
                "resource": {"attributes": [kv_str("service.name", "demo-svc")]},
                "scopeLogs": [
                    {
                        "scope": {"name": "demo-logger"},
                        "logRecords": [
                            {
                                "traceId": trace_a,
                                "spanId": "aaaaaaaaaaaaaaaa",
                                "timeUnixNano": "1760000001000000000",
                                "eventName": "gen_ai.tool.message",
                                "attributes": [kv_str("gen_ai.conversation.id", "sess-a")],
                                "body": {
                                    "stringValue": json.dumps({"id": "call_1", "content": "ok-a"})
                                },
                            },
                            {
                                "traceId": trace_b,
                                "spanId": "bbbbbbbbbbbbbbbb",
                                "timeUnixNano": "1760000002000000000",
                                "eventName": "gen_ai.tool.message",
                                "attributes": [kv_str("gen_ai.conversation.id", "sess-b")],
                                "body": {
                                    "stringValue": json.dumps({"id": "call_1", "content": "ok-b"})
                                },
                            },
                        ],
                    }
                ],
            }
        ]
    }

    buf = OtlpBuffer()
    buf.add_logs(logs_batch)
    events = buf.flush()
    validate_events_strict(events)

    action_events = [ev for ev in events if ev.get("type") == "event" and "action" in ev["event"]]
    assert len(action_events) == 2
    assert {ev["trajectory_id"]: ev["event"]["action"]["name"] for ev in action_events} == {
        "sess-a": "tool",
        "sess-b": "tool",
    }

    findings: list[Finding] = []
    consolidate([EventRecord.model_validate(ev) for ev in events], on_finding=findings.append)
    assert not any(f.rule_id == "consolidation-missing-action-name" for f in findings)

    # A follow-up patch in the same trajectory keeps its omitted name, while a new
    # trajectory reusing call_1 still receives the fallback name.
    synthetic = [
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2026-10-30T10:00:00Z",
                "action": {"action_id": "call_1"},
            },
        },
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e2",
                "timestamp": "2026-10-30T10:00:01Z",
                "action": {"action_id": "call_1", "output": [{"text": "done"}]},
            },
        },
        {
            "type": "event",
            "trajectory_id": "t2",
            "event": {
                "event_id": "e3",
                "timestamp": "2026-10-30T10:00:02Z",
                "action": {"action_id": "call_1"},
            },
        },
    ]
    patched = _fill_missing_action_names(synthetic)
    assert patched[0]["event"]["action"]["name"] == "tool_output"
    assert "name" not in patched[1]["event"]["action"]
    assert patched[2]["event"]["action"]["name"] == "tool_output"


def test_multitrace_session_merges_into_single_trajectory_in_order() -> None:
    """Multiple OTel traces sharing a conversation ID fold into one root trajectory."""
    t1 = "11111111111111111111111111111111"
    t2 = "22222222222222222222222222222222"
    t_solo = "33333333333333333333333333333333"

    def _turn_spans(
        tid: str,
        sid: str | None,
        base_ns: int,
        user_text: str,
        reply_text: str,
        suffix: str,
        *,
        fail: bool = False,
    ) -> list[dict[str, Any]]:
        conv = [kv_str("gen_ai.conversation.id", sid)] if sid else []
        ag_span: dict[str, Any] = {
            "traceId": tid,
            "spanId": f"{suffix}000000000000001",
            "name": "invoke_agent helper",
            "startTimeUnixNano": str(base_ns),
            "endTimeUnixNano": str(base_ns + 5_000_000_000),
            "attributes": [kv_str("gen_ai.operation.name", "invoke_agent"), *conv],
        }
        if fail:
            ag_span["status"] = {"code": 2, "message": "turn 2 failed"}
        llm_span: dict[str, Any] = {
            "traceId": tid,
            "spanId": f"{suffix}000000000000002",
            "parentSpanId": f"{suffix}000000000000001",
            "name": "chat gemini-4-neon",
            "startTimeUnixNano": str(base_ns + 1_000_000_000),
            "endTimeUnixNano": str(base_ns + 2_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.request.model", "gemini-4-neon"),
                kv_str(
                    "gen_ai.system_instructions",
                    json.dumps([{"type": "text", "content": "Be brief."}]),
                ),
                kv_str(
                    "gen_ai.input.messages",
                    json.dumps(
                        [{"role": "user", "parts": [{"type": "text", "content": user_text}]}]
                    ),
                ),
                kv_str(
                    "gen_ai.output.messages",
                    json.dumps(
                        [
                            {
                                "role": "assistant",
                                "parts": [
                                    {"type": "text", "content": reply_text},
                                    {
                                        "type": "tool_call",
                                        "id": "call_1",
                                        "name": "ping",
                                        "arguments": {"n": suffix},
                                    },
                                ],
                            }
                        ]
                    ),
                ),
                *conv,
            ],
        }
        tool_span: dict[str, Any] = {
            "traceId": tid,
            "spanId": f"{suffix}000000000000003",
            "parentSpanId": f"{suffix}000000000000001",
            "name": "execute_tool ping",
            "startTimeUnixNano": str(base_ns + 2_000_000_000),
            "endTimeUnixNano": str(base_ns + 3_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "execute_tool"),
                kv_str("gen_ai.tool.name", "ping"),
                kv_str("gen_ai.tool.call.id", "call_1"),
                kv_str("gen_ai.tool.call.result", f"pong-{suffix}"),
                *conv,
            ],
        }
        return [ag_span, llm_span, tool_span]

    # Submit turn 2 before turn 1 to verify chronological sorting across traces.
    buf = OtlpBuffer()
    buf.add_traces(
        {
            "resourceSpans": [
                {
                    "resource": {"attributes": [kv_str("service.name", "demo-svc")]},
                    "scopeSpans": [
                        {
                            "scope": {"name": "demo"},
                            "spans": [
                                *_turn_spans(
                                    t2,
                                    "conv-multi",
                                    1_760_000_020_000_000_000,
                                    "second",
                                    "r2",
                                    "b",
                                    fail=True,
                                ),
                                *_turn_spans(
                                    t1, "conv-multi", 1_760_000_010_000_000_000, "first", "r1", "a"
                                ),
                                *_turn_spans(
                                    t_solo, None, 1_760_000_030_000_000_000, "solo", "r3", "c"
                                ),
                            ],
                        }
                    ],
                }
            ]
        }
    )
    # Standalone evaluation log with only traceId (no conversation ID) attaches to conv-multi.
    buf.add_logs(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": t1,
                                    "timeUnixNano": "1760000016000000000",
                                    "eventName": "gen_ai.evaluation.result",
                                    "attributes": [
                                        kv_str("gen_ai.evaluation.name", "helpfulness"),
                                        kv_int("gen_ai.evaluation.score.value", 1),
                                    ],
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    )
    events = buf.flush()
    validate_events_strict(events)
    traj_events = [
        e
        for e in events
        if e.get("type") == "event"
        and e.get("trajectory_id") == "conv-multi"
        and "trajectory" in e["event"]
    ]
    assert len(traj_events) == 2
    assert "extensions" not in traj_events[1]["event"]["trajectory"]

    eval_evs = [e for e in events if e.get("type") == "extension"]
    assert len(eval_evs) == 1
    assert eval_evs[0]["trajectory_id"] == "conv-multi"
    assert eval_evs[0]["extension"]["namespace"] == "io.opentelemetry.evaluations"

    bundles = {
        b["trajectories"][0]["trajectory_id"]: b for b in consolidate_otlp_events_to_bundles(events)
    }
    assert set(bundles) == {"conv-multi", t_solo}
    for b in bundles.values():
        validate_trajectories_document_strict(b)

    multi = bundles["conv-multi"]["trajectories"][0]
    traj = multi["trajectory"]
    assert traj["status"] == "failed"
    assert traj["error"]["message"] == "turn 2 failed"
    otel_ext = traj["extensions"]["io.opentelemetry"]
    assert otel_ext["trace_id"] == t1
    assert otel_ext["trace_ids"] == [t1, t2]
    assert otel_ext["service_name"] == "demo-svc"

    sys_steps = [s for s in multi["steps"] if s["source"] == "system"]
    assert len(sys_steps) == 1
    user_texts = [s["content"][0]["text"] for s in multi["steps"] if s["source"] == "user"]
    assert user_texts == ["first", "second"]
    agent_steps = [s for s in multi["steps"] if s["source"] == "agent"]
    assert [s["extensions"]["io.opentelemetry"]["trace_id"] for s in agent_steps] == [
        t1,
        t2,
    ]
    action_ids = [a["action_id"] for s in agent_steps for a in s.get("actions") or []]
    assert len(action_ids) == 2 and len(set(action_ids)) == 2
    assert [
        (a["arguments"]["n"], a["output"][0]["text"]) for s in agent_steps for a in s["actions"]
    ] == [
        ("a", "pong-a"),
        ("b", "pong-b"),
    ]
    assert all(a["environment_name"] == "demo-svc" for s in agent_steps for a in s["actions"])

    solo_ext = bundles[t_solo]["trajectories"][0]["trajectory"]["extensions"]["io.opentelemetry"]
    assert solo_ext["trace_id"] == t_solo
    assert "trace_ids" not in solo_ext

    # Sticky failed status & error (OK / cancelled / codeless second failure).
    for suffix, t2_attrs, t2_status in (
        ("ok", [], {"code": 1}),
        ("cancel", [kv_str("gen_ai.response.finish_reason", "cancelled")], {}),
        ("fail2", [], {"code": 2, "message": "t2 boom"}),
    ):
        sid = f"conv-sticky-{suffix}"
        s1 = _turn_spans(t1, sid, 1_760_000_010_000_000_000, "u1", "a1", "a", fail=True)
        s1[0]["status"] = {"code": 2, "message": "t1 boom"}
        s1[0]["attributes"].append(kv_str("error.type", "InternalError"))
        s2 = _turn_spans(t2, sid, 1_760_000_020_000_000_000, "u2", "a2", "b")
        s2[0]["attributes"].extend(t2_attrs)
        if t2_status:
            s2[0]["status"] = t2_status
        b = OtlpBuffer()
        b.add_traces({"resourceSpans": [{"scopeSpans": [{"spans": [*s1, *s2]}]}]})
        out = consolidate_otlp_events_to_bundles(b.flush())[0]["trajectories"][0]["trajectory"]
        assert out["status"] == "failed"
        assert out["error"]["message"] == "t1 boom"
        assert out["error"]["code"] == "InternalError"

    # Reused call_1 across traces paired with standalone gen_ai.tool.message logs.
    s1 = _turn_spans(t1, "conv-call", 1_760_000_010_000_000_000, "u1", "a1", "a")[:2]
    s2 = _turn_spans(t2, "conv-call", 1_760_000_020_000_000_000, "u2", "a2", "b")[:2]
    cb = OtlpBuffer()
    cb.add_traces({"resourceSpans": [{"scopeSpans": [{"spans": [*s1, *s2]}]}]})
    cb.add_logs(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": t1,
                                    "timeUnixNano": "1760000013000000000",
                                    "eventName": "gen_ai.tool.message",
                                    "attributes": [kv_str("gen_ai.tool.call.id", "call_1")],
                                    "body": {"stringValue": "res-a"},
                                },
                                {
                                    "traceId": t2,
                                    "timeUnixNano": "1760000023000000000",
                                    "eventName": "gen_ai.tool.message",
                                    "attributes": [kv_str("gen_ai.tool.call.id", "call_1")],
                                    "body": {"stringValue": "res-b"},
                                },
                            ]
                        }
                    ]
                }
            ]
        }
    )
    c_steps = [
        s
        for s in consolidate_otlp_events_to_bundles(cb.flush())[0]["trajectories"][0]["steps"]
        if s["source"] == "agent"
    ]
    assert [s["actions"][0]["output"][0]["text"] for s in c_steps] == ["res-a", "res-b"]

    # Turn 2 prompt on invoke_agent survives and start_ns == 0 spans do not invert order.
    p1 = _turn_spans(t1, "conv-prompt", 1_760_000_010_000_000_000, "u1", "a1", "a")[:2]
    p2 = _turn_spans(t2, "conv-prompt", 1_760_000_020_000_000_000, "u2", "a2", "b")[:2]
    for spans, prompt in ((p1, "turn 1"), (p2, "turn 2")):
        spans[1]["attributes"] = [
            a for a in spans[1]["attributes"] if a["key"] != "gen_ai.input.messages"
        ]
        spans[0]["attributes"].append(
            kv_json(
                "gen_ai.input.messages",
                [{"role": "user", "parts": [{"type": "text", "content": prompt}]}],
            )
        )
    zero = {
        "traceId": t2,
        "spanId": "f" * 16,
        "name": "untimestamped",
        "startTimeUnixNano": "0",
        "endTimeUnixNano": "0",
    }
    pb = OtlpBuffer()
    pb.add_traces({"resourceSpans": [{"scopeSpans": [{"spans": [*p2, zero, *p1]}]}]})
    p_res = consolidate_otlp_events_to_bundles(pb.flush())[0]["trajectories"][0]
    assert p_res["trajectory"]["extensions"]["io.opentelemetry"]["trace_ids"] == [t1, t2]
    assert [s["content"][0]["text"] for s in p_res["steps"] if s["source"] == "user"] == [
        "turn 1",
        "turn 2",
    ]


def test_log_session_id_override_not_clobbered_after_eval_log() -> None:
    """`session_id_override` stays intact when a later log carries `gen_ai.conversation.id`."""
    buf = OtlpBuffer()
    buf.add_logs(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "traceId": "4" * 32,
                                    "timeUnixNano": "1760000001000000000",
                                    "eventName": "gen_ai.evaluation.result",
                                    "attributes": [kv_str("gen_ai.evaluation.name", "ok")],
                                },
                                {
                                    "traceId": "4" * 32,
                                    "timeUnixNano": "1760000002000000000",
                                    "eventName": "gen_ai.user.message",
                                    "attributes": [kv_str("gen_ai.conversation.id", "inner-sess")],
                                    "body": {"stringValue": "hello"},
                                },
                            ]
                        }
                    ]
                }
            ]
        }
    )
    events = buf.flush(session_id_override="forced-sess")
    assert events and all(e["session_id"] == "forced-sess" for e in events)


def test_otel_adapter_untimestamped_determinism_options_and_public_all() -> None:
    """OTel untimestamped spans use epoch fallback; adapter_options plumbs limits and logs."""
    import atif.adapters.otel as otel_mod
    from atif.adapters._common import EPOCH_ISO
    from atif.adapters.otel import OtlpLimitError, OtlpLimits

    # 1. Public __all__ is trimmed to the intentional OTel API (no MAX_* constants).
    assert not any(name.startswith("MAX_") for name in otel_mod.__all__)
    assert {
        "OtelAdapter",
        "OtlpBuffer",
        "OtlpLimits",
        "OtlpLimitError",
        "DEFAULT_OTLP_LIMITS",
    } <= set(otel_mod.__all__)
    assert "OtlpBuffer" not in adapters.__all__

    # 2. Untimestamped span falls back deterministically to EPOCH_ISO (never wall-clock).
    otlp_zero = json.dumps(
        {
            "resourceSpans": [
                {
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "0102030405060708090a0b0c0d0e0f10",
                                    "spanId": "1111111111111111",
                                    "name": "chat gemini-4-neon",
                                    "attributes": [
                                        kv_str("gen_ai.operation.name", "chat"),
                                        kv_str("gen_ai.request.model", "gemini-4-neon"),
                                        kv_str(
                                            "gen_ai.output.messages",
                                            '[{"role":"assistant","parts":[{"type":"text","content":"hi"}]}]',
                                        ),
                                    ],
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    )
    e1 = list(adapters.iter_events_bytes(otlp_zero, from_format="otel"))
    e2 = list(adapters.iter_events_bytes(otlp_zero, from_format="otel"))
    assert e1 == e2
    assert e1 and e1[0]["event"]["timestamp"] == EPOCH_ISO

    # 3. ConvertOptions.adapter_options plumbs limits and companion logs through OtelAdapter.
    tight = OtlpLimits(max_spans=0)
    with pytest.raises(OtlpLimitError):
        list(
            adapters.iter_events_bytes(
                otlp_zero,
                from_format="otel",
                options=adapters.ConvertOptions(adapter_options={"limits": tight}),
            )
        )

    companion_logs = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "traceId": "0102030405060708090a0b0c0d0e0f10",
                                "spanId": "1111111111111111",
                                "timeUnixNano": "1760000000000000000",
                                "eventName": "gen_ai.evaluation.result",
                                "attributes": [
                                    kv_str("gen_ai.evaluation.name", "correctness"),
                                    kv_str("gen_ai.evaluation.score.label", "pass"),
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }
    with_logs = list(
        adapters.iter_events_bytes(
            otlp_zero,
            from_format="otel",
            options=adapters.ConvertOptions(adapter_options={"logs": companion_logs}),
        )
    )
    assert any(
        ev.get("type") == "extension"
        and ev.get("extension", {}).get("namespace") == "io.opentelemetry.evaluations"
        for ev in with_logs
    )

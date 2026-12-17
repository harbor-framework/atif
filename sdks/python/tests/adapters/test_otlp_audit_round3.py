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

"""Regression tests for OTLP receiver round-3 groupagent-agent-o11y review fixes."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel import extract_otel_log_records
from atif.adapters.otel.emit.emit_llm_standalone import emit_llm_span, log_content_parts
from atif.adapters.otel.graph.hop import Hop, HopContent, resolve_hop
from atif.adapters.otel.graph.hop_grouping import _orphan_asst_slot, collect_hops
from atif.adapters.otel.graph.scope import ScopeMap
from atif.adapters.otel.parse.messages import extract_llm_messages
from atif.adapters.otel.parse.parts import is_content_part_list
from atif.adapters.otel.parse.span_model import OtelSpan, TrajectoryState
from atif.adapters.otel.translator import OtlpAtifTranslator, translate_otlp_logs_to_atif_events
from atif.adapters.otel.wire.decode import decode_otlp_traces_payload

from .helpers_otlp_pb import (
    TRACE_ID,
    assert_all_events_valid,
    json_trace_request,
    kv_json,
    kv_str,
)


def _sp(span_id: str, parent_span_id: str = "", i: int = 0, **attrs: Any) -> OtelSpan:
    return OtelSpan(
        trace_id=TRACE_ID,
        span_id=span_id,
        parent_span_id=parent_span_id,
        name="chat",
        kind=3,
        start_ns=100 + i * 10,
        end_ns=105 + i * 10,
        start_ts=f"2026-01-01T00:00:0{i}Z",
        end_ts=f"2026-01-01T00:00:0{i}.500Z",
        resource_attrs={},
        scope_name="test.scope",
        scope_version="",
        attrs={"gen_ai.operation.name": "chat", **attrs},
    )


def _json_span(span_id: str, parent: str, i: int, attrs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "traceId": TRACE_ID,
        "spanId": span_id,
        "parentSpanId": parent,
        "name": "chat",
        "startTimeUnixNano": str(100 + i * 10),
        "endTimeUnixNano": str(105 + i * 10),
        "attributes": [kv_str("gen_ai.operation.name", "chat"), *attrs],
    }


def _log_req(scope: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"resourceLogs": [{"scopeLogs": [{"scope": scope, "logRecords": records}]}]}


def test_orphan_backfill_handles_filtered_output_and_system_only_input() -> None:
    user_only_out = [{"role": "user", "content": "echo"}]
    # Case 1: orphan h0 (filtered-empty output) followed by h1 with no assistant messages.
    payload_no_asst = json_trace_request(
        [
            _json_span("01" * 8, "ff" * 8, 0, [kv_json("gen_ai.output.messages", user_only_out)]),
            _json_span(
                "02" * 8,
                "",
                1,
                [kv_json("gen_ai.input.messages", [{"role": "user", "content": "q"}])],
            ),
        ]
    )
    evs = OtlpAtifTranslator().translate(traces=decode_otlp_traces_payload(payload_no_asst))
    assert_all_events_valid(evs)

    # Case 2: orphan h0 must not steal h1's "from-h1" assistant message via h2's input history.
    h0 = _sp("01" * 8, "ff" * 8, 0, **{"gen_ai.output.messages": json.dumps(user_only_out)})
    h1 = _sp(
        "02" * 8,
        "",
        1,
        **{"gen_ai.output.messages": json.dumps([{"role": "assistant", "content": "from-h1"}])},
    )
    h2 = _sp(
        "03" * 8,
        "",
        2,
        **{
            "gen_ai.input.messages": json.dumps(
                [
                    {"role": "user", "content": "u0"},
                    {"role": "assistant", "content": "from-h1"},
                    {"role": "user", "content": "u1"},
                ]
            )
        },
    )
    hops = collect_hops(
        [h0, h1, h2], {h0.span_id: h0, h1.span_id: h1, h2.span_id: h2}, ScopeMap([], {})
    )
    assert hops[0].content.output_msgs == []
    assert hops[0].content.input_msgs == []

    # Case 3: orphan with input_source="span" and system-only input is skipped without backfill.
    sys_h0 = _sp(
        "04" * 8,
        "ff" * 8,
        0,
        **{"gen_ai.input.messages": json.dumps([{"role": "system", "content": "sys"}])},
    )
    later = _sp(
        "05" * 8,
        "",
        1,
        **{
            "gen_ai.input.messages": json.dumps(
                [{"role": "user", "content": "u0"}, {"role": "assistant", "content": "a0"}]
            )
        },
    )
    sys_hops = collect_hops(
        [sys_h0, later], {sys_h0.span_id: sys_h0, later.span_id: later}, ScopeMap([], {})
    )
    assert sys_hops[0].content.input_source == "span"
    assert sys_hops[0].content.input_msgs == []
    assert sys_hops[0].content.output_msgs == []


def test_orphan_asst_slot_direct_hop_content_guards() -> None:
    h_offloaded = Hop(
        primary=_sp("11" * 8, "ff" * 8, 0),
        group=[],
        scope=0,
        content=HopContent(
            input_msgs=[{"role": "user", "parts": [{"text": "hi"}]}],
            output_source=None,
            unresolved_refs={"gen_ai.output.messages": "s3://bucket/out.json"},
        ),
    )
    h_later = Hop(primary=_sp("12" * 8, "", 1), group=[], scope=0, content=HopContent())
    assert _orphan_asst_slot([h_offloaded, h_later], [0, 1], 0, 1, 1) is None

    h_zero = Hop(
        primary=_sp("13" * 8, "ff" * 8, 0),
        group=[],
        scope=0,
        content=HopContent(output_source="span", output_msgs=[]),
    )
    assert _orphan_asst_slot([h_zero, h_later], [0, 1], 0, 1, 0) is None

    h_two = Hop(
        primary=_sp("14" * 8, "ff" * 8, 0),
        group=[],
        scope=0,
        content=HopContent(
            output_source="span",
            output_msgs=[{"role": "assistant"}, {"role": "assistant"}],
        ),
    )
    assert _orphan_asst_slot([h_two, h_later], [0, 1], 0, 1, 2) is None


def test_fallback_extraction_does_not_stringify_decoded_empty_or_scalar() -> None:
    _, in_fallback, _ = extract_llm_messages(
        {"input.value": '{"messages": []}', "traceloop.entity.input": "real input"}
    )
    assert in_fallback[0]["parts"] == [{"text": "real input"}]
    assert extract_llm_messages({"input.value": {"messages": []}})[1] == []
    assert extract_llm_messages({"input.value": 12345})[1] == []

    _, _, out_fallback = extract_llm_messages(
        {"output.value": '{"choices": []}', "traceloop.entity.output": "real output"}
    )
    assert out_fallback[0]["parts"] == [{"text": "real output"}]
    assert extract_llm_messages({"output.value": {"messages": []}})[2] == []
    assert extract_llm_messages({"output.value": 42})[2] == []


def test_log_content_parts_requires_recognized_part_list() -> None:
    plain_arrays = [
        '["a.py", 42, null]',
        '["a.py", "b.py"]',
        '[{"id": 1, "text": "hello", "score": 0.9}]',
        "[]",
        "[1, 2]",
        '[{"type": "custom", "text": "x"}]',
    ]
    for raw_s in plain_arrays:
        assert log_content_parts(raw_s) == [{"text": raw_s}]

    assert log_content_parts('[{"type": "text", "content": "parsed"}]') == [{"text": "parsed"}]
    assert log_content_parts('[{"text": "plan", "thought": true}]') == [
        {"type": "reasoning", "reasoning": {"text": "plan"}}
    ]
    assert not is_content_part_list([{1: "non-str-key"}])
    assert not is_content_part_list([{"type": 123, "text": "x"}])


def test_staging_log_id_includes_scope_version() -> None:
    def _extract_with_ver(ver: str) -> str:
        rec = {"traceId": TRACE_ID, "body": {"stringValue": "x"}}
        return extract_otel_log_records(_log_req({"name": "s", "version": ver}, [rec]))[0].log_id

    assert _extract_with_ver("1.0.0") != _extract_with_ver("2.0.0")


def test_content_refs_resolution_for_system_truncated_and_standalone_flavors() -> None:
    hop_resolved = resolve_hop(
        [
            _sp(
                "21" * 8,
                "",
                0,
                **{
                    "gen_ai.system_instructions_ref": "s3://b/sys.json",
                    "ai.prompt.system": "Be helpful",
                },
            )
        ]
    )
    assert "gen_ai.system_instructions" not in hop_resolved.unresolved_refs

    hop_sys_trunc = resolve_hop(
        [
            _sp(
                "22" * 8,
                "",
                0,
                **{
                    "gen_ai.system_instructions": '[{"text": "cut',
                    "gen_ai.system_instructions_ref": "s3://b/sys.json",
                },
            )
        ]
    )
    assert hop_sys_trunc.unresolved_refs["gen_ai.system_instructions"] == "s3://b/sys.json"

    hop_out_trunc = resolve_hop(
        [
            _sp(
                "23" * 8,
                "",
                0,
                **{
                    "gen_ai.output.messages": '[{"role": "assistant", "content": "cut',
                    "gen_ai.output.messages_ref": "s3://b/out.json",
                },
            )
        ]
    )
    assert hop_out_trunc.unresolved_refs["gen_ai.output.messages"] == "s3://b/out.json"

    events: list[dict[str, Any]] = []
    seq = 0

    def next_id(prefix: str) -> str:
        nonlocal seq
        seq += 1
        return f"{prefix}-{seq}"

    t_state = TrajectoryState(trajectory_id="t1", session_id="s1", agent_name="ag")
    eff = {
        "ai.prompt.messages": json.dumps([{"role": "user", "content": "hi"}]),
        "llm.output_messages.0.message.role": "assistant",
        "llm.output_messages.0.message.content": "hello",
        "gen_ai.input.messages_ref": "s3://b/in.json",
        "gen_ai.output.messages_ref": "s3://b/out.json",
    }
    emit_llm_span(
        sp=_sp("24" * 8), eff_attrs=eff, t_state=t_state, events=events, next_event_id=next_id
    )
    ag_ev = next(e for e in events if e["event"].get("step", {}).get("source") == "agent")
    otel_ext = ag_ev["event"]["step"]["extensions"]["io.opentelemetry"]
    assert "content_refs" not in otel_ext


def test_tool_message_log_fallback_ids_and_implicit_reasoning_gating() -> None:
    def _choice_and_tool(
        scope: str, call_id: str, tool_attrs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        msg = {
            "content": "Let me check that file.",
            "tool_calls": [{"id": call_id, "name": "read", "arguments": {}}],
        }
        payload = _log_req(
            {"name": scope},
            [
                {
                    "traceId": TRACE_ID,
                    "timeUnixNano": "100",
                    "eventName": "gen_ai.choice",
                    "body": {"stringValue": json.dumps({"message": msg})},
                },
                {
                    "traceId": TRACE_ID,
                    "timeUnixNano": "200",
                    "eventName": "gen_ai.tool.message",
                    "attributes": tool_attrs,
                    "body": {"stringValue": "ok"},
                },
            ],
        )
        evs = translate_otlp_logs_to_atif_events(payload)
        assert_all_events_valid(evs)
        return evs

    evs_tc1 = _choice_and_tool(
        "opentelemetry.instrumentation.openai",
        "tc-1",
        [kv_str("id", "<not specified>"), kv_str("tool_call_id", "tc-1")],
    )
    ag_tc1 = next(e for e in evs_tc1 if e["event"].get("step", {}).get("source") == "agent")
    assert ag_tc1["event"]["step"]["content"][0] == {"text": "Let me check that file."}
    res_tc1 = [e for e in evs_tc1 if "action" in e["event"]]
    assert len(res_tc1) == 1
    assert res_tc1[0]["event"]["action"]["action_id"] == "tc-1"
    assert "type" not in res_tc1[0]["event"]["action"]

    evs_tc2 = _choice_and_tool("google.adk", "tc-2", [kv_str("gen_ai.tool.call.id", "tc-2")])
    ag_tc2 = next(e for e in evs_tc2 if e["event"].get("step", {}).get("source") == "agent")
    assert ag_tc2["event"]["step"]["content"][0] == {
        "type": "reasoning",
        "reasoning": {"text": "Let me check that file."},
    }
    res_tc2 = [e for e in evs_tc2 if "action" in e["event"]]
    assert len(res_tc2) == 1
    assert res_tc2[0]["event"]["action"]["action_id"] == "tc-2"
    assert "type" not in res_tc2[0]["event"]["action"]

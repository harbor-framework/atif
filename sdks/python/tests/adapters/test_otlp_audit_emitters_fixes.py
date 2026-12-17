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

"""Regression tests for OTLP P1-19..25 and live ScopeMap -> build_scope_header_patch pipeline."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.emit.emit_hop_actions import declare_hop_actions
from atif.adapters.otel.emit.emit_llm_standalone import emit_llm_span
from atif.adapters.otel.emit.emit_logs import emit_standalone_logs
from atif.adapters.otel.emit.emit_tool_parts import tool_span_result
from atif.adapters.otel.graph.hop import Hop, resolve_hop
from atif.adapters.otel.graph.prompt_index import (
    ScopePromptIndex,
    responses_from_later_prompts_indexed,
)
from atif.adapters.otel.graph.scope_helpers import Scope, pair_router_tools
from atif.adapters.otel.graph.tool_binding import DeclaredToolCall, bind_scope_tools
from atif.adapters.otel.parse.classify import SpanKind, classify_span
from atif.adapters.otel.parse.metrics import extract_step_metrics
from atif.adapters.otel.parse.msg_norm import extract_system_text, normalize_genai_message
from atif.adapters.otel.parse.parts import parse_parts_with_thought_flag
from atif.adapters.otel.parse.reasoning import (
    MAX_INLINE_MEDIA_CHARS,
    build_media_content_part,
)
from atif.adapters.otel.parse.salvage import attr_get, parse_json_lenient
from atif.adapters.otel.parse.span_model import (
    OtelSpan,
    ParsedOtelLogRecord,
    TrajectoryState,
)
from atif.adapters.otel.translator import (
    translate_otlp_traces,
    translate_otlp_traces_to_atif_events,
)

from .helpers_otlp_pb import kv_str


def _sp(span_id: str, **kw: Any) -> OtelSpan:
    defaults: dict[str, Any] = {
        "trace_id": "01" * 16,
        "span_id": span_id,
        "parent_span_id": "",
        "name": "chat",
        "kind": 1,
        "start_ns": 100,
        "end_ns": 200,
        "start_ts": "2026-01-01T00:00:00Z",
        "end_ts": "2026-01-01T00:00:01Z",
        "resource_attrs": {},
        "scope_name": "",
        "scope_version": "",
        "attrs": {},
        "has_end_time": True,
    }
    defaults.update(kw)
    return OtelSpan(**defaults)


def test_p1_19_20_standalone_logs_and_llm() -> None:
    evs: list[dict[str, Any]] = []
    seq = [0]

    def _nid(p: str) -> str:
        seq[0] += 1
        return f"{p}-{seq[0]}"

    logs = [
        ParsedOtelLogRecord(
            trace_id="tr1",
            span_id="",
            time_ns=1,
            ts="2026-01-01T00:00:00Z",
            event_name="gen_ai.user.message",
            body={"content": [{"type": "text", "text": "multi"}]},
            attrs={},
            resource_attrs={},
            scope_name="t",
            index=0,
        ),
        ParsedOtelLogRecord(
            trace_id="tr1",
            span_id="",
            time_ns=2,
            ts="2026-01-01T00:00:01Z",
            event_name="gen_ai.assistant.message",
            body={"tool_calls": [{"id": "c1", "name": "ls", "arguments": {}}]},
            attrs={"gen_ai.conversation.id": "sess-42"},
            resource_attrs={},
            scope_name="t",
            index=1,
        ),
    ]
    emit_standalone_logs(
        logs=logs,
        known_trajs={},
        events=evs,
        next_event_id=_nid,
        session_id_override=None,
        agent_name_override=None,
    )
    assert {e["session_id"] for e in evs} == {"sess-42"}
    assert evs[1]["event"]["step"]["content"] == [{"text": "multi"}]
    assert {"type": "action", "action_id": "c1"} in evs[2]["event"]["step"]["content"]

    st_evs: list[dict[str, Any]] = []
    emit_llm_span(
        sp=_sp("sp1"),
        eff_attrs={
            "gen_ai.response.id": "resp-real",
            "gen_ai.output.messages": [
                {"role": "assistant", "tool_calls": [{"name": "a"}]},
                {"role": "assistant", "tool_calls": [{"name": "b"}]},
            ],
        },
        t_state=TrajectoryState("t1", "s1", "ag"),
        events=st_evs,
        next_event_id=_nid,
    )
    step = st_evs[-1]["event"]["step"]
    assert len({a["action_id"] for a in step["actions"]}) == 2
    assert step["metrics"]["response_id"] == "resp-real"


def test_p1_21_22_binding_prompt_index_and_router_fifo() -> None:
    ts_cid = _sp(
        "ts2",
        name="execute_tool foo",
        attrs={"gen_ai.tool.name": "foo", "gen_ai.tool.call.id": "c2"},
    )
    ts_empty = _sp("", name="execute_tool bar", attrs={"gen_ai.tool.name": "bar"})
    out_msg = {
        "role": "assistant",
        "tool_calls": [{"name": "foo"}, {"id": "c2", "name": "foo"}, {"name": "bar"}],
    }
    h1_sp = _sp("h1", attrs={"gen_ai.output.messages": [out_msg]})
    h1 = Hop(h1_sp, [h1_sp], 0, resolve_hop([h1_sp]))
    decl, _, extra = declare_hop_actions(h1, [ts_cid, ts_empty], set())
    pairs = [(d.call_id, d.tool_span.span_id if d.tool_span else None) for d in decl]
    assert pairs == [(None, None), ("c2", "ts2"), (None, "")]
    assert extra == []
    assert bind_scope_tools([h1], [0], [ts_cid], {"h1": h1_sp}) == [[ts_cid]]

    h2_sp = _sp(
        "h2",
        start_ns=200,
        attrs={"gen_ai.input.messages": [{"role": "tool", "tool_call_id": "c1", "content": "r1"}]},
    )
    h3_sp = _sp(
        "h3",
        start_ns=300,
        attrs={"gen_ai.input.messages": [{"role": "tool", "tool_call_id": "c2", "content": "r2"}]},
    )
    idx = ScopePromptIndex(
        [h1, Hop(h2_sp, [], 0, resolve_hop([h2_sp])), Hop(h3_sp, [], 0, resolve_hop([h3_sp]))],
        [0, 1, 2],
    )
    got = responses_from_later_prompts_indexed(
        idx, 0, [DeclaredToolCall("c1", "c1", "a", {}), DeclaredToolCall("c2", "c2", "b", {})]
    )
    assert set(got) == {"c1", "c2"}

    rt_attrs = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "transfer_to_agent"}
    rt1 = _sp("t1", name="transfer_to_agent", start_ns=10, attrs=rt_attrs)
    rt2 = _sp("t2", name="transfer_to_agent", start_ns=15, attrs=rt_attrs)
    sc_list = [
        Scope(),
        Scope(sub_id="c1", invoke=_sp("c1", name="invoke_agent a", start_ns=30), parent=0),
        Scope(sub_id="c2", invoke=_sp("c2", name="invoke_agent b", start_ns=35), parent=0),
    ]
    pair_router_tools([rt1, rt2], {"t1": 0, "t2": 0}, set(), sc_list)
    assert sc_list[1].parent_tool is rt1 and sc_list[2].parent_tool is rt2


def test_p1_23_24_25_media_salvage_classify_and_metrics() -> None:
    uri = "data:image/png;base64," + "A" * (MAX_INLINE_MEDIA_CHARS + 100)
    big = build_media_content_part("image/png", uri=uri)
    assert "uri" not in big["source"] and big["source"]["digest"].startswith("urn:sha256:")

    t_sp = _sp("t", attrs={"gen_ai.tool.call.result": {}, "output.value": "real"})
    assert tool_span_result(t_sp) == "real"
    t_str_empty = _sp("t2", attrs={"gen_ai.tool.call.result": "{}", "output.value": "real2"})
    assert tool_span_result(t_str_empty) == "real2"
    assert attr_get({"k": None, "gcp.label.k": "v"}, "k") == "v"
    assert parse_json_lenient('{"a": "foo\\\\u12') == {"a": "foo\\u12"}
    assert extract_system_text("{}") is None and extract_system_text("N/A") is None
    assert normalize_genai_message({"role": "assistant", "tool_calls": "bad"}) is not None

    ev_sp = _sp("e", name="other", events=[{"name": "gen_ai.evaluation.result"}])
    ref_sp = _sp("r", name="other", attrs={"gen_ai.input.messages_ref": "gs://b/x"})
    assert classify_span(ev_sp) == SpanKind.OTHER
    assert classify_span(ref_sp) == SpanKind.LLM

    parts, _, trs, _ = parse_parts_with_thought_flag(
        [
            {"type": "reasoning", "reasoning": {"text": "deep"}},
            {
                "type": "tool_result",
                "toolCallId": "x1",
                "toolName": "fn",
                "content": "ok",
                "is_error": "false",
            },
        ]
    )
    assert parts[0]["reasoning"]["text"] == "deep"
    assert trs[0]["id"] == "x1" and trs[0]["errored"] is False

    usage = {"prompt_token_count": 10, "candidates_token_count": 20, "thoughts_token_count": 30}
    adk_m = extract_step_metrics(
        {"gcp.vertex.agent.llm_response": json.dumps({"usage_metadata": usage})},
        duration_ms=None,
        response_id=None,
    )
    assert adk_m is not None and adk_m["output_tokens"] == 50


def test_live_pipeline_harness_root_single_agent_header_and_empty_span_id() -> None:
    tid = "aa" * 16
    spans = [
        {
            "traceId": tid,
            "spanId": "",
            "name": "empty-id-root",
            "startTimeUnixNano": "500",
            "endTimeUnixNano": "600",
        },
        {
            "traceId": tid,
            "spanId": "0000000000000001",
            "name": "harness-root",
            "startTimeUnixNano": "1000",
            "endTimeUnixNano": "9000",
            "status": {"code": 1},
        },
        {
            "traceId": tid,
            "spanId": "0000000000000002",
            "parentSpanId": "0000000000000001",
            "name": "invoke_agent planner",
            "startTimeUnixNano": "2000",
            "endTimeUnixNano": "8000",
            "status": {"code": 2, "message": "planner failed"},
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "planner"),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000003",
            "parentSpanId": "0000000000000002",
            "name": "chat",
            "startTimeUnixNano": "3000",
            "endTimeUnixNano": "4000",
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_str("gen_ai.system_instructions", "Be crisp."),
                kv_str("gen_ai.input.messages", '[{"role":"user","content":"go"}]'),
                kv_str("gen_ai.output.messages", '[{"role":"assistant","content":"delegating"}]'),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000004",
            "parentSpanId": "0000000000000002",
            "name": "invoke_agent worker",
            "startTimeUnixNano": "5000",
            "endTimeUnixNano": "7000",
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "worker"),
            ],
        },
    ]
    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [kv_str("service.name", "svc-demo"), kv_str("os.type", "linux")]
                },
                "scopeSpans": [
                    {"scope": {"name": "demo.tracer", "version": "1.2.3"}, "spans": spans}
                ],
            }
        ]
    }
    events = translate_otlp_traces_to_atif_events(payload)
    headers = {
        e["trajectory_id"]: e["event"]["trajectory"]
        for e in events
        if "trajectory" in e.get("event", {})
    }
    bundles = translate_otlp_traces(payload)
    assert len(bundles) == 1 and len(bundles[0]["trajectories"]) == 2
    root_hdr = headers[tid]
    assert root_hdr["agent"]["name"] == "planner"
    assert root_hdr["agent"]["system_instructions"] == "Be crisp."
    assert root_hdr["status"] == "failed" and root_hdr["error"]["message"] == "planner failed"
    ext = root_hdr["extensions"]["io.opentelemetry"]
    assert ext["service_name"] == "svc-demo"
    assert ext["instrumentation_scope"] == {"name": "demo.tracer", "version": "1.2.3"}
    assert root_hdr["environments"][0]["os"] == "linux"

    sub_tid = f"{tid}:sub_0000000000000004"
    assert sub_tid in headers
    assert headers[sub_tid]["parent_trajectory_id"] == tid
    assert headers[sub_tid].get("parent_action_id")
    assert headers[sub_tid].get("parent_event_id")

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

"""Edge and boundary tests for OTLP staging, reconstruction, semconv, span tree, and runner."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from atif.adapters.otel import (
    extract_otel_log_records,
    extract_otel_span_records,
    reconstruct_otlp_requests_from_staged,
)
from atif.adapters.otel.graph.hop_grouping import collect_hops
from atif.adapters.otel.graph.scope import ScopeMap
from atif.adapters.otel.parse.classify import (
    explicit_agent_name,
    is_llm_span,
    is_tool_span,
)
from atif.adapters.otel.parse.metrics import extract_step_metrics
from atif.adapters.otel.parse.semconv import (
    extract_tool_definitions_from_attrs,
    is_span_error,
    map_otel_stop_reason,
    resolve_trajectory_model_meta,
    resolve_trajectory_tools_and_skills,
)
from atif.adapters.otel.parse.session import (
    clean_session_id,
    extract_explicit_session_id,
)
from atif.adapters.otel.parse.span_model import (
    OtelSpan,
    ParsedOtelLogRecord,
    TrajectoryState,
    flatten_logs,
    flatten_spans,
)
from atif.adapters.otel.reconstruct import translate_staged_otel_to_bundles
from atif.adapters.otel.trace_runner import translate_single_trace
from atif.adapters.otel.translator import OtlpAtifTranslator

from .helpers_otlp_pb import TRACE_ID, assert_all_events_valid, kv_str


def _make_span(**kw: Any) -> OtelSpan:
    defaults: dict[str, Any] = {
        "trace_id": TRACE_ID,
        "span_id": "s0",
        "parent_span_id": "",
        "name": "sp",
        "kind": 0,
        "start_ns": 10,
        "end_ns": 20,
        "start_ts": "2026-01-01T00:00:00Z",
        "end_ts": "2026-01-01T00:00:01Z",
        "resource_attrs": {},
        "scope_name": "",
        "scope_version": "",
        "attrs": {},
    }
    defaults.update(kw)
    return OtelSpan(**defaults)


def _make_log(**kw: Any) -> ParsedOtelLogRecord:
    defaults: dict[str, Any] = {
        "trace_id": TRACE_ID,
        "span_id": "s0",
        "time_ns": 10,
        "ts": "2026-01-01T00:00:00Z",
        "event_name": "gen_ai.choice",
        "body": {},
        "attrs": {},
        "resource_attrs": {},
        "scope_name": "",
    }
    defaults.update(kw)
    return ParsedOtelLogRecord(**defaults)


def test_staging_and_reconstruct_edge_cases() -> None:
    assert translate_staged_otel_to_bundles([], []) == []

    # Logs alone with unrecognized event_name emit 0 events -> empty bundles
    unrecognized_logs = extract_otel_log_records(
        {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"eventName": "custom.noop"}]}]}]}
    )
    assert translate_staged_otel_to_bundles([], unrecognized_logs) == []

    raw_traces: dict[str, Any] = {
        "resourceSpans": [
            "skip-res",
            {
                "scopeSpans": [
                    "skip-scope",
                    {
                        "spans": [
                            "skip-span",
                            {
                                "name": "no-id-span",
                                "kind": 3,
                                "status": {"code": "STATUS_CODE_UNSET"},
                            },
                            {
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000010",
                                "name": "custom-kind",
                                "kind": "SPAN_KIND_99",
                                "status": {"code": "99"},
                            },
                            {
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000011",
                                "name": "null-kind",
                                "kind": None,
                                "status": {"code": None},
                            },
                            {
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000012",
                                "name": "empty-kind",
                                "kind": "SPAN_KIND_",
                            },
                        ]
                    },
                ]
            },
        ]
    }
    span_rows = extract_otel_span_records(raw_traces)
    assert len(span_rows) == 4
    assert len(span_rows[0].trace_id) == 32
    assert len(span_rows[0].span_id) == 16
    assert span_rows[0].span_kind == "CLIENT"
    assert span_rows[1].status_code == "99"
    assert span_rows[2].span_kind is None
    assert span_rows[2].status_code is None
    assert span_rows[3].span_kind is None

    # Non-error/unrecognized/None status strings map cleanly to 0; logs backfill session_id
    replaced = [
        replace(span_rows[0], status_code="CUSTOM"),
        replace(span_rows[1], status_code="ERROR"),
        replace(span_rows[2], status_code=None),
    ]
    req_t, _ = reconstruct_otlp_requests_from_staged(replaced, [])
    assert req_t is not None
    assert req_t["resource_spans"][0]["scope_spans"][0]["spans"][0]["status"]["code"] == 0
    assert req_t["resource_spans"][1]["scope_spans"][0]["spans"][0]["status"]["code"] == 2
    assert req_t["resource_spans"][2]["scope_spans"][0]["spans"][0]["status"]["code"] == 0

    log_rows = extract_otel_log_records(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {"traceId": TRACE_ID, "eventName": "a"},
                                {
                                    "traceId": TRACE_ID,
                                    "eventName": "b",
                                    "attributes": [kv_str("session.id", "sid-backfill")],
                                },
                            ]
                        }
                    ]
                }
            ]
        }
    )
    assert [r.session_id for r in log_rows] == ["sid-backfill", "sid-backfill"]


def test_semconv_session_and_metrics_edges() -> None:
    assert is_span_error("error", {}) is True
    assert map_otel_stop_reason("failed") == "errored"

    raw_tools = [
        "bad-json",
        123,
        json.dumps(
            {"name": "dup", "description": "  ", "input_schema": json.dumps({"type": "object"})}
        ),
        {"name": "dup"},
        {"name": ""},
    ]
    defs = extract_tool_definitions_from_attrs({"gen_ai.tool.definitions": raw_tools})
    assert defs == [{"name": "dup", "input_schema": {"type": "object"}}]

    gov = _make_span(name="root", attrs={"skill.name": "debug_skill"})
    non_llm = _make_span(
        name="worker",
        attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.request.model": "m-fb"},
    )
    plain = _make_span(name="plain")
    _, skills = resolve_trajectory_tools_and_skills(gov, [plain])
    assert skills == [{"name": "debug_skill"}]
    assert resolve_trajectory_model_meta(_make_span(name="r"), [plain, non_llm]) == {"name": "m-fb"}

    assert clean_session_id(True) is None
    assert clean_session_id("none") is None
    assert clean_session_id("projects/p/locations/l/sessions/abc/") == "abc"
    assert clean_session_id("projects/p/sessions/") == "projects/p/sessions/"
    assert extract_explicit_session_id(None, {"session.id": "s1"}) == "s1"

    m1 = extract_step_metrics(
        {
            "gen_ai.usage.cache_read.input_tokens": 50,
            "gen_ai.usage.cache_creation.input_tokens": 10,
        },
        duration_ms=None,
        response_id=None,
    )
    assert m1 == {"input_tokens": 60, "cache_read_tokens": 50, "cache_write_tokens": 10}
    m2 = extract_step_metrics(
        {"gen_ai.usage.input_tokens": 5, "gen_ai.usage.cache_read.input_tokens": 20},
        duration_ms=None,
        response_id=None,
    )
    assert m2 is not None and m2["input_tokens"] == 25


def test_span_model_span_tree_and_trace_runner_edges() -> None:
    assert flatten_spans({"resourceSpans": "x"}) == []
    assert flatten_spans({"resource_spans": ["x", {"scope_spans": ["x", {"spans": ["x"]}]}]}) == []
    assert (
        flatten_logs({"resource_logs": ["x", {"scope_logs": ["x", {"log_records": ["x"]}]}]}) == []
    )

    assert (
        is_llm_span(_make_span(name="emb", attrs={"gen_ai.operation.name": "embeddings"})) is False
    )
    assert is_llm_span(_make_span(name="m", attrs={"llm.model_name": "m1"})) is True
    assert is_llm_span(_make_span(name="oi", attrs={"openinference.span.kind": "LLM"})) is True
    assert is_llm_span(_make_span(name="ev", events=[{"name": "gen_ai.choice"}])) is True
    assert is_tool_span(_make_span(name="tool:run")) is True
    assert is_tool_span(_make_span(name="other", attrs={"mcp.tool.name": "search"})) is True
    assert explicit_agent_name(_make_span(name="subagent:helper")) == "helper"
    assert explicit_agent_name(_make_span(name="")) is None

    # Cycle detection in ScopeMap and collect_hops
    s1 = _make_span(
        span_id="s1",
        parent_span_id="s2",
        name="wrap",
        attrs={"gen_ai.operation.name": "chat", "wrapper.only": "v"},
        events=[{"name": "ev1"}],
        logs=[_make_log()],
    )
    s2 = _make_span(
        span_id="s2", parent_span_id="s1", name="inner", attrs={"gen_ai.operation.name": "chat"}
    )
    scopes = ScopeMap.build([s1, s2], {"s1": s1, "s2": s2})
    hops = collect_hops([s1, s2], {"s1": s1, "s2": s2}, scopes)
    assert len(hops) == 1
    assert hops[0].content.eff_attrs["wrapper.only"] == "v"

    # Subagent spawned after parent LLM step without parent tool span hits parent_event_id branch
    parent_llm = _make_span(
        span_id="p1",
        name="chat",
        attrs={"gen_ai.operation.name": "chat", "input.value": "go", "output.value": "spawning"},
    )
    sub_span = _make_span(
        span_id="c1",
        parent_span_id="p1",
        start_ns=30,
        end_ns=40,
        start_ts="2026-01-01T00:00:02Z",
        end_ts="2026-01-01T00:00:03Z",
        name="invoke_agent child",
        attrs={"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "child"},
    )
    events: list[dict[str, Any]] = []
    cnt = 0

    def next_eid(pfx: str) -> str:
        nonlocal cnt
        cnt += 1
        return f"{pfx}-{cnt}"

    known2: dict[str, TrajectoryState] = {}
    translate_single_trace(
        trace_id=TRACE_ID,
        trace_spans=[parent_llm, sub_span],
        known_trajs=known2,
        events=events,
        next_event_id=next_eid,
        session_id_override=None,
        agent_name_override=None,
    )
    # Re-calling with same started root_state exercises idempotent root_start early return
    translate_single_trace(
        trace_id=TRACE_ID,
        trace_spans=[parent_llm],
        known_trajs=known2,
        events=events,
        next_event_id=next_eid,
        session_id_override=None,
        agent_name_override=None,
    )
    sub_starts = [
        e for e in events if e.get("event", {}).get("trajectory", {}).get("parent_trajectory_id")
    ]
    assert sub_starts and sub_starts[0]["event"]["trajectory"].get("parent_event_id")
    assert_all_events_valid(events)
    assert OtlpAtifTranslator().translate() == []

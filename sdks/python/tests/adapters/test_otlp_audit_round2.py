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

"""Regression tests for OTLP receiver round-2 audit fixes (wire, classify, parity, tools)."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters.otel import (
    OtlpLimitError,
    OtlpLimits,
    extract_otel_log_records,
    extract_otel_span_records,
    reconstruct_otlp_requests_from_staged,
)
from atif.adapters.otel.graph.mcp_lift import suppress_gateway_mcp_spans
from atif.adapters.otel.parse.classify import (
    SpanKind,
    classify_span,
    is_llm_span,
    is_tool_span,
)
from atif.adapters.otel.parse.messages import extract_llm_messages
from atif.adapters.otel.parse.semconv import extract_tool_definitions_from_attrs
from atif.adapters.otel.parse.span_model import OtelSpan
from atif.adapters.otel.translator import (
    translate_otlp_logs_to_atif_events,
    translate_otlp_traces_to_atif_events,
)
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.adapters.otel.wire.limits import MAX_CONTAINERS_PER_REQUEST, Budget
from atif.adapters.otel.wire.protobuf import (
    decode_pb_export_logs_request,
    decode_pb_export_trace_request,
)

from .helpers_otlp_pb import (
    PB,
    TRACE_ID,
    assert_all_events_valid,
    kv_json,
    kv_str,
    pb_len,
    pb_span,
    pb_str,
)


def _sp(span_id: str = "s1", **kw: Any) -> OtelSpan:
    defaults: dict[str, Any] = {
        "trace_id": TRACE_ID,
        "span_id": span_id,
        "parent_span_id": "",
        "name": "op",
        "kind": 1,
        "start_ns": 100,
        "end_ns": 200,
        "start_ts": "2026-01-01T00:00:00Z",
        "end_ts": "2026-01-01T00:00:01Z",
        "resource_attrs": {},
        "scope_name": "",
        "scope_version": "",
        "attrs": {},
    }
    defaults.update(kw)
    return OtelSpan(**defaults)


def test_empty_container_budgets_pb_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    budget_t = Budget()
    decode_pb_export_trace_request(b"\x0a\x00" * 3, budget_t)
    assert budget_t.containers == 3 and budget_t.values == 0
    budget_l = Budget()
    decode_pb_export_logs_request(pb_len(1, b"\x12\x00" * 4), budget_l)
    assert budget_l.containers == 5

    calls = 0
    orig = Budget.take_container

    def spy(self: Budget) -> None:
        nonlocal calls
        calls += 1
        orig(self)

    monkeypatch.setattr(Budget, "take_container", spy)
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_traces_payload(b"\x0a\x00" * 100_000, content_type=PB)
    assert calls == MAX_CONTAINERS_PER_REQUEST + 1

    calls = 0
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_logs_payload(b"\x0a\x00" * 100_000, content_type=PB)
    assert calls == MAX_CONTAINERS_PER_REQUEST + 1

    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_traces_payload(pb_len(1, b"\x12\x00" * 100_000), content_type=PB)
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_logs_payload(pb_len(1, b"\x12\x00" * 100_000), content_type=PB)

    json_many = {"resourceSpans": [{} for _ in range(MAX_CONTAINERS_PER_REQUEST + 1)]}
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_traces_payload(json_many)
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_logs_payload({"resourceLogs": [None] * 10}, limits=OtlpLimits(max_containers=5))

    exact = {"resourceSpans": [{"scopeSpans": [{}, {}]}]}  # 1 resource + 2 scopes = 3
    decode_otlp_traces_payload(exact, limits=OtlpLimits(max_containers=3))
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_traces_payload(exact, limits=OtlpLimits(max_containers=2))
    decode_otlp_traces_payload(
        pb_len(1, pb_len(2, b"") + pb_len(2, b"")),
        content_type=PB,
        limits=OtlpLimits(max_containers=3),
    )
    with pytest.raises(OtlpLimitError, match="containers"):
        decode_otlp_traces_payload(
            pb_len(1, pb_len(2, b"") + pb_len(2, b"")),
            content_type=PB,
            limits=OtlpLimits(max_containers=2),
        )


@pytest.mark.parametrize(
    ("name", "attrs", "expected"),
    [
        ("op", {"gen_ai.operation.name": "tool", "gen_ai.request.model": "m1"}, SpanKind.TOOL),
        (
            "op",
            {"gen_ai.operation.name": "await_approval", "gen_ai.request.model": "m1"},
            SpanKind.TOOL,
        ),
        ("op", {"gen_ai.operation.name": "chat", "gen_ai.tool.name": "search"}, SpanKind.LLM),
        ("call_llm", {}, SpanKind.LLM),
        ("chat", {}, SpanKind.LLM),
        ("chat gpt-5", {}, SpanKind.LLM),
        ("generate_content gemini-4-neon", {}, SpanKind.LLM),
        (
            "op",
            {"gen_ai.operation.name": "embeddings", "gen_ai.request.model": "m1"},
            SpanKind.OTHER,
        ),
        (
            "op",
            {
                "gen_ai.operation.name": "execute_tool",
                "a2a.method": "message/send",
                "gen_ai.agent.name": "remote",
            },
            SpanKind.AGENT,
        ),
        ("op", {"ai.operationId": "ai.toolcall", "gen_ai.request.model": "m1"}, SpanKind.TOOL),
        ("op", {"openinference.span.kind": "TOOL", "gen_ai.request.model": "m1"}, SpanKind.TOOL),
    ],
)
def test_span_classifiers_agree_and_mcp_lift_skips_chat_with_tool_name(
    name: str, attrs: dict[str, Any], expected: SpanKind
) -> None:
    sp = _sp(name=name, attrs=attrs)
    assert classify_span(sp) == expected
    assert is_llm_span(sp) is (expected == SpanKind.LLM)
    assert is_tool_span(sp) is (expected == SpanKind.TOOL)

    chat_parent = _sp(
        "p1", name="chat", attrs={"gen_ai.operation.name": "chat", "gen_ai.tool.name": "x"}
    )
    mcp_child = _sp(
        "c1", parent_span_id="p1", name="tools/call y", attrs={"mcp.server.name": "srv"}
    )
    suppressed, lifted = suppress_gateway_mcp_spans(
        [chat_parent, mcp_child], {"p1": [mcp_child]}, {"p1": "t", "c1": "t"}, "t"
    )
    assert suppressed == set() and lifted == {}


def test_scope_attributes_session_id_parity_and_trace_state() -> None:
    trace_payload = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "scope": {
                            "name": "my.scope",
                            "attributes": [kv_str("gen_ai.conversation.id", "sess-from-scope")],
                        },
                        "spans": [
                            {
                                "traceId": TRACE_ID,
                                "spanId": "11" * 8,
                                "traceState": "rojo=1,congo=t61rcWkgMzE",
                                "name": "chat",
                                "startTimeUnixNano": "100",
                                "endTimeUnixNano": "200",
                                "attributes": [kv_str("gen_ai.operation.name", "chat")],
                            }
                        ],
                    }
                ]
            }
        ]
    }
    direct_evs = translate_otlp_traces_to_atif_events(trace_payload)
    assert direct_evs[0]["session_id"] == "sess-from-scope"
    staged_spans = extract_otel_span_records(trace_payload)
    assert staged_spans[0].session_id == "sess-from-scope"
    rec_t, _ = reconstruct_otlp_requests_from_staged(staged_spans, [])
    assert rec_t is not None
    rec_sp = rec_t["resource_spans"][0]["scope_spans"][0]["spans"][0]
    assert "gen_ai.conversation.id" not in rec_sp["attributes"]
    assert rec_sp["trace_state"] == "rojo=1,congo=t61rcWkgMzE"

    pb_sp = pb_span(
        trace_id=bytes.fromhex(TRACE_ID),
        span_id=bytes.fromhex("22" * 8),
        name="op",
        start_ns=10,
        end_ns=20,
        attrs={},
    ) + pb_str(3, "vendor=abc")
    dec_pb = decode_otlp_traces_payload(pb_len(1, pb_len(2, pb_len(2, pb_sp))), content_type=PB)
    assert dec_pb["resource_spans"][0]["scope_spans"][0]["spans"][0]["trace_state"] == "vendor=abc"

    log_payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "scope": {
                            "name": "log.scope",
                            "attributes": [kv_str("session.id", "sess-log-scope")],
                        },
                        "logRecords": [
                            {
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.user.message",
                                "body": {"stringValue": "hello"},
                            }
                        ],
                    }
                ]
            }
        ]
    }
    direct_log_evs = translate_otlp_logs_to_atif_events(log_payload)
    assert {e["session_id"] for e in direct_log_evs} == {"sess-log-scope"}
    staged_logs = extract_otel_log_records(log_payload)
    assert staged_logs[0].session_id == "sess-log-scope"
    _, rec_l = reconstruct_otlp_requests_from_staged([], staged_logs)
    assert rec_l is not None
    assert (
        "gen_ai.conversation.id"
        not in rec_l["resource_logs"][0]["scope_logs"][0]["log_records"][0]["attributes"]
    )
    assert rec_l["resource_logs"][0]["scope_logs"][0]["scope"]["attributes"] == {
        "session.id": "sess-log-scope"
    }


def test_tool_definitions_recover_jsonl_and_truncated_json() -> None:
    jsonl = '{"name":"alpha","description":"first"}\n{"name":"beta","description":"second"}\n'
    assert [
        t["name"] for t in extract_tool_definitions_from_attrs({"gen_ai.tool.definitions": jsonl})
    ] == [
        "alpha",
        "beta",
    ]
    trunc = '[{"name":"one","description":"ok"},{"name":"two","description":"cut off'
    got = extract_tool_definitions_from_attrs({"gen_ai.tool.definitions": trunc})
    assert got == [{"name": "one", "description": "ok"}, {"name": "two", "description": "cut off"}]
    got_items = extract_tool_definitions_from_attrs(
        {"gen_ai.tool.definitions": ['{"name":"item1","description":"trun']}
    )
    assert got_items == [{"name": "item1", "description": "trun"}]


def test_standalone_details_log_and_extract_llm_messages_respect_scope_name() -> None:
    out_msgs = [
        {
            "role": "assistant",
            "parts": [
                {"type": "text", "text": "Let me check that file."},
                {"type": "tool_call", "id": "c1", "name": "read_file", "arguments": {"path": "x"}},
            ],
        }
    ]
    attrs = {"gen_ai.output.messages": out_msgs}
    _, _, non_adk_out = extract_llm_messages(
        attrs, scope_name="opentelemetry.instrumentation.openai"
    )
    _, _, adk_out = extract_llm_messages(attrs, scope_name="google.adk")
    assert non_adk_out[0]["parts"] == [{"text": "Let me check that file."}]
    assert adk_out[0]["parts"] == [
        {"type": "reasoning", "reasoning": {"text": "Let me check that file."}}
    ]

    def _details_log(scope_name: str) -> list[dict[str, Any]]:
        payload = {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "scope": {"name": scope_name},
                            "logRecords": [
                                {
                                    "traceId": TRACE_ID,
                                    "timeUnixNano": "100",
                                    "eventName": "gen_ai.client.inference.operation.details",
                                    "attributes": [kv_json("gen_ai.output.messages", out_msgs)],
                                }
                            ],
                        }
                    ]
                }
            ]
        }
        evs = translate_otlp_logs_to_atif_events(payload)
        assert_all_events_valid(evs)
        ag_ev = next(e for e in evs if e["event"].get("step", {}).get("source") == "agent")
        return ag_ev["event"]["step"]["content"]

    oai_content = _details_log("opentelemetry.instrumentation.openai")
    adk_content = _details_log("google.adk")
    assert oai_content[0] == {"text": "Let me check that file."}
    assert all(p.get("type") != "reasoning" for p in oai_content)
    assert adk_content[0] == {
        "type": "reasoning",
        "reasoning": {"text": "Let me check that file."},
    }

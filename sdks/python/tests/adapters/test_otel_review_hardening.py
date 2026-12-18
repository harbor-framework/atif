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

"""Regression tests covering all PR #27 OTel adapter review findings."""

from __future__ import annotations

import builtins
import io
import json
import math
from pathlib import Path
from typing import Any

import pytest

import atif
from atif.adapters import detect_adapter
from atif.adapters.otel import OtlpBuffer
from atif.adapters.otel.buffer import looks_like_otel, translate_otel_to_atif_events
from atif.adapters.otel.emit.emit_hop_actions import emit_system_if_changed
from atif.adapters.otel.emit.emit_logs import _apply_native_overrides, _try_native_atif_log
from atif.adapters.otel.graph.hop import Hop, HopContent
from atif.adapters.otel.graph.hop_grouping import collect_tool_spans
from atif.adapters.otel.graph.mcp_lift import suppress_gateway_mcp_spans
from atif.adapters.otel.graph.prompt_index import (
    ScopePromptIndex,
    responses_from_later_prompts_indexed,
)
from atif.adapters.otel.graph.tool_binding import DeclaredToolCall
from atif.adapters.otel.parse.approval import extract_span_approval
from atif.adapters.otel.parse.compaction import extract_compaction_info
from atif.adapters.otel.parse.error_codes import extract_log_error_message
from atif.adapters.otel.parse.errors import should_clear_cancelled_error
from atif.adapters.otel.parse.flavors import parse_indexed_messages
from atif.adapters.otel.parse.messages import extract_llm_messages, message_fingerprint
from atif.adapters.otel.parse.metrics import extract_step_metrics
from atif.adapters.otel.parse.msg_norm import normalize_genai_message, normalize_message_list
from atif.adapters.otel.parse.parts import parse_parts_with_thought_flag, parse_tool_args
from atif.adapters.otel.parse.reasoning import MAX_INLINE_MEDIA_CHARS, build_media_content_part
from atif.adapters.otel.parse.salvage import parse_json_lenient
from atif.adapters.otel.parse.semconv import (
    build_trajectory_status_fields,
    extract_model_meta_from_attrs,
    resolve_trajectory_model_meta,
)
from atif.adapters.otel.parse.span_model import (
    OtelSpan,
    ParsedOtelLogRecord,
    TrajectoryState,
    flatten_logs,
    flatten_spans,
)
from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    translate_otlp_logs_to_atif_events,
    translate_otlp_traces,
    translate_otlp_traces_to_atif_events,
)
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.v2 import AtifEventsDocument

from .helpers_otel_flavors import wrap_spans
from .helpers_otlp_pb import (
    PB,
    TRACE_ID,
    assert_all_events_valid,
    kv_json,
    kv_str,
    pb_attrs,
    pb_fixed64_u64,
    pb_len,
    pb_span,
    pb_str,
    pb_tag,
    pb_trace_request,
    pb_varint,
)

_T0 = 1_735_689_600_000_000_000  # 2025-01-01T00:00:00Z


def _validate_events_strict(events: list[dict[str, Any]]) -> None:
    assert events
    assert_all_events_valid(events)
    meta_line = json.dumps(
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}}
    )
    jsonl_bytes = "\n".join([meta_line, *(json.dumps(e, allow_nan=False) for e in events)]).encode(
        "utf-8"
    )
    findings = atif.validate(io.BytesIO(jsonl_bytes), format="v2_events")
    errs = [f for f in findings if f.severity.value == "error"]
    assert not errs, f"Validation errors: {errs}"
    doc = atif.load(io.BytesIO(jsonl_bytes))
    assert isinstance(doc, AtifEventsDocument)
    consolidated = atif.consolidate(doc)
    cons_buf = io.StringIO()
    atif.dump(consolidated, cons_buf)
    cons_findings = atif.validate(
        io.BytesIO(cons_buf.getvalue().encode("utf-8")), format="v2_trajectories"
    )
    cons_errs = [f for f in cons_findings if f.severity.value == "error"]
    assert not cons_errs, f"Consolidated validation errors: {cons_errs}"


def _pb_logs_req(
    *,
    trace_id: bytes,
    span_id: bytes = b"",
    time_ns: int = _T0,
    event_name: str = "gen_ai.user.message",
    body_text: str = "hello from pb log",
    attrs: dict[str, Any] | None = None,
) -> bytes:
    rec = bytearray()
    rec += pb_fixed64_u64(1, time_ns)
    rec += pb_tag(2, 0) + pb_varint(9)  # SEVERITY_NUMBER_INFO
    rec += pb_len(5, pb_str(1, body_text))
    if attrs:
        rec += pb_attrs(attrs, 6)
    rec += pb_len(9, trace_id)
    if span_id:
        rec += pb_len(10, span_id)
    rec += pb_str(12, event_name)
    scope_logs = pb_len(2, bytes(rec))
    return pb_len(1, pb_len(2, scope_logs))


def _span_obj(
    span_id: str,
    *,
    parent: str = "",
    name: str = "chat",
    start_ns: int = _T0,
    end_ns: int = _T0 + 1_000_000_000,
    attrs: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    logs: list[ParsedOtelLogRecord] | None = None,
    status_code: Any = 0,
    status_message: str = "",
    has_end_time: bool = True,
) -> OtelSpan:
    return OtelSpan(
        trace_id=TRACE_ID,
        span_id=span_id,
        parent_span_id=parent,
        name=name,
        kind=1,
        start_ns=start_ns,
        end_ns=end_ns,
        start_ts="2025-01-01T00:00:00Z",
        end_ts="2025-01-01T00:00:01Z",
        resource_attrs={},
        scope_name="test.scope",
        scope_version="",
        attrs=dict(attrs or {}),
        events=list(events or []),
        status_code=status_code,
        status_message=status_message,
        has_end_time=has_end_time,
        logs=list(logs or []),
    )


def test_pb_logs_routing_and_looks_like_otel(tmp_path: Path) -> None:
    pb_logs = _pb_logs_req(
        trace_id=bytes.fromhex(TRACE_ID),
        event_name="gen_ai.user.message",
        body_text="hello protobuf log",
    )
    buf = OtlpBuffer()
    buf.add(pb_logs, content_type=PB)
    events = buf.to_events()
    _validate_events_strict(events)
    assert any(
        e.get("event", {}).get("step", {}).get("source") == "user"
        and e["event"]["step"]["content"] == [{"text": "hello protobuf log"}]
        for e in events
    )
    direct = translate_otel_to_atif_events(pb_logs)
    _validate_events_strict(direct)

    pb_trace = pb_trace_request(
        [
            pb_span(
                trace_id=bytes.fromhex(TRACE_ID),
                span_id=bytes.fromhex("0000000000000001"),
                name="chat",
                start_ns=_T0,
                end_ns=_T0 + 1_000_000,
                attrs={"gen_ai.operation.name": "chat"},
            )
        ]
    )
    assert looks_like_otel(pb_logs) is True
    assert looks_like_otel(pb_trace) is True
    assert looks_like_otel(b"\xff\xfe\xfd\x00not-otlp") is False
    assert looks_like_otel({"resourceSpans": []}) is True
    assert looks_like_otel([{"resourceLogs": []}]) is True
    assert looks_like_otel({"unrelated": True}) is False

    # Pretty-printed OTLP JSON > 32 KiB: truncated prefix still auto-detects as OTel.
    big_doc = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": TRACE_ID,
                                "spanId": f"{i:016x}",
                                "name": "chat",
                                "startTimeUnixNano": str(_T0 + i),
                                "endTimeUnixNano": str(_T0 + i + 1000),
                                "attributes": [kv_str("payload", "x" * 200)],
                            }
                            for i in range(250)
                        ]
                    }
                ]
            }
        ]
    }
    pretty = json.dumps(big_doc, indent=2)
    assert len(pretty) > 40_000
    assert looks_like_otel(pretty[:32_768]) is True
    p = tmp_path / "pretty_otlp.json"
    p.write_text(pretty, encoding="utf-8")
    assert detect_adapter(p) == "otel"


def test_utf8_bom_in_wire_decoders() -> None:
    trace_json = json.dumps({"resourceSpans": []})
    log_json = json.dumps({"resourceLogs": []})
    for ct in (None, "application/json"):
        assert decode_otlp_traces_payload(b"\xef\xbb\xbf" + trace_json.encode(), content_type=ct)
        assert decode_otlp_logs_payload(b"\xef\xbb\xbf" + log_json.encode(), content_type=ct)
    assert decode_otlp_traces_payload("\ufeff" + trace_json)
    assert decode_otlp_logs_payload("\ufeff" + log_json)


def test_orphan_action_name_backfill_on_direct_entry_points() -> None:
    logs_payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(_T0),
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000001",
                                "eventName": "gen_ai.tool.message",
                                "body": {"stringValue": "tool output"},
                                "attributes": [kv_str("id", "orphan_call_1")],
                            }
                        ]
                    }
                ]
            }
        ]
    }
    events = translate_otlp_logs_to_atif_events(logs_payload)
    _validate_events_strict(events)
    act_evs = [e["event"]["action"] for e in events if "action" in e.get("event", {})]
    assert len(act_evs) == 1 and act_evs[0]["name"] == "tool"


def test_truncated_surrogates_and_non_finite_floats() -> None:
    # Truncated UTF-16 surrogate pair must not decode into a lone surrogate.
    repaired = parse_json_lenient('{"text": "emoji \\ud83d\\ud')
    assert repaired == {"text": "emoji "}
    json.dumps(repaired, allow_nan=False).encode("utf-8")

    # Lone surrogates in message_fingerprint, media stripping, and system step hashing don't crash.
    fp = message_fingerprint({"role": "user", "parts": [{"text": "bad \ud83d surrogate"}]})
    assert len(fp) == 64
    big_surr = "data:text/plain," + ("\ud83d" * (MAX_INLINE_MEDIA_CHARS + 10))
    media = build_media_content_part("text/plain", uri=big_surr)
    assert media["source"]["digest"].startswith("urn:sha256:")
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    hop = Hop(
        primary=_span_obj("s1"),
        group=[],
        scope=0,
        content=HopContent(system_text="sys \ud83d text"),
    )
    emit_system_if_changed(
        trace_id=TRACE_ID,
        hop=hop,
        t_state=TrajectoryState(trajectory_id=TRACE_ID, session_id="s", agent_name="a"),
        next_event_id=lambda p: f"{p}-1",
        out_events=out_events,
    )
    assert len(out_events) == 1

    # Non-finite floats in tool args, model params, and data parts are stripped/rejected.
    assert parse_tool_args('{"x": NaN, "y": Infinity}') == {"raw": '{"x": NaN, "y": Infinity}'}
    assert parse_tool_args({"ok": 1, "bad": float("nan")}) == {"ok": 1}
    meta = extract_model_meta_from_attrs(
        {
            "gen_ai.request.model": "gpt-5",
            "gen_ai.request.temperature": float("nan"),
            "gen_ai.request.top_p": float("inf"),
            "gen_ai.request.max_tokens": 256,
        }
    )
    assert meta is not None
    assert meta["parameters"] == {"max_tokens": 256}
    parts, _, _, _ = parse_parts_with_thought_flag(
        [{"type": "custom", "score": float("inf"), "ok": 1.5}]
    )
    assert parts == [{"data": {"type": "custom", "ok": 1.5}}]
    assert all(math.isfinite(v) for v in parts[0]["data"].values() if isinstance(v, float))


def test_compaction_info_bounds_and_negative_step_id() -> None:
    sp_bad = _span_obj(
        "c1",
        name="compact_events",
        attrs={
            "gen_ai.compaction.trigger": "threshold",
            "gen_ai.compaction.step_id_start": "-1",
            "gen_ai.compaction.step_id_end": 0,
            "gen_ai.compaction.tokens_before": (1 << 63),
            "gen_ai.compaction.tokens_after": -5,
        },
    )
    info_bad = extract_compaction_info(sp_bad, trajectory_id=TRACE_ID)
    assert info_bad == {"trigger": "threshold"}

    sp_hi = _span_obj(
        "c2",
        name="compact_events",
        attrs={
            "gen_ai.compaction.step_id_start": 1 << 31,
            "gen_ai.compaction.step_id_end": (1 << 31) - 1,
            "gen_ai.compaction.tokens_before": (1 << 63) - 1,
            "gen_ai.compaction.tokens_after": 0,
        },
    )
    info_hi = extract_compaction_info(sp_hi, trajectory_id=TRACE_ID)
    assert info_hi == {
        "step_id_end": (1 << 31) - 1,
        "tokens_before": (1 << 63) - 1,
        "tokens_after": 0,
    }

    sp_ev = _span_obj(
        "c3",
        name="compact_events",
        attrs={"gen_ai.compaction.step_id_start": "ev-start-1"},
    )
    assert extract_compaction_info(sp_ev, trajectory_id=TRACE_ID) == {
        "event_id_start": "ev-start-1"
    }


def test_approval_decision_time_normalization() -> None:
    base = {
        "gen_ai.tool.approval.decision": "approved",
        "gen_ai.tool.approval.authority": "user",
    }
    sp_space = _span_obj(
        "a1", attrs={**base, "gen_ai.tool.approval.decision_time": "2026-01-01 12:00:00Z"}
    )
    assert extract_span_approval(sp_space) == {
        "decision": "approved",
        "authority": "user",
        "decision_time": "2026-01-01T12:00:00Z",
    }

    sp_epoch = _span_obj("a2", attrs={**base, "gen_ai.tool.approval.decision_time": 1735689600})
    assert extract_span_approval(sp_epoch) == {
        "decision": "approved",
        "authority": "user",
        "decision_time": "2025-01-01T00:00:00Z",
    }

    sp_garbage = _span_obj("a3", attrs={**base, "gen_ai.tool.approval.decision_time": "not-a-ts"})
    assert extract_span_approval(sp_garbage) == {
        "decision": "approved",
        "authority": "user",
        "decision_time": "2025-01-01T00:00:01Z",
    }


def test_media_digest_validation_and_parts_media_inference() -> None:
    hex64 = "A" * 64
    p_norm = build_media_content_part("image/png", uri="https://x/a.png", digest=f"sha256:{hex64}")
    assert p_norm["source"]["digest"] == f"urn:sha256:{hex64.lower()}"

    # Invalid digest is dropped so >64 KiB strip recomputes a valid SHA-256 URN.
    big_b64 = "iVBORw0KGgo" + "A" * (MAX_INLINE_MEDIA_CHARS + 100)
    p_strip = build_media_content_part("image/png", data=big_b64, digest="bad-digest")
    assert p_strip["source"]["digest"].startswith("urn:sha256:")
    assert len(p_strip["source"]["digest"]) == len("urn:sha256:") + 64

    parts, _, _, _ = parse_parts_with_thought_flag(
        [
            {"type": "image_url", "image_url": {"url": "https://example.com/pic"}},
            {"type": "audio", "url": "https://example.com/clip"},
            {"type": "video", "uri": "https://example.com/vid"},
            {"type": "image", "data": "data:image/png;base64,iVBORw0KGgo="},
        ]
    )
    assert parts[0] == {
        "type": "image",
        "source": {"media_type": "image/png", "uri": "https://example.com/pic"},
    }
    assert parts[1] == {
        "type": "audio",
        "source": {"media_type": "audio/mpeg", "uri": "https://example.com/clip"},
    }
    assert parts[2] == {
        "type": "video",
        "source": {"media_type": "video/mp4", "uri": "https://example.com/vid"},
    }
    assert parts[3] == {
        "type": "image",
        "source": {"media_type": "image/png", "uri": "data:image/png;base64,iVBORw0KGgo="},
    }


def test_tool_role_list_content_openinference_and_non_message_mapping() -> None:
    m_list = normalize_genai_message(
        {
            "role": "tool",
            "tool_call_id": "call_99",
            "name": "read_file",
            "content": [{"type": "text", "text": "file body"}],
        }
    )
    assert m_list is not None
    assert m_list["tool_responses"] == [
        {"id": "call_99", "name": "read_file", "response": "file body", "errored": False}
    ]

    m_parts = normalize_genai_message(
        {
            "role": "tool",
            "tool_call_id": "call_100",
            "name": "read_file",
            "parts": [{"type": "text", "text": "part body"}],
        }
    )
    assert m_parts is not None
    assert m_parts["tool_responses"] == [
        {"id": "call_100", "name": "read_file", "response": "part body", "errored": False}
    ]

    oi_msgs = parse_indexed_messages(
        {
            "llm.input_messages.0.message.role": "tool",
            "llm.input_messages.0.message.tool_call_id": "call_oi",
            "llm.input_messages.0.message.name": "lookup",
            "llm.input_messages.0.message.contents.0.message_content.text": "oi result",
        },
        "llm.input_messages",
        default_role="user",
        strip_message=True,
    )
    assert len(oi_msgs) == 1
    assert oi_msgs[0]["tool_responses"] == [
        {"id": "call_oi", "name": "lookup", "response": "oi result", "errored": False}
    ]

    # Arbitrary non-message mapping must not shadow lower-priority output sources.
    assert normalize_message_list({"usage_metadata": {"prompt_token_count": 10}}) == []
    _, _, outputs = extract_llm_messages(
        {
            "gcp.vertex.agent.llm_response": json.dumps(
                {"usage_metadata": {"prompt_token_count": 10}}
            ),
            "output.value": "actual answer",
        }
    )
    assert outputs and outputs[0]["parts"] == [{"text": "actual answer"}]


def test_vercel_ai_hyphenated_tool_parts_and_output_field() -> None:
    _, tcs, trs, _ = parse_parts_with_thought_flag(
        [
            {"type": "tool-call", "toolCallId": "vc1", "toolName": "calc", "input": {"x": 2}},
            {"type": "tool-result", "toolCallId": "vc1", "toolName": "calc", "output": {"y": 4}},
        ]
    )
    assert tcs == [{"id": "vc1", "name": "calc", "arguments": {"x": 2}}]
    assert trs == [{"id": "vc1", "name": "calc", "response": {"y": 4}, "errored": False}]


def test_mcp_lift_skips_merged_wrapper_cycles_and_llm_boundaries() -> None:
    # 1. ADK merged wrapper must not suppress child MCP tool.
    merged = _span_obj(
        "m1",
        name="execute_tool (merged tools)",
        attrs={"gen_ai.operation.name": "execute_tool"},
    )
    child_mcp = _span_obj(
        "m2",
        parent="m1",
        name="execute_tool fetch",
        attrs={"gen_ai.operation.name": "execute_tool", "mcp.server.name": "docs"},
    )
    sup, _ = suppress_gateway_mcp_spans(
        [merged, child_mcp],
        {"m1": [child_mcp]},
        {"m1": TRACE_ID, "m2": TRACE_ID},
        TRACE_ID,
    )
    assert "m2" not in sup

    # 2. Self-parenting MCP tool must not suppress itself.
    self_loop = _span_obj(
        "s1",
        parent="s1",
        name="execute_tool ping",
        attrs={"gen_ai.operation.name": "execute_tool", "mcp.server.name": "srv"},
    )
    sup_loop, _ = suppress_gateway_mcp_spans(
        [self_loop], {"s1": [self_loop]}, {"s1": TRACE_ID}, TRACE_ID
    )
    assert "s1" not in sup_loop

    # 3. Non-MCP outer tool enclosing an LLM span that calls an inner MCP tool.
    outer_tool = _span_obj(
        "t1",
        name="execute_tool delegate",
        attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "delegate"},
    )
    inner_llm = _span_obj("l1", parent="t1", name="chat", attrs={"gen_ai.operation.name": "chat"})
    inner_mcp = _span_obj(
        "t2",
        parent="l1",
        name="execute_tool search",
        attrs={"gen_ai.operation.name": "execute_tool", "mcp.server.name": "search-srv"},
    )
    sup_llm, lifted_llm = suppress_gateway_mcp_spans(
        [outer_tool, inner_llm, inner_mcp],
        {"t1": [inner_llm], "l1": [inner_mcp]},
        {"t1": TRACE_ID, "l1": TRACE_ID, "t2": TRACE_ID},
        TRACE_ID,
    )
    assert "t2" not in sup_llm and "t1" not in lifted_llm


def test_native_atif_log_validation_both_modes_and_r9_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _mk_rec(body_obj: dict[str, Any]) -> ParsedOtelLogRecord:
        return ParsedOtelLogRecord(
            trace_id=TRACE_ID,
            span_id="",
            time_ns=_T0,
            ts="2025-01-01T00:00:00Z",
            event_name="atif.event",
            body=json.dumps(body_obj),
            attrs={},
            resource_attrs={},
            scope_name="test",
        )

    invalid_records = [
        # Empty event_id
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "",
                "timestamp": "2025-01-01T00:00:00Z",
                "step": {"source": "user"},
            },
        },
        # Non-RFC-3339 timestamp
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2025-01-01 00:00:00",
                "step": {"source": "user"},
            },
        },
        # Dual payload (step + action)
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2025-01-01T00:00:00Z",
                "step": {"source": "agent"},
                "action": {"action_id": "a1"},
            },
        },
        # Session event with trajectory_id=""
        {
            "type": "event",
            "session_id": "s1",
            "trajectory_id": "",
            "event": {
                "event_id": "e1",
                "timestamp": "2025-01-01T00:00:00Z",
                "session": {"title": "x"},
            },
        },
        # Empty step / action payloads
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {"event_id": "e1", "timestamp": "2025-01-01T00:00:00Z", "step": {}},
        },
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {"event_id": "e1", "timestamp": "2025-01-01T00:00:00Z", "action": {}},
        },
        # Invalid branch + action pairing
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2025-01-01T00:00:00Z",
                "branch": {"after_event_id": "e0"},
                "action": {"action_id": "a1"},
            },
        },
        # Self-parenting trajectory (lineage-cycle)
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2025-01-01T00:00:00Z",
                "trajectory": {"parent_trajectory_id": "t1"},
            },
        },
    ]

    # Check with Pydantic installed
    for bad in invalid_records:
        assert _try_native_atif_log(_mk_rec(bad), "atif.event") is None, f"Should reject {bad}"

    # Check with Pydantic import blocked (zero-dep path)
    real_import = builtins.__import__

    def _no_pydantic(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pydantic" or name.startswith("pydantic.") or name == "atif.v2":
            raise ImportError("blocked for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pydantic)
    for bad in invalid_records:
        assert _try_native_atif_log(_mk_rec(bad), "atif.event") is None, (
            f"Zero-dep path should reject {bad}"
        )
    monkeypatch.setattr(builtins, "__import__", real_import)

    # Finding #13: R9 late-metrics/stop_reason patches must not get agent_name injected.
    r9_patch = {
        "type": "event",
        "session_id": "s1",
        "trajectory_id": "t1",
        "event": {
            "event_id": "e-r9",
            "timestamp": "2025-01-01T00:00:02Z",
            "step": {"source": "agent", "metrics": {"input_tokens": 5}, "stop_reason": "completed"},
        },
    }
    overridden = _apply_native_overrides(r9_patch, None, "custom-agent")
    assert "agent_name" not in overridden["event"]["step"]

    empty_patch = {
        "type": "event",
        "session_id": "s1",
        "trajectory_id": "t1",
        "event": {
            "event_id": "e-empty",
            "timestamp": "2025-01-01T00:00:02Z",
            "step": {"source": "agent"},
        },
    }
    assert (
        "agent_name"
        not in _apply_native_overrides(empty_patch, None, "custom-agent")["event"]["step"]
    )

    content_step = {
        "type": "event",
        "session_id": "s1",
        "trajectory_id": "t1",
        "event": {
            "event_id": "e-full",
            "timestamp": "2025-01-01T00:00:01Z",
            "step": {"source": "agent", "content": [{"text": "hello"}]},
        },
    }
    assert (
        _apply_native_overrides(content_step, None, "custom-agent")["event"]["step"]["agent_name"]
        == "custom-agent"
    )


def test_shared_used_action_ids_across_spans_and_standalone_logs() -> None:
    # Tool-only trace declares call_id="c1" via emit_scope_fallback; standalone assistant log
    # in the same trace_id reuses call_id="c1" -> must allocate distinct action_id.
    traces = wrap_spans(
        [
            {
                "traceId": TRACE_ID,
                "spanId": "0000000000000001",
                "name": "execute_tool run",
                "startTimeUnixNano": str(_T0),
                "endTimeUnixNano": str(_T0 + 1_000_000),
                "attributes": [
                    kv_str("gen_ai.operation.name", "execute_tool"),
                    kv_str("gen_ai.tool.name", "run"),
                    kv_str("gen_ai.tool.call.id", "c1"),
                    kv_str("gen_ai.tool.call.result", "ok"),
                ],
            }
        ]
    )
    logs = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(_T0 + 2_000_000),
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.assistant.message",
                                "body": {
                                    "stringValue": json.dumps(
                                        {
                                            "role": "assistant",
                                            "tool_calls": [
                                                {
                                                    "id": "c1",
                                                    "function": {"name": "run", "arguments": "{}"},
                                                }
                                            ],
                                        }
                                    )
                                },
                            }
                        ]
                    }
                ]
            }
        ]
    }
    events = OtlpAtifTranslator().translate(
        traces=decode_otlp_traces_payload(traces),
        logs=decode_otlp_logs_payload(logs),
    )
    _validate_events_strict(events)


def test_standalone_echoed_tool_dedup_and_inline_system_messages() -> None:
    call_msg = {
        "role": "assistant",
        "tool_calls": [{"id": "c1", "function": {"name": "search", "arguments": '{"q":"a"}'}}],
    }
    tool_msg = {"role": "tool", "tool_call_id": "c1", "name": "search", "content": "result-1"}
    logs = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(_T0),
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.client.inference.operation.details",
                                "attributes": [
                                    kv_json(
                                        "gen_ai.input.messages",
                                        [
                                            {"role": "system", "content": "Be brief."},
                                            {"role": "user", "content": "Find A"},
                                        ],
                                    ),
                                    kv_json("gen_ai.output.messages", [call_msg]),
                                ],
                            },
                            {
                                "timeUnixNano": str(_T0 + 1_000_000_000),
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.client.inference.operation.details",
                                "attributes": [
                                    kv_json(
                                        "gen_ai.input.messages",
                                        [
                                            {"role": "system", "content": "Be brief."},
                                            {"role": "user", "content": "Find A"},
                                            call_msg,
                                            tool_msg,
                                        ],
                                    ),
                                    kv_json(
                                        "gen_ai.output.messages",
                                        [{"role": "assistant", "content": "Checking more."}],
                                    ),
                                ],
                            },
                            {
                                "timeUnixNano": str(_T0 + 5_000_000_000),
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.client.inference.operation.details",
                                "attributes": [
                                    kv_json(
                                        "gen_ai.input.messages",
                                        [
                                            {"role": "system", "content": "Be brief."},
                                            {"role": "user", "content": "Find A"},
                                            call_msg,
                                            tool_msg,
                                            {"role": "assistant", "content": "Checking more."},
                                            {"role": "user", "content": "Done?"},
                                        ],
                                    ),
                                    kv_json(
                                        "gen_ai.output.messages",
                                        [{"role": "assistant", "content": "Yes!"}],
                                    ),
                                ],
                            },
                        ]
                    }
                ]
            }
        ]
    }
    events = translate_otlp_logs_to_atif_events(logs)
    _validate_events_strict(events)
    sys_steps = [e for e in events if e.get("event", {}).get("step", {}).get("source") == "system"]
    assert len(sys_steps) == 1
    assert sys_steps[0]["event"]["step"]["content"] == [{"text": "Be brief."}]
    act_completions = [
        e["event"]["action"]
        for e in events
        if e.get("event", {}).get("action", {}).get("action_id") == "c1"
    ]
    assert len(act_completions) == 1
    assert act_completions[0]["end_time"] == "2025-01-01T00:00:01Z"


def test_unwrapped_subagent_parent_event_id_tracks_spawning_hop() -> None:
    spans = [
        {
            "traceId": TRACE_ID,
            "spanId": "0000000000000001",
            "name": "invoke_agent root",
            "startTimeUnixNano": str(_T0),
            "endTimeUnixNano": str(_T0 + 10_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "root"),
            ],
        },
        {
            "traceId": TRACE_ID,
            "spanId": "0000000000000002",
            "parentSpanId": "0000000000000001",
            "name": "chat",
            "startTimeUnixNano": str(_T0 + 1_000_000_000),
            "endTimeUnixNano": str(_T0 + 2_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_json("gen_ai.input.messages", [{"role": "user", "content": "start"}]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "delegating"}]),
            ],
        },
        {
            "traceId": TRACE_ID,
            "spanId": "0000000000000003",
            "parentSpanId": "0000000000000001",
            "name": "invoke_agent worker",
            "startTimeUnixNano": str(_T0 + 3_000_000_000),
            "endTimeUnixNano": str(_T0 + 5_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "worker"),
            ],
        },
        {
            "traceId": TRACE_ID,
            "spanId": "0000000000000004",
            "parentSpanId": "0000000000000003",
            "name": "chat",
            "startTimeUnixNano": str(_T0 + 3_500_000_000),
            "endTimeUnixNano": str(_T0 + 4_500_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_json("gen_ai.input.messages", [{"role": "user", "content": "subtask"}]),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "subdone"}]),
            ],
        },
        {
            "traceId": TRACE_ID,
            "spanId": "0000000000000005",
            "parentSpanId": "0000000000000001",
            "name": "chat",
            "startTimeUnixNano": str(_T0 + 6_000_000_000),
            "endTimeUnixNano": str(_T0 + 8_000_000_000),
            "attributes": [
                kv_str("gen_ai.operation.name", "chat"),
                kv_json(
                    "gen_ai.input.messages",
                    [
                        {"role": "user", "content": "start"},
                        {"role": "assistant", "content": "delegating"},
                        {"role": "user", "content": "summarize"},
                    ],
                ),
                kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "final"}]),
            ],
        },
    ]
    payload = wrap_spans(spans)
    events = translate_otlp_traces_to_atif_events(payload)
    _validate_events_strict(events)

    hop1_eid = next(
        e["event"]["event_id"]
        for e in events
        if e["trajectory_id"] == TRACE_ID
        and e.get("event", {}).get("step", {}).get("source") == "agent"
        and any(p.get("text") == "delegating" for p in e["event"]["step"].get("content", []))
    )
    sub_hdr = next(
        e["event"]["trajectory"]
        for e in events
        if e["trajectory_id"] != TRACE_ID and "trajectory" in e.get("event", {})
    )
    assert sub_hdr["parent_event_id"] == hop1_eid

    bundles = translate_otlp_traces(payload)
    root_traj, sub_traj = bundles[0]["trajectories"][0], bundles[0]["trajectories"][1]
    hop1_step_id = next(
        s["step_id"]
        for s in root_traj["steps"]
        if s["source"] == "agent"
        and any(p.get("text") == "delegating" for p in s.get("content", []))
    )
    assert sub_traj["trajectory"]["parent_step_id"] == hop1_step_id


def test_back_to_back_hops_echoed_tool_end_time_not_inverted() -> None:
    call_msg = {
        "role": "assistant",
        "tool_calls": [{"id": "c1", "function": {"name": "ping", "arguments": "{}"}}],
    }
    tool_msg = {"role": "tool", "tool_call_id": "c1", "name": "ping", "content": "pong"}
    payload = wrap_spans(
        [
            {
                "traceId": TRACE_ID,
                "spanId": "0000000000000001",
                "name": "chat",
                "startTimeUnixNano": str(_T0),
                "endTimeUnixNano": str(_T0 + 1_000_000_000),
                "attributes": [
                    kv_str("gen_ai.operation.name", "chat"),
                    kv_json("gen_ai.input.messages", [{"role": "user", "content": "hi"}]),
                    kv_json("gen_ai.output.messages", [call_msg]),
                ],
            },
            {
                "traceId": TRACE_ID,
                "spanId": "0000000000000002",
                "name": "chat",
                "startTimeUnixNano": str(_T0 + 1_000_000_000),  # exact back-to-back == hop1.end_ns
                "endTimeUnixNano": str(_T0 + 2_000_000_000),
                "attributes": [
                    kv_str("gen_ai.operation.name", "chat"),
                    kv_json(
                        "gen_ai.input.messages",
                        [{"role": "user", "content": "hi"}, call_msg, tool_msg],
                    ),
                    kv_json("gen_ai.output.messages", [{"role": "assistant", "content": "ok"}]),
                ],
            },
        ]
    )
    events = translate_otlp_traces_to_atif_events(payload)
    _validate_events_strict(events)


def test_span_clock_skew_missing_start_and_log_zero_time_fallback() -> None:
    req = decode_otlp_traces_payload(
        wrap_spans(
            [
                {
                    "traceId": TRACE_ID,
                    "spanId": "0000000000000001",
                    "name": "chat",
                    "startTimeUnixNano": "0",
                    "endTimeUnixNano": str(_T0),
                    "attributes": [kv_str("gen_ai.operation.name", "chat")],
                },
                {
                    "traceId": TRACE_ID,
                    "spanId": "0000000000000002",
                    "name": "chat",
                    "startTimeUnixNano": str(_T0 + 5_000_000),
                    "endTimeUnixNano": str(_T0 + 1_000_000),
                    "attributes": [kv_str("gen_ai.operation.name", "chat")],
                },
            ]
        )
    )
    spans = flatten_spans(req)
    assert spans[0].start_ns == _T0 and spans[0].end_ns == _T0
    assert spans[1].start_ns == _T0 + 5_000_000 and spans[1].end_ns == _T0 + 5_000_000
    _validate_events_strict(OtlpAtifTranslator().translate(traces=req))

    log_req = decode_otlp_logs_payload(
        {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {
                                    "timeUnixNano": "0",
                                    "observedTimeUnixNano": str(_T0),
                                    "traceId": TRACE_ID,
                                    "eventName": "gen_ai.user.message",
                                    "body": {"stringValue": "hello"},
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    )
    recs = flatten_logs(log_req)
    assert recs[0].time_ns == _T0 and recs[0].ts == "2025-01-01T00:00:00Z"


def test_choice_finish_reason_stringified_message_and_empty_log_body() -> None:
    payload = wrap_spans(
        [
            {
                "traceId": TRACE_ID,
                "spanId": "0000000000000001",
                "name": "chat",
                "startTimeUnixNano": str(_T0),
                "endTimeUnixNano": str(_T0 + 1_000_000),
                "attributes": [kv_str("gen_ai.operation.name", "chat")],
                "events": [
                    {
                        "timeUnixNano": str(_T0 + 500_000),
                        "name": "gen_ai.choice",
                        "attributes": [
                            kv_str("finish_reason", "ERROR"),
                            kv_str("message", json.dumps({"content": "partial failure"})),
                        ],
                    }
                ],
            }
        ]
    )
    logs = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(_T0 + 100_000),
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000001",
                                "eventName": "gen_ai.user.message",
                                "body": {"stringValue": ""},
                                "attributes": [kv_str("content", "attr user prompt")],
                            }
                        ]
                    }
                ]
            }
        ]
    }
    events = OtlpAtifTranslator().translate(
        traces=decode_otlp_traces_payload(payload),
        logs=decode_otlp_logs_payload(logs),
    )
    _validate_events_strict(events)
    assert any(
        e.get("event", {}).get("step", {}).get("source") == "user"
        and e["event"]["step"]["content"] == [{"text": "attr user prompt"}]
        for e in events
    )
    ag_step = next(
        e["event"]["step"]
        for e in events
        if e.get("event", {}).get("step", {}).get("source") == "agent"
    )
    assert any(p.get("text") == "partial failure" for p in ag_step["content"])
    assert ag_step["stop_reason"] == "errored"

    # Standalone gen_ai.choice log preserves sibling finish_reason and JSON-stringified message.
    standalone_choice = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "timeUnixNano": str(_T0),
                                "traceId": TRACE_ID,
                                "eventName": "gen_ai.choice",
                                "attributes": [
                                    kv_str("finish_reason", "ERROR"),
                                    kv_str("message", json.dumps({"content": "choice text"})),
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }
    s_evs = translate_otlp_logs_to_atif_events(standalone_choice)
    _validate_events_strict(s_evs)
    s_step = next(
        e["event"]["step"]
        for e in s_evs
        if e.get("event", {}).get("step", {}).get("source") == "agent"
    )
    assert s_step["content"] == [{"text": "choice text"}]
    assert s_step["stop_reason"] == "errored"


def test_metrics_ttft_overflow_int64_cap_and_google_cloud_gemini() -> None:
    int64_max = (1 << 63) - 1
    m = extract_step_metrics(
        {
            "gen_ai.server.time_to_first_token": 1e308,
            "gen_ai.usage.input_tokens": int64_max,
            "gen_ai.usage.cache_read.input_tokens": 500,
            "gen_ai.usage.output_tokens": int64_max,
            "gen_ai.usage.thoughts_tokens": 200,
            "gen_ai.provider.name": "google_cloud",
            "gen_ai.request.model": "gemini-4-neon",
        },
        duration_ms=12.5,
        response_id="r1",
    )
    assert m is not None
    assert "time_to_first_token_ms" not in m
    assert m["input_tokens"] <= int64_max
    assert m["output_tokens"] <= int64_max

    m_gem = extract_step_metrics(
        {
            "gen_ai.provider.name": "google_cloud",
            "gen_ai.request.model": "gemini-4-neon",
            "gen_ai.usage.output_tokens": 100,
            "gen_ai.usage.thoughts_tokens": 40,
        },
        duration_ms=None,
        response_id=None,
    )
    assert m_gem is not None
    assert m_gem["output_tokens"] == 140
    assert m_gem["reasoning_tokens"] == 40


def test_semconv_model_meta_merge_plural_finish_reasons_and_ok_status() -> None:
    gov = _span_obj(
        "g1",
        name="invoke_agent app",
        attrs={"gen_ai.operation.name": "invoke_agent", "gen_ai.provider.name": "gcp.vertex.agent"},
    )
    llm_with_event = _span_obj(
        "l1",
        parent="g1",
        name="chat",
        attrs={"gen_ai.operation.name": "chat"},
        events=[
            {
                "name": "gen_ai.client.inference.operation.details",
                "attributes": {
                    "gen_ai.request.model": "claude-sonnet-4",
                    "gen_ai.provider.name": "anthropic",
                    "gen_ai.request.temperature": 0.2,
                },
            }
        ],
    )
    meta = resolve_trajectory_model_meta(gov, [gov, llm_with_event])
    assert meta == {
        "name": "claude-sonnet-4",
        "provider": "anthropic",
        "parameters": {"temperature": 0.2},
    }

    sp_err_reasons = _span_obj(
        "g2",
        name="chat",
        attrs={
            "gen_ai.operation.name": "chat",
            "gen_ai.response.finish_reasons": ["ERROR"],
        },
    )
    status_err = build_trajectory_status_fields(sp_err_reasons)
    assert status_err["status"] == "failed"

    sp_bool = _span_obj(
        "g3", name="chat", attrs={"gen_ai.operation.name": "chat"}, status_code=True
    )
    assert build_trajectory_status_fields(sp_bool) == {}
    sp_str_ok = _span_obj(
        "g4", name="chat", attrs={"gen_ai.operation.name": "chat"}, status_code="1"
    )
    assert build_trajectory_status_fields(sp_str_ok) == {"status": "completed"}


def test_proto3_string_severity_number_and_http_499_cancellation() -> None:
    log_enum = ParsedOtelLogRecord(
        trace_id=TRACE_ID,
        span_id="s1",
        time_ns=_T0,
        ts="2025-01-01T00:00:00Z",
        event_name="",
        body="boom from proto3 enum",
        attrs={},
        resource_attrs={},
        scope_name="",
        severity_number="SEVERITY_NUMBER_ERROR",
        severity_text="",
    )
    assert extract_log_error_message([log_enum]) == "boom from proto3 enum"

    log_num_str = ParsedOtelLogRecord(
        trace_id=TRACE_ID,
        span_id="s1",
        time_ns=_T0,
        ts="2025-01-01T00:00:00Z",
        event_name="",
        body="boom from numeric str",
        attrs={},
        resource_attrs={},
        scope_name="",
        severity_number="17",
        severity_text="",
    )
    assert extract_log_error_message([log_num_str]) == "boom from numeric str"

    sp_499 = _span_obj(
        "c499",
        name="chat",
        attrs={"gen_ai.operation.name": "chat", "http.response.status_code": 499},
        status_code=2,
    )
    assert should_clear_cancelled_error(sp_499, sp_499.attrs) is True


def test_compaction_helper_tools_excluded_and_prompt_index_mixed_ids() -> None:
    comp = _span_obj("cmp1", name="compact_events")
    helper_tool = _span_obj(
        "t1",
        parent="cmp1",
        name="execute_tool summarize_helper",
        attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "summarize_helper"},
    )
    real_tool = _span_obj(
        "t2",
        name="execute_tool search",
        attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search"},
    )
    span_by_id = {"cmp1": comp, "t1": helper_tool, "t2": real_tool}
    collected = collect_tool_spans([comp, helper_tool, real_tool], span_by_id)
    assert [sp.span_id for sp in collected] == ["t2"]

    # Prompt index: unannounced extra tool span doesn't break name_sig, and mixed ID + ID-less
    # sibling calls in the same hop both resolve.
    hop1 = Hop(
        primary=_span_obj("h1", start_ns=_T0, end_ns=_T0 + 1_000),
        group=[],
        scope=0,
        content=HopContent(
            output_msgs=[
                {
                    "role": "assistant",
                    "parts": [],
                    "tool_calls": [{"id": "", "name": "read_file", "arguments": {}}],
                }
            ]
        ),
    )
    hop2 = Hop(
        primary=_span_obj("h2", start_ns=_T0 + 2_000, end_ns=_T0 + 3_000),
        group=[],
        scope=0,
        content=HopContent(
            input_msgs=[
                {
                    "role": "assistant",
                    "parts": [],
                    "tool_calls": [{"id": "", "name": "read_file", "arguments": {}}],
                    "tool_responses": [],
                },
                {
                    "role": "tool",
                    "parts": [],
                    "tool_calls": [],
                    "tool_responses": [
                        {"id": "", "name": "read_file", "response": "file-data", "errored": False}
                    ],
                },
            ]
        ),
    )
    pidx = ScopePromptIndex(hops=[hop1, hop2], hop_ids=[0, 1])
    declared_with_extra = [
        DeclaredToolCall(
            action_id="a1", call_id=None, name="read_file", arguments={}, from_model=True
        ),
        DeclaredToolCall(
            action_id="a2", call_id=None, name="extra_span", arguments={}, from_model=False
        ),
    ]
    res = responses_from_later_prompts_indexed(pidx, 0, declared_with_extra)
    assert "a1" in res and res["a1"][1] == "file-data"

    # Mixed ID-bearing + ID-less siblings in the same hop
    hop3 = Hop(
        primary=_span_obj("h3", start_ns=_T0, end_ns=_T0 + 1_000),
        group=[],
        scope=0,
        content=HopContent(
            output_msgs=[
                {
                    "role": "assistant",
                    "parts": [],
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {}},
                        {"id": "", "name": "grep", "arguments": {}},
                    ],
                }
            ]
        ),
    )
    hop4 = Hop(
        primary=_span_obj("h4", start_ns=_T0 + 2_000, end_ns=_T0 + 3_000),
        group=[],
        scope=0,
        content=HopContent(
            input_msgs=[
                {
                    "role": "assistant",
                    "parts": [],
                    "tool_calls": [
                        {"id": "c1", "name": "read_file", "arguments": {}},
                        {"id": "", "name": "grep", "arguments": {}},
                    ],
                    "tool_responses": [],
                },
                {
                    "role": "tool",
                    "parts": [],
                    "tool_calls": [],
                    "tool_responses": [
                        {"id": "c1", "name": "read_file", "response": "r1", "errored": False},
                        {"id": "", "name": "grep", "response": "r2", "errored": False},
                    ],
                },
            ]
        ),
    )
    pidx2 = ScopePromptIndex(hops=[hop3, hop4], hop_ids=[0, 1])
    mixed_declared = [
        DeclaredToolCall(action_id="c1", call_id="c1", name="read_file", arguments={}),
        DeclaredToolCall(action_id="a-grep", call_id=None, name="grep", arguments={}),
    ]
    res2 = responses_from_later_prompts_indexed(pidx2, 0, mixed_declared)
    assert res2["c1"][1] == "r1"
    assert res2["a-grep"][1] == "r2"


def test_readme_quickstart_uses_path() -> None:
    readme = Path(__file__).resolve().parents[2] / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert 'adapters.iter_events("session.jsonl")' in text
    assert 'adapters.load("session.jsonl")' in text
    assert 'adapters.convert("session.jsonl", "trace.atif.jsonl"' in text
    assert "adapters.convert_to_events(" not in text
    assert 'adapters.detect_mapper("session.jsonl")' not in text

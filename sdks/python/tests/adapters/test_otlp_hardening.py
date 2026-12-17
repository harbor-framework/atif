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

"""Security regression tests for OTLP decoding safety, nesting limits, and span tree bounds."""

from __future__ import annotations

import json
import tracemalloc
from typing import Any

import pytest

from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.otel import (
    OtlpLimitError,
    OtlpLimits,
    extract_otel_span_records,
)
from atif.adapters.otel import OtlpLimitError as FacadeOtlpLimitError
from atif.adapters.otel.graph import mcp_lift
from atif.adapters.otel.translator import OtlpAtifTranslator, translate_otlp_traces
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.adapters.otel.wire.limits import MAX_ANYVALUE_DEPTH

from .helpers_otlp_pb import (
    JSON_CT,
    PB,
    json_span,
    json_trace_request,
    pb_len,
    pb_log_request_with_body,
    pb_nested_array,
    pb_varint,
    translate_json_spans,
)

# ---------------------------------------------------------------------------
# Protobuf decoder copies and nesting
# ---------------------------------------------------------------------------


def test_otlp_limit_error_is_value_error_and_exported() -> None:
    assert issubclass(OtlpLimitError, ValueError)
    assert FacadeOtlpLimitError is OtlpLimitError


def test_pb_nested_arrays_do_not_copy_per_level() -> None:
    leaf = b"A" * (4 * 1024 * 1024)
    body = pb_log_request_with_body(pb_nested_array(MAX_ANYVALUE_DEPTH - 2, leaf))
    tracemalloc.start()
    try:
        decoded = decode_otlp_logs_payload(body, content_type=PB)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    value = decoded["resource_logs"][0]["scope_logs"][0]["log_records"][0]["body"]
    for _ in range(MAX_ANYVALUE_DEPTH - 2):
        value = value[0]
    assert value == leaf.decode()
    # Previously every nesting level held its own copy (~30x the body).
    assert peak < 3 * len(body)


def test_pb_anyvalue_nesting_beyond_cap_raises_limit_error() -> None:
    body = pb_log_request_with_body(pb_nested_array(1000, b"x"))
    with pytest.raises(OtlpLimitError):
        decode_otlp_logs_payload(body, content_type=PB)


def test_pb_anyvalue_nesting_cap_is_configurable() -> None:
    body = pb_log_request_with_body(pb_nested_array(5, b"x"))
    decode_otlp_logs_payload(body, content_type=PB)
    with pytest.raises(OtlpLimitError):
        decode_otlp_logs_payload(body, content_type=PB, limits=OtlpLimits(max_anyvalue_depth=4))


def test_pb_nested_start_groups_do_not_recurse() -> None:
    with pytest.raises(ValueError):
        decode_otlp_logs_payload(b"\x0b" * 5000, content_type=PB)


def test_pb_shallow_unknown_groups_are_skipped() -> None:
    # Unknown field 7 as a group that contains a nested group and a varint.
    group = pb_varint((7 << 3) | 3) + pb_varint((8 << 3) | 3) + pb_varint((9 << 3) | 0) + b"\x01"
    group += pb_varint((8 << 3) | 4) + pb_varint((7 << 3) | 4)
    body = group + pb_log_request_with_body(pb_len(1, b"hello"))
    decoded = decode_otlp_logs_payload(body, content_type=PB)
    assert decoded["resource_logs"][0]["scope_logs"][0]["log_records"][0]["body"] == "hello"


def test_pb_mismatched_group_end_is_rejected() -> None:
    body = pb_varint((7 << 3) | 3) + pb_varint((8 << 3) | 4)
    with pytest.raises(ValueError, match="Mismatched"):
        decode_otlp_logs_payload(body, content_type=PB)


def test_json_anyvalue_nesting_beyond_cap_raises_limit_error() -> None:
    deep: dict[str, Any] = {"stringValue": "x"}
    for _ in range(600):
        deep = {"kvlistValue": {"values": [{"key": "k", "value": deep}]}}
    span = json_span("cd" * 8)
    span["attributes"] = [{"key": "a", "value": deep}]
    with pytest.raises(OtlpLimitError):
        decode_otlp_traces_payload(json_trace_request([span]))


def test_json_anyvalue_within_cap_still_decodes() -> None:
    nested: dict[str, Any] = {"stringValue": "x"}
    for _ in range(MAX_ANYVALUE_DEPTH - 1):
        nested = {"arrayValue": {"values": [nested]}}
    span = json_span("cd" * 8)
    span["attributes"] = [{"key": "a", "value": nested}]
    decoded = decode_otlp_traces_payload(json_trace_request([span]))
    value = decoded["resource_spans"][0]["scope_spans"][0]["spans"][0]["attributes"]["a"]
    for _ in range(MAX_ANYVALUE_DEPTH - 1):
        value = value[0]
    assert value == "x"


def test_json_document_nesting_too_deep_for_parser_is_value_error() -> None:
    body = ("[" * 200_000 + "]" * 200_000).encode()
    with pytest.raises(ValueError):
        decode_otlp_traces_payload(b'{"resourceSpans": ' + body + b"}", content_type=JSON_CT)


# ---------------------------------------------------------------------------
# Span tree translation
# ---------------------------------------------------------------------------


def test_duplicate_span_id_self_loop_is_emitted_once() -> None:
    sid = "00000000000000aa"
    root = json_span(sid, llm=True)
    dup = json_span(sid, parent=sid, llm=True, i=1)
    events = translate_json_spans([root, dup])
    step_events = [ev for ev in events if ev.get("event", {}).get("step")]
    assert len(step_events) == 1


def test_parent_cycle_with_unique_ids_terminates() -> None:
    a = json_span("00000000000000a1", parent="00000000000000b2", llm=True)
    b = json_span("00000000000000b2", parent="00000000000000a1", llm=True, i=1)
    translate_json_spans([a, b])  # previously RecursionError


def test_span_without_id_terminates() -> None:
    no_id = json_span("", llm=True)
    events = translate_json_spans([no_id, json_span("00000000000000c3", i=1)])
    assert events


def test_deep_span_chain_completes() -> None:
    ids = [f"{i + 1:016x}" for i in range(5000)]
    spans = [json_span(ids[i], ids[i - 1] if i else "", i=i) for i in range(5000)]
    translate_json_spans(spans)  # previously RecursionError at ~1000 levels


def _count_llm_chain_visits(
    monkeypatch: pytest.MonkeyPatch, depth: int, width: int
) -> tuple[int, list[dict[str, Any]]]:
    """Counts `is_llm_span` checks while translating `depth` nested LLM wrappers."""
    ids = [f"{i + 1:016x}" for i in range(depth)]
    spans = [json_span(ids[i], ids[i - 1] if i else "", llm=True, i=i) for i in range(depth)]
    spans += [json_span(f"{0x10000000 + j:016x}", ids[-1], i=depth + j) for j in range(width)]
    decoded = decode_otlp_traces_payload(json_trace_request(spans))
    checks = 0
    orig = mcp_lift.is_llm_span

    def spy(sp: Any) -> bool:
        nonlocal checks
        checks += 1
        return orig(sp)

    with monkeypatch.context() as mp:
        mp.setattr(mcp_lift, "is_llm_span", spy)
        events = OtlpAtifTranslator().translate(traces=decoded)
    return checks, events


def test_wide_llm_chain_translation_is_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    width = 10_000
    baseline_checks, _ = _count_llm_chain_visits(monkeypatch, 1, width + 399)
    chain_checks, events = _count_llm_chain_visits(monkeypatch, 400, width)
    # Same span count; previously the 400-deep chain cost depth x width
    # descendant visits (~4M checks), now memoization keeps visits linear.
    assert chain_checks < 2 * baseline_checks + 1000
    assert chain_checks < 10 * (400 + width)
    # Only the innermost LLM span of the wrapper chain is emitted.
    assert len([ev for ev in events if ev.get("event", {}).get("step")]) == 1


# ---------------------------------------------------------------------------
# Malformed input raises ValueError and ID caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "doc",
    [
        {"resourceSpans": 5},
        {"resourceSpans": [{"scopeSpans": [{"spans": 7}]}]},
        {
            "resourceSpans": [
                {
                    "scopeSpans": [
                        {"spans": [{"traceId": "ab" * 16, "spanId": "cd" * 8, "events": 3}]}
                    ]
                }
            ]
        },
        {"resourceSpans": [{"scopeSpans": 9}]},
    ],
    ids=["resourceSpans-int", "spans-int", "events-int", "scopeSpans-int"],
)
def test_wrongly_typed_json_raises_value_error(doc: dict[str, Any]) -> None:
    body = json.dumps(doc).encode()
    with pytest.raises(ValueError):
        extract_otel_span_records(body, content_type=JSON_CT)
    with pytest.raises(ValueError):
        translate_otlp_traces(body, content_type=JSON_CT)


def test_huge_timestamps_do_not_overflow() -> None:
    span = json_span("bb" * 8)
    span["startTimeUnixNano"] = "1" + "0" * 400
    span["endTimeUnixNano"] = 1e308
    events = translate_json_spans([span, json_span("cc" * 8, i=1)])
    assert events
    records = extract_otel_span_records(json.dumps(json_trace_request([span])))
    assert len(records) == 1


def test_non_finite_json_timestamps_do_not_raise() -> None:
    body = (
        b'{"resourceSpans": [{"scopeSpans": [{"spans": [{"traceId": "'
        + json_span("cd" * 8)["traceId"].encode()
        + b'", "spanId": "dddddddddddddddd", '
        b'"startTimeUnixNano": NaN, "endTimeUnixNano": Infinity}]}]}]}'
    )
    spans = decode_otlp_traces_payload(body)["resource_spans"][0]["scope_spans"][0]["spans"]
    assert spans[0]["start_time_unix_nano"] == 0
    assert spans[0]["end_time_unix_nano"] == 0


@pytest.mark.parametrize(
    "value",
    ["1" + "0" * 400, "1" * 5000, 10**400, -(10**400), "9" * 21],
)
def test_parse_iso_time_rejects_absurd_epochs(value: Any) -> None:
    assert parse_iso_time(value) is None


def test_parse_iso_time_keeps_valid_epochs() -> None:
    expected = parse_iso_time("2023-11-14T22:13:20Z")
    assert parse_iso_time("1700000000000000000") == expected
    assert parse_iso_time(1_700_000_000_000) == expected
    assert parse_iso_time(1_700_000_000) == expected
    # 20-digit values (uint64 range) still clamp to the int64 maximum.
    assert parse_iso_time("18446744073709551615") is not None


def test_overlong_trace_and_span_ids_are_rejected() -> None:
    with pytest.raises(ValueError, match="id"):
        decode_otlp_traces_payload(
            pb_len(1, pb_len(2, pb_len(2, pb_len(1, b"t" * 33)))), content_type=PB
        )
    with pytest.raises(ValueError, match="id"):
        decode_otlp_logs_payload(
            pb_len(1, pb_len(2, pb_len(2, pb_len(10, b"s" * 1024)))), content_type=PB
        )
    with pytest.raises(ValueError, match="id"):
        decode_otlp_traces_payload(json_trace_request([json_span("a" * 65)]))
    # Normal 16- and 8-byte ids still decode.
    decoded = decode_otlp_traces_payload(json_trace_request([json_span("ab" * 8)]))
    assert decoded["resource_spans"][0]["scope_spans"][0]["spans"][0]["span_id"] == "ab" * 8

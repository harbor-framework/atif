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

"""Shared OTLP protobuf and JSON payload builders for unit and hardening tests."""

from __future__ import annotations

import json
import struct
from typing import Any

from atif.adapters.otel.translator import OtlpAtifTranslator
from atif.adapters.otel.wire.decode import decode_otlp_traces_payload
from atif.v2 import EventRecord

PB = "application/x-protobuf"
JSON_CT = "application/json"
TRACE_ID = "0" * 31 + "1"


def pb_varint(val: int) -> bytes:
    if val < 0:
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def pb_tag(field_num: int, wire_type: int) -> bytes:
    return pb_varint((field_num << 3) | wire_type)


def pb_len(field_num: int, data: bytes) -> bytes:
    return pb_tag(field_num, 2) + pb_varint(len(data)) + data


def pb_str(field_num: int, val: str) -> bytes:
    return pb_len(field_num, val.encode("utf-8"))


def pb_fixed64_u64(field_num: int, val: int) -> bytes:
    return pb_tag(field_num, 1) + struct.pack("<Q", val)


def pb_fixed64_f64(field_num: int, val: float) -> bytes:
    return pb_tag(field_num, 1) + struct.pack("<d", val)


def pb_any_value(val: Any) -> bytes:
    if isinstance(val, bool):
        return pb_tag(2, 0) + pb_varint(1 if val else 0)
    if isinstance(val, int):
        return pb_tag(3, 0) + pb_varint(val)
    if isinstance(val, float):
        return pb_fixed64_f64(4, val)
    if isinstance(val, list):
        inner = b"".join(pb_len(1, pb_any_value(item)) for item in val)
        return pb_len(5, inner)
    if isinstance(val, dict):
        inner = b"".join(pb_len(1, pb_kv(str(k), v)) for k, v in val.items())
        return pb_len(6, inner)
    return pb_str(1, str(val))


def pb_kv(key: str, val: Any) -> bytes:
    return pb_str(1, key) + pb_len(2, pb_any_value(val))


def pb_kv_raw(key: str, any_value: bytes) -> bytes:
    return pb_len(1, key.encode()) + pb_len(2, any_value)


def pb_attrs(attrs: dict[str, Any], field_num: int) -> bytes:
    return b"".join(pb_len(field_num, pb_kv(k, v)) for k, v in attrs.items())


def pb_span(
    *,
    trace_id: bytes,
    span_id: bytes,
    parent_span_id: bytes = b"",
    name: str,
    start_ns: int,
    end_ns: int,
    attrs: dict[str, Any],
    events: list[tuple[int, str, dict[str, Any]]] | None = None,
    status: tuple[int, str] = (1, ""),
) -> bytes:
    status_code, status_msg = status
    buf = bytearray()
    buf += pb_len(1, trace_id)
    buf += pb_len(2, span_id)
    if parent_span_id:
        buf += pb_len(4, parent_span_id)
    buf += pb_str(5, name)
    buf += pb_tag(6, 0) + pb_varint(3)
    buf += pb_fixed64_u64(7, start_ns)
    buf += pb_fixed64_u64(8, end_ns)
    buf += pb_attrs(attrs, 9)
    for ev_ns, ev_name, ev_attrs in events or []:
        ev_msg = pb_fixed64_u64(1, ev_ns) + pb_str(2, ev_name) + pb_attrs(ev_attrs, 3)
        buf += pb_len(11, ev_msg)
    status_msg_bytes = (
        (pb_str(2, status_msg) if status_msg else b"") + pb_tag(3, 0) + pb_varint(status_code)
    )
    buf += pb_len(15, status_msg_bytes)
    return bytes(buf)


def pb_nested_array(depth: int, leaf: bytes) -> bytes:
    """AnyValue holding `depth` nested ArrayValues around a string leaf."""
    value = pb_len(1, leaf)
    for _ in range(depth):
        value = pb_len(5, pb_len(1, value))
    return value


def pb_log_request_with_body(any_value: bytes) -> bytes:
    record = pb_len(5, any_value)  # LogRecord.body
    return pb_len(1, pb_len(2, pb_len(2, record)))  # resource_logs -> scope_logs -> log_records


def pb_raw_span(span_id: bytes, attrs: int = 0, events: int = 0, links: int = 0) -> bytes:
    buf = pb_len(1, bytes.fromhex(TRACE_ID)) + pb_len(2, span_id) + pb_len(5, b"s")
    for i in range(attrs):
        buf += pb_len(9, pb_kv_raw(f"a{i}", pb_len(1, b"v")))
    for _ in range(events):
        buf += pb_len(11, pb_len(2, b"ev"))
    for _ in range(links):
        buf += pb_len(13, pb_len(1, bytes.fromhex(TRACE_ID)))
    return buf


def pb_trace_request(spans: list[bytes], resource_attrs: int = 0) -> bytes:
    resource = b"".join(
        pb_len(1, pb_kv_raw(f"r{i}", pb_len(1, b"v"))) for i in range(resource_attrs)
    )
    scope_spans = b"".join(pb_len(2, sp) for sp in spans)
    return pb_len(1, pb_len(1, resource) + pb_len(2, scope_spans))


def pb_big_resource_request(value_bytes: int, n_spans: int) -> bytes:
    resource = pb_len(1, pb_kv_raw("big", pb_len(1, b"x" * value_bytes)))
    spans = b"".join(
        pb_len(2, pb_len(1, bytes.fromhex(TRACE_ID)) + pb_len(2, i.to_bytes(8, "big")))
        for i in range(1, n_spans + 1)
    )
    return pb_len(1, pb_len(1, resource) + pb_len(2, spans))


def pb_scope_request(scope_name: bytes, scope_version: bytes, n_spans: int) -> bytes:
    scope = pb_len(1, scope_name) + pb_len(2, scope_version)
    spans = b"".join(
        pb_len(2, pb_len(1, bytes.fromhex(TRACE_ID)) + pb_len(2, i.to_bytes(8, "big")))
        for i in range(1, n_spans + 1)
    )
    return pb_len(1, pb_len(2, pb_len(1, scope) + spans))


def kv_str(key: str, val: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": val}}


def kv_int(key: str, val: int | str) -> dict[str, Any]:
    return {"key": key, "value": {"intValue": val}}


def kv_double(key: str, val: float) -> dict[str, Any]:
    return {"key": key, "value": {"doubleValue": val}}


def kv_json(key: str, val: Any) -> dict[str, Any]:
    return kv_str(key, json.dumps(val))


def kv_str_arr(key: str, values: list[str]) -> dict[str, Any]:
    return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": v} for v in values]}}}


def json_span(
    span_id: str,
    parent: str = "",
    *,
    llm: bool = False,
    i: int = 0,
    trace_id: str = TRACE_ID,
) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": "s",
        "startTimeUnixNano": str(1_700_000_000_000_000_000 + i),
        "endTimeUnixNano": str(1_700_000_000_000_000_000 + i + 1),
    }
    if parent:
        span["parentSpanId"] = parent
    if llm:
        span["attributes"] = [kv_str("gen_ai.operation.name", "chat")]
    return span


def json_trace_request(spans: list[dict[str, Any]]) -> dict[str, Any]:
    return {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}


def translate_json_spans(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decoded = decode_otlp_traces_payload(json_trace_request(spans))
    return OtlpAtifTranslator().translate(traces=decoded)


def assert_all_events_valid(events: list[dict[str, Any]]) -> list[EventRecord]:
    validated = [EventRecord.model_validate(ev) for ev in events]
    assert validated, "Expected non-empty ATIF event record list"
    for ev in validated:
        assert ev.type == "event"
    return validated

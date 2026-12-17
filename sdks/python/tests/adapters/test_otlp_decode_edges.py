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

"""Edge and failure-path tests for OTLP protobuf/JSON decoding and JSON normalization."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from atif.adapters.otel import (
    decode_otlp_logs_payload,
    decode_otlp_traces_payload,
)
from atif.adapters.otel.wire.json_norm import (
    approx_serialized_size,
    charge_native,
    is_protobuf_payload,
    load_json_object,
    normalize_attributes,
    normalize_id,
    safe_optional_float,
    unwrap_any_value,
)
from atif.adapters.otel.wire.limits import MAX_ID_BYTES, Budget

from .helpers_otlp_pb import (
    PB,
    TRACE_ID,
    pb_any_value,
    pb_kv,
    pb_kv_raw,
    pb_len,
    pb_span,
    pb_str,
    pb_tag,
    pb_varint,
)


class _SerializeToStringPayload:
    def __init__(self, wire: bytes) -> None:
        self._wire = wire

    def SerializeToString(self) -> bytes:
        return self._wire


def test_protobuf_trace_and_log_all_wire_fields() -> None:
    link = (
        pb_len(1, bytes.fromhex(TRACE_ID))
        + pb_len(2, b"\x00" * 7 + b"\x09")
        + pb_str(3, "rojo=1")
        + pb_len(4, pb_kv("lk", "lv"))
        + pb_tag(99, 0)
        + pb_varint(1)
    )
    kvlist_with_empty = pb_len(
        6,
        pb_len(1, pb_kv_raw("", pb_str(1, "skip")))
        + pb_len(1, pb_kv("ok", True))
        + pb_tag(9, 0)
        + pb_varint(0),
    )
    span_attrs_wire = (
        pb_len(9, pb_kv_raw("b", pb_any_value(True)))
        + pb_len(9, pb_kv_raw("d", pb_any_value(1.25)))
        + pb_len(9, pb_kv_raw("bin_utf8", pb_len(7, b"hello")))
        + pb_len(9, pb_kv_raw("bin_raw", pb_len(7, b"\xff\xfe\xfd")))
        + pb_len(9, pb_kv_raw("kvl", kvlist_with_empty))
        + pb_len(9, pb_kv_raw("", pb_str(1, "dropped")))
    )
    span = (
        pb_span(
            trace_id=bytes.fromhex(TRACE_ID),
            span_id=b"\x00" * 7 + b"\x01",
            name="sp",
            start_ns=10,
            end_ns=20,
            attrs={},
            events=[(15, "ev1", {"ek": 1})],
            status=(2, "bad"),
        )
        + pb_str(3, "ts=1")
        + span_attrs_wire
        + pb_len(13, link)
        + pb_tag(99, 0)
        + pb_varint(7)
    )
    scope = (
        pb_str(1, "sc")
        + pb_str(2, "1.0")
        + pb_len(3, pb_kv("sa", "sv"))
        + pb_tag(9, 0)
        + pb_varint(1)
    )
    scope_spans = pb_len(1, scope) + pb_len(2, span) + pb_str(3, "https://schema.invalid/t")
    res = pb_len(1, pb_kv("service.name", "svc")) + pb_tag(9, 0) + pb_varint(1)
    res_spans = pb_len(1, res) + pb_len(2, scope_spans) + pb_str(3, "https://schema.invalid/r")
    trace_wire = pb_len(1, res_spans) + pb_tag(9, 0) + pb_varint(1)

    pb_payload: Any = _SerializeToStringPayload(trace_wire)
    dec_trace = decode_otlp_traces_payload(pb_payload)
    sp_out = dec_trace["resource_spans"][0]["scope_spans"][0]["spans"][0]
    assert sp_out["links"][0]["trace_state"] == "rojo=1"
    assert sp_out["attributes"]["bin_utf8"] == "hello"
    assert sp_out["attributes"]["bin_raw"] == base64.b64encode(b"\xff\xfe\xfd").decode("ascii")
    assert sp_out["attributes"]["kvl"] == {"ok": True}
    assert "" not in sp_out["attributes"]

    log_rec = (
        pb_tag(1, 1)
        + (100).to_bytes(8, "little")
        + pb_tag(2, 0)
        + pb_varint(9)
        + pb_str(3, "INFO")
        + pb_len(5, pb_str(1, "log body"))
        + pb_len(6, pb_kv("lk", "lv"))
        + pb_len(9, bytes.fromhex(TRACE_ID))
        + pb_len(10, b"\x00" * 7 + b"\x02")
        + pb_tag(11, 1)
        + (200).to_bytes(8, "little")
        + pb_str(12, "gen_ai.choice")
        + pb_tag(99, 0)
        + pb_varint(1)
    )
    scope_logs = (
        pb_len(1, pb_str(1, "lsc")) + pb_len(2, log_rec) + pb_str(3, "https://schema.invalid/ls")
    )
    res_logs = pb_len(1, res) + pb_len(2, scope_logs) + pb_str(3, "https://schema.invalid/lr")
    log_wire = pb_len(1, res_logs) + pb_tag(9, 0) + pb_varint(1)

    dec_logs = decode_otlp_logs_payload(log_wire, content_type=PB)
    rec_out = dec_logs["resource_logs"][0]["scope_logs"][0]["log_records"][0]
    assert rec_out["severity_number"] == 9
    assert rec_out["severity_text"] == "INFO"
    assert rec_out["observed_time_unix_nano"] == 200
    assert rec_out["event_name"] == "gen_ai.choice"


def test_decode_malformed_and_skipped_containers() -> None:
    assert decode_otlp_traces_payload(b"") == {"resource_spans": []}
    assert decode_otlp_logs_payload(b"") == {"resource_logs": []}

    raw_weird: dict[str, Any] = {
        "resourceSpans": [
            "bad-resource",
            {
                "scopeSpans": [
                    {
                        "scope": "bad-scope",
                        "spans": [
                            "bad-span",
                            {
                                "traceId": TRACE_ID,
                                "spanId": "0000000000000010",
                                "events": ["bad-event", {"name": "ok"}],
                                "links": [
                                    "bad-link",
                                    {"traceId": TRACE_ID, "spanId": "0000000000000011"},
                                ],
                            },
                        ],
                    }
                ]
            },
        ]
    }
    dec = decode_otlp_traces_payload(raw_weird)
    spans = dec["resource_spans"][0]["scope_spans"][0]["spans"]
    assert len(spans) == 1
    assert len(spans[0]["events"]) == 1
    assert len(spans[0]["links"]) == 1

    with pytest.raises(ValueError, match="trace/span id"):
        normalize_id(b"x" * (MAX_ID_BYTES + 1))

    with pytest.raises(ValueError):
        decode_otlp_traces_payload(b"\xff\xfe\xfd", content_type="application/json")

    with pytest.raises(ValueError, match=r"Malformed OTLP payload.*TypeError"):
        decode_otlp_traces_payload(json.dumps(["not", "dict"]))

    with pytest.raises(TypeError, match="JSON object"):
        load_json_object("[]", "traces")


def test_json_norm_scalars_ids_sizes_and_anyvalue() -> None:
    assert safe_optional_float("   ") is None
    assert normalize_id(bytes.fromhex("00" * 7 + "ab")) == "00000000000000ab"
    assert normalize_id("not!!base64") == "not!!base64"

    shared = [1, 2]
    dag = {"a": shared, "b": shared}
    assert approx_serialized_size(dag) > 0

    opaque = object()
    budget = Budget()
    assert charge_native([None, opaque], budget, 1) == [None, opaque]

    assert unwrap_any_value({"boolValue": True}, budget) is True
    assert unwrap_any_value({"bytesValue": base64.b64encode(b"ok").decode("ascii")}, budget) == "ok"
    assert unwrap_any_value({"bytesValue": "a"}, budget) == "a"
    bad_utf8_b64 = base64.b64encode(b"\xff\xfe").decode("ascii")
    assert unwrap_any_value({"bytesValue": bad_utf8_b64}, budget) == bad_utf8_b64
    assert unwrap_any_value({"bytesValue": b"raw"}, budget) == b"raw"
    assert unwrap_any_value({"arrayValue": [{"stringValue": "x"}]}, budget) == ["x"]
    assert unwrap_any_value(
        {"kvlistValue": [{"key": "k", "value": {"intValue": "5"}}]}, budget
    ) == {"k": 5}
    assert normalize_attributes(
        [
            "bad-item",
            {"key": "", "value": {"stringValue": "v"}},
            {"key": "k", "value": {"stringValue": "v"}},
        ]
    ) == {"k": "v"}

    assert is_protobuf_payload(b'  {"a": 1}', "text/plain") is False
    assert is_protobuf_payload(b"\x0a\x02hi", "text/plain") is True

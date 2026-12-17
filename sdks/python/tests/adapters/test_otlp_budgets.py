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

"""Security regression tests for OTLP per-request, amplification, and attribute byte budgets."""

from __future__ import annotations

import json
from typing import Any

import pytest

from atif.adapters.otel import (
    OtlpLimitError,
    OtlpLimits,
    extract_otel_log_records,
    extract_otel_span_records,
)
from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    translate_otlp_traces,
    translate_otlp_traces_to_atif_events,
)
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.adapters.otel.wire.limits import (
    ATTRIBUTE_BYTES_PER_BODY_BYTE,
    MAX_ATTRIBUTE_VALUES_PER_REQUEST,
    MAX_LOG_RECORDS_PER_REQUEST,
    MAX_SPANS_PER_REQUEST,
    MIN_ATTRIBUTE_BYTES_BUDGET,
    Budget,
)

from .helpers_otlp_pb import (
    PB,
    TRACE_ID,
    json_span,
    json_trace_request,
    pb_big_resource_request,
    pb_len,
    pb_raw_span,
    pb_scope_request,
    pb_trace_request,
)


def test_pb_many_empty_log_records_rejected_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    body = pb_len(1, pb_len(2, b"\x12\x00" * 2_000_000))
    calls = 0
    orig = Budget.take_log_record

    def spy(self: Budget) -> None:
        nonlocal calls
        calls += 1
        orig(self)

    monkeypatch.setattr(Budget, "take_log_record", spy)
    with pytest.raises(OtlpLimitError, match="log records"):
        decode_otlp_logs_payload(body, content_type=PB)
    assert calls == MAX_LOG_RECORDS_PER_REQUEST + 1


def test_pb_span_budget() -> None:
    spans = [pb_raw_span(bytes([0] * 7 + [i + 1])) for i in range(11)]
    body = pb_trace_request(spans)
    assert (
        len(extract_otel_span_records(body, content_type=PB, limits=OtlpLimits(max_spans=11))) == 11
    )
    with pytest.raises(OtlpLimitError, match="spans"):
        extract_otel_span_records(body, content_type=PB, limits=OtlpLimits(max_spans=10))


def test_default_span_budget_uses_module_constant() -> None:
    span = pb_len(2, b"")  # an empty Span message
    body = pb_len(1, pb_len(2, span * (MAX_SPANS_PER_REQUEST + 1)))
    with pytest.raises(OtlpLimitError):
        decode_otlp_traces_payload(body, content_type=PB)


def test_default_log_budget_uses_module_constant() -> None:
    logs = [{} for _ in range(MAX_LOG_RECORDS_PER_REQUEST + 1)]
    payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": logs}]}]}
    with pytest.raises(OtlpLimitError):
        decode_otlp_logs_payload(json.dumps(payload))


@pytest.mark.parametrize(
    ("span_kwargs", "limits", "match"),
    [
        ({"attrs": 5}, OtlpLimits(max_attributes_per_entity=4), "attributes"),
        ({"events": 5}, OtlpLimits(max_events_per_span=4), "events"),
        ({"links": 5}, OtlpLimits(max_links_per_span=4), "links"),
        ({"events": 5}, OtlpLimits(max_events=4), "span events"),
        ({"links": 5}, OtlpLimits(max_links=4), "span links"),
        ({"attrs": 5}, OtlpLimits(max_attribute_values=4), "attribute values"),
    ],
)
def test_pb_entity_budgets(span_kwargs: dict[str, int], limits: OtlpLimits, match: str) -> None:
    body = pb_trace_request([pb_raw_span(b"\x00" * 7 + b"\x01", **span_kwargs)])
    decode_otlp_traces_payload(body, content_type=PB)  # within the defaults
    with pytest.raises(OtlpLimitError, match=match):
        decode_otlp_traces_payload(body, content_type=PB, limits=limits)


@pytest.mark.parametrize(
    ("limits", "match"),
    [
        (OtlpLimits(max_attributes_per_entity=4), "attributes"),
        (OtlpLimits(max_events_per_span=1), "events"),
        (OtlpLimits(max_links_per_span=1), "links"),
        (OtlpLimits(max_spans=1), "spans"),
    ],
)
def test_json_entity_budgets(limits: OtlpLimits, match: str) -> None:
    span = json_span("cd" * 8)
    span["attributes"] = [{"key": f"k{i}", "value": {"intValue": i}} for i in range(5)]
    span["events"] = [{"name": "a"}, {"name": "b"}]
    span["links"] = [{"traceId": TRACE_ID}, {"traceId": TRACE_ID}]
    payload = json_trace_request([span, json_span("ef" * 8, i=1)])
    decode_otlp_traces_payload(payload)
    with pytest.raises(OtlpLimitError, match=match):
        decode_otlp_traces_payload(payload, limits=limits)


def test_resource_attribute_amplification_is_budgeted() -> None:
    # 4000 resource attributes x 600 empty spans would be written as 2.4M
    # attribute entries even though the body is small.
    spans = [
        pb_len(1, bytes.fromhex(TRACE_ID)) + pb_len(2, i.to_bytes(8, "big")) for i in range(1, 601)
    ]
    body = pb_trace_request(spans, resource_attrs=4000)
    assert len(body) < 100_000
    with pytest.raises(OtlpLimitError, match="attribute values"):
        extract_otel_span_records(body, content_type=PB)


def test_resource_attribute_byte_amplification_is_budgeted() -> None:
    # One 1 MiB resource string copied onto 500 span rows would be stored as
    # 500 MiB even though the body is only about 1 MiB.
    body = pb_big_resource_request(1024 * 1024, 500)
    assert len(body) < 2 * 1024 * 1024
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_span_records(body, content_type=PB)
    # The same resource on a few spans is fine.
    assert (
        len(extract_otel_span_records(pb_big_resource_request(1024 * 1024, 5), content_type=PB))
        == 5
    )


def test_scope_and_log_attribute_byte_amplification_is_budgeted() -> None:
    big = "x" * 1024
    scope = {"name": "s", "attributes": [{"key": "big", "value": {"stringValue": big}}]}
    logs = {
        "resourceLogs": [{"scopeLogs": [{"scope": scope, "logRecords": [{} for _ in range(20)]}]}]
    }
    assert len(extract_otel_log_records(json.dumps(logs))) == 20
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_log_records(json.dumps(logs), limits=OtlpLimits(max_attribute_bytes=10_000))


def test_bare_json_lists_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    # Attributes in dict form with a bare list value used to be charged as a
    # single value, however long the list was.
    big = list(range(200_000))
    spans = [
        {"traceId": TRACE_ID, "spanId": f"{i + 1:016x}", "attributes": {"a": big}}
        for i in range(2000)
    ]
    max_spans_seen = 0
    orig = Budget.take_values

    def spy(self: Budget, count: int = 1) -> None:
        nonlocal max_spans_seen
        max_spans_seen = max(max_spans_seen, self.spans)
        orig(self, count)

    monkeypatch.setattr(Budget, "take_values", spy)
    with pytest.raises(OtlpLimitError, match="attribute values"):
        decode_otlp_traces_payload(json_trace_request(spans))
    assert 1 <= max_spans_seen <= (MAX_ATTRIBUTE_VALUES_PER_REQUEST // len(big)) + 1
    assert max_spans_seen < len(spans)


def test_bare_list_resource_attribute_amplification_is_budgeted() -> None:
    # A resource attribute holding a bare list of 200k empty strings is copied
    # onto every one of 2000 span rows: 400M serialised elements.
    resource = {"attributes": [{"key": "a", "value": [""] * 200_000}]}
    spans = [json_span(f"{i + 1:016x}", i=i) for i in range(2000)]
    body = json.dumps({"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": spans}]}]})
    assert len(body) < 2 * 1024 * 1024
    with pytest.raises(OtlpLimitError, match="attribute values"):
        extract_otel_span_records(body)


def test_bare_json_lists_are_depth_checked() -> None:
    nested: Any = 1
    for _ in range(900):
        nested = [nested]
    span = json_span("cd" * 8)
    span["attributes"] = {"a": nested}
    body = json.dumps(json_trace_request([span]))
    with pytest.raises(OtlpLimitError, match="nesting"):
        decode_otlp_traces_payload(body)
    with pytest.raises(OtlpLimitError, match="nesting"):
        extract_otel_span_records(body)
    # Bare lists and scalars within the cap keep their old values.
    span["attributes"] = {"a": [[1, "x"], {"k": [True]}], "b": "plain"}
    decoded = decode_otlp_traces_payload(json_trace_request([span]))
    attrs = decoded["resource_spans"][0]["scope_spans"][0]["spans"][0]["attributes"]
    assert attrs == {"a": [[1, "x"], {"k": [True]}], "b": "plain"}


def test_public_translate_entry_points_propagate_limits() -> None:
    payload = json.dumps(json_trace_request([json_span("cd" * 8), json_span("ef" * 8, i=1)]))
    tight = OtlpLimits(max_spans=1)
    with pytest.raises(OtlpLimitError):
        translate_otlp_traces(payload, limits=tight)
    with pytest.raises(OtlpLimitError):
        translate_otlp_traces_to_atif_events(payload, limits=tight)
    logs = json.dumps({"resourceLogs": [{"scopeLogs": [{"logRecords": [{}, {}]}]}]})
    with pytest.raises(OtlpLimitError):
        extract_otel_log_records(logs, limits=OtlpLimits(max_log_records=1))


@pytest.mark.parametrize("field", ["name", "version"])
def test_scope_name_and_version_amplification_is_budgeted(field: str) -> None:
    big = b"n" * (1024 * 1024)
    name, version = (big, b"1") if field == "name" else (b"s", big)
    body = pb_scope_request(name, version, 500)
    assert len(body) < 2 * 1024 * 1024
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_span_records(body, content_type=PB)
    assert len(extract_otel_span_records(pb_scope_request(name, version, 5), content_type=PB)) == 5


def test_log_scope_name_amplification_is_budgeted() -> None:
    scope = {"name": "n" * (1024 * 1024)}
    logs = {"resourceLogs": [{"scopeLogs": [{"scope": scope, "logRecords": [{}] * 500}]}]}
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_log_records(json.dumps(logs))


def test_overlong_session_id_is_not_copied_onto_every_row() -> None:
    huge = "s" * (1024 * 1024)
    spans = [json_span(f"{i + 1:016x}", i=i) for i in range(501)]
    spans[0]["attributes"] = [{"key": "gen_ai.conversation.id", "value": {"stringValue": huge}}]
    body = json.dumps(json_trace_request(spans))
    records = extract_otel_span_records(body)
    assert len(records) == 501
    assert all(r.session_id is None for r in records)
    events = translate_otlp_traces_to_atif_events(body)
    assert all(len(str(ev.get("session_id") or "")) <= 256 for ev in events)
    # A session id at the cap is still used and propagated.
    ok_sid = "s" * 256
    spans[0]["attributes"] = [{"key": "gen_ai.conversation.id", "value": {"stringValue": ok_sid}}]
    records = extract_otel_span_records(json.dumps(json_trace_request(spans)))
    assert {r.session_id for r in records} == {ok_sid}


def test_overlong_log_session_id_is_ignored() -> None:
    rec = {"attributes": [{"key": "session.id", "value": {"stringValue": "s" * 300}}]}
    logs = {"resourceLogs": [{"scopeLogs": [{"logRecords": [rec, {}]}]}]}
    assert all(r.session_id is None for r in extract_otel_log_records(json.dumps(logs)))


def test_translation_output_is_bounded_relative_to_input() -> None:
    decoded = decode_otlp_traces_payload(json_trace_request([json_span("ab" * 8, llm=True)]))
    assert OtlpAtifTranslator().translate(traces=decoded)
    tight = OtlpLimits(max_translation_amplification=0, min_translation_output_budget_bytes=64)
    with pytest.raises(OtlpLimitError, match="translation output"):
        OtlpAtifTranslator().translate(traces=decoded, limits=tight)


def test_attribute_byte_budget_is_relative_to_body_size() -> None:
    assert ATTRIBUTE_BYTES_PER_BODY_BYTE == 16
    assert MIN_ATTRIBUTE_BYTES_BUDGET == 64 * 1024 * 1024

    # 1 MiB of resource data on 20 spans (~20 MiB) is within the 64 MiB floor;
    # 70 spans (~70 MiB) exceeds max(64 MiB, 16 * ~1 MiB) while staying below 256 MiB.
    assert (
        len(extract_otel_span_records(pb_big_resource_request(1024 * 1024, 20), content_type=PB))
        == 20
    )
    body_over_floor = pb_big_resource_request(1024 * 1024, 70)
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_span_records(body_over_floor, content_type=PB)
    relaxed_floor = OtlpLimits(
        min_attribute_bytes_budget=128 * 1024 * 1024, attribute_bytes_per_body_byte=128
    )
    assert (
        len(extract_otel_span_records(body_over_floor, content_type=PB, limits=relaxed_floor)) == 70
    )

    # Above the 64 MiB floor, the budget scales at 16x encoded body size (~80 MiB for 5 MiB body).
    assert (
        len(
            extract_otel_span_records(pb_big_resource_request(5 * 1024 * 1024, 14), content_type=PB)
        )
        == 14
    )
    body_over_16x = pb_big_resource_request(5 * 1024 * 1024, 18)
    with pytest.raises(OtlpLimitError, match="bytes of attribute data"):
        extract_otel_span_records(body_over_16x, content_type=PB)
    relaxed_mult = OtlpLimits(attribute_bytes_per_body_byte=32)
    assert len(extract_otel_span_records(body_over_16x, content_type=PB, limits=relaxed_mult)) == 18

    # The floor keeps small requests with modest shared attributes working.
    assert (
        len(extract_otel_span_records(pb_big_resource_request(64 * 1024, 200), content_type=PB))
        == 200
    )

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

"""Pure-Python OTLP binary protobuf Trace and Logs request decoders."""

from __future__ import annotations

import struct
from typing import Any, Literal

from atif.adapters._common._proto_wire import WIRE_FIXED64, WIRE_LEN, WIRE_VARINT, decode_str

from .limits import Budget
from .proto_values import (
    decode_pb_any_value,
    decode_pb_attribute,
    decode_pb_id,
    decode_pb_resource,
    decode_pb_scope,
    iter_pb,
)


def _decode_pb_span_event(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    time_ns = 0
    name = ""
    attrs: dict[str, Any] = {}
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_FIXED64:
            time_ns = struct.unpack("<Q", raw)[0]
        elif fnum == 2 and wtype == WIRE_LEN:
            name = decode_str(raw)
        elif fnum == 3 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(attrs, raw, budget, n_attrs)
    return {"time_unix_nano": time_ns, "name": name, "attributes": attrs}


def _decode_pb_span_link(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    trace_id = ""
    span_id = ""
    trace_state = ""
    attrs: dict[str, Any] = {}
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            trace_id = decode_pb_id(raw)
        elif fnum == 2 and wtype == WIRE_LEN:
            span_id = decode_pb_id(raw)
        elif fnum == 3 and wtype == WIRE_LEN:
            trace_state = decode_str(raw)
        elif fnum == 4 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(attrs, raw, budget, n_attrs)
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "trace_state": trace_state,
        "attributes": attrs,
    }


def _decode_pb_status(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    message = ""
    code = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 2 and wtype == WIRE_LEN:
            message = decode_str(raw)
        elif fnum == 3 and wtype == WIRE_VARINT:
            code = int(raw)
    return {"code": code, "message": message}


def _merge_status(dst: dict[str, Any], src: dict[str, Any]) -> None:
    if src.get("message"):
        dst["message"] = src["message"]
    if src.get("code"):
        dst["code"] = src["code"]


def _merge_scope(dst: dict[str, Any], src: dict[str, Any], budget: Budget) -> dict[str, Any]:
    if not dst:
        return src
    if src.get("name"):
        dst["name"] = src["name"]
    if src.get("version"):
        dst["version"] = src["version"]
    attrs = dst.setdefault("attributes", {})
    attrs.update(src.get("attributes") or {})
    budget.check_attribute_count(len(attrs))
    return dst


def _merge_resource(dst: dict[str, Any], src: dict[str, Any], budget: Budget) -> None:
    attrs = dst.setdefault("attributes", {})
    attrs.update(src.get("attributes") or {})
    budget.check_attribute_count(len(attrs))


def _decode_pb_span(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    span: dict[str, Any] = {
        "trace_id": "",
        "span_id": "",
        "parent_span_id": "",
        "name": "",
        "kind": 0,
        "start_time_unix_nano": 0,
        "end_time_unix_nano": 0,
        "attributes": {},
        "events": [],
        "links": [],
        "status": {"code": 0, "message": ""},
    }
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            span["trace_id"] = decode_pb_id(raw)
        elif fnum == 2 and wtype == WIRE_LEN:
            span["span_id"] = decode_pb_id(raw)
        elif fnum == 3 and wtype == WIRE_LEN:
            span["trace_state"] = decode_str(raw)
        elif fnum == 4 and wtype == WIRE_LEN:
            span["parent_span_id"] = decode_pb_id(raw)
        elif fnum == 5 and wtype == WIRE_LEN:
            span["name"] = decode_str(raw)
        elif fnum == 6 and wtype == WIRE_VARINT:
            span["kind"] = int(raw)
        elif fnum == 7 and wtype == WIRE_FIXED64:
            span["start_time_unix_nano"] = struct.unpack("<Q", raw)[0]
        elif fnum == 8 and wtype == WIRE_FIXED64:
            span["end_time_unix_nano"] = struct.unpack("<Q", raw)[0]
        elif fnum == 9 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(span["attributes"], raw, budget, n_attrs)
        elif fnum == 11 and wtype == WIRE_LEN:
            budget.take_event(len(span["events"]) + 1)
            span["events"].append(_decode_pb_span_event(raw, budget))
        elif fnum == 13 and wtype == WIRE_LEN:
            budget.take_link(len(span["links"]) + 1)
            span["links"].append(_decode_pb_span_link(raw, budget))
        elif fnum == 15 and wtype == WIRE_LEN:
            _merge_status(span["status"], _decode_pb_status(raw, budget))
    return span


def _decode_pb_scope_spans(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    spans: list[dict[str, Any]] = []
    schema_url = ""
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            scope = _merge_scope(scope, decode_pb_scope(raw, budget), budget)
        elif fnum == 2 and wtype == WIRE_LEN:
            budget.take_span()
            spans.append(_decode_pb_span(raw, budget))
        elif fnum == 3 and wtype == WIRE_LEN:
            schema_url = decode_str(raw)
    return {"scope": scope, "spans": spans, "schema_url": schema_url}


def _decode_pb_resource_spans(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    resource: dict[str, Any] = {"attributes": {}}
    scope_spans: list[dict[str, Any]] = []
    schema_url = ""
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            _merge_resource(resource, decode_pb_resource(raw, budget), budget)
        elif fnum == 2 and wtype == WIRE_LEN:
            budget.take_container()
            scope_spans.append(_decode_pb_scope_spans(raw, budget))
        elif fnum == 3 and wtype == WIRE_LEN:
            schema_url = decode_str(raw)
    return {"resource": resource, "scope_spans": scope_spans, "schema_url": schema_url}


def decode_pb_export_trace_request(
    buf: bytes | memoryview, budget: Budget | None = None
) -> dict[str, Any]:
    """Decodes a binary OTLP `ExportTraceServiceRequest` wire buffer."""
    budget = budget or Budget()
    resource_spans: list[dict[str, Any]] = []
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            budget.take_container()
            resource_spans.append(_decode_pb_resource_spans(raw, budget))
    return {"resource_spans": resource_spans}


def _decode_pb_log_record(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "time_unix_nano": 0,
        "observed_time_unix_nano": 0,
        "severity_number": 0,
        "severity_text": "",
        "body": None,
        "attributes": {},
        "trace_id": "",
        "span_id": "",
        "event_name": "",
    }
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_FIXED64:
            rec["time_unix_nano"] = struct.unpack("<Q", raw)[0]
        elif fnum == 2 and wtype == WIRE_VARINT:
            rec["severity_number"] = int(raw)
        elif fnum == 3 and wtype == WIRE_LEN:
            rec["severity_text"] = decode_str(raw)
        elif fnum == 5 and wtype == WIRE_LEN:
            budget.take_values(1)
            rec["body"] = decode_pb_any_value(raw, budget, 1)
        elif fnum == 6 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(rec["attributes"], raw, budget, n_attrs)
        elif fnum == 9 and wtype == WIRE_LEN:
            rec["trace_id"] = decode_pb_id(raw)
        elif fnum == 10 and wtype == WIRE_LEN:
            rec["span_id"] = decode_pb_id(raw)
        elif fnum == 11 and wtype == WIRE_FIXED64:
            rec["observed_time_unix_nano"] = struct.unpack("<Q", raw)[0]
        elif fnum == 12 and wtype == WIRE_LEN:
            rec["event_name"] = decode_str(raw)
    if not rec["event_name"]:
        attrs = rec["attributes"]
        rec["event_name"] = str(
            attrs.get("event.name")
            or attrs.get("gcp.label.event.name")
            or attrs.get("gen_ai.event.name")
            or ""
        )
    return rec


def _decode_pb_scope_logs(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    log_records: list[dict[str, Any]] = []
    schema_url = ""
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            scope = _merge_scope(scope, decode_pb_scope(raw, budget), budget)
        elif fnum == 2 and wtype == WIRE_LEN:
            budget.take_log_record()
            log_records.append(_decode_pb_log_record(raw, budget))
        elif fnum == 3 and wtype == WIRE_LEN:
            schema_url = decode_str(raw)
    return {"scope": scope, "log_records": log_records, "schema_url": schema_url}


def _decode_pb_resource_logs(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    resource: dict[str, Any] = {"attributes": {}}
    scope_logs: list[dict[str, Any]] = []
    schema_url = ""
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            _merge_resource(resource, decode_pb_resource(raw, budget), budget)
        elif fnum == 2 and wtype == WIRE_LEN:
            budget.take_container()
            scope_logs.append(_decode_pb_scope_logs(raw, budget))
        elif fnum == 3 and wtype == WIRE_LEN:
            schema_url = decode_str(raw)
    return {"resource": resource, "scope_logs": scope_logs, "schema_url": schema_url}


def decode_pb_export_logs_request(
    buf: bytes | memoryview, budget: Budget | None = None
) -> dict[str, Any]:
    """Decodes a binary OTLP `ExportLogsServiceRequest` wire buffer."""
    budget = budget or Budget()
    resource_logs: list[dict[str, Any]] = []
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            budget.take_container()
            resource_logs.append(_decode_pb_resource_logs(raw, budget))
    return {"resource_logs": resource_logs}


_PB_SPAN_ONLY_FIELDS = frozenset(
    {
        (1, WIRE_LEN),
        (2, WIRE_LEN),
        (6, WIRE_VARINT),
        (7, WIRE_FIXED64),
        (8, WIRE_FIXED64),
        (11, WIRE_LEN),
        (15, WIRE_LEN),
    }
)
_PB_LOG_ONLY_FIELDS = frozenset(
    {
        (1, WIRE_FIXED64),
        (2, WIRE_VARINT),
        (6, WIRE_LEN),
        (10, WIRE_LEN),
        (11, WIRE_FIXED64),
        (12, WIRE_LEN),
    }
)


def _classify_pb_inner_record(
    buf: bytes | memoryview, budget: Budget
) -> Literal["traces", "logs"] | None:
    saw_span = False
    saw_log = False
    for fnum, wtype, _raw in iter_pb(buf, budget):
        pair = (fnum, wtype)
        if pair in _PB_SPAN_ONLY_FIELDS:
            saw_span = True
        elif pair in _PB_LOG_ONLY_FIELDS:
            saw_log = True
        if saw_span and saw_log:
            return None
    if saw_span:
        return "traces"
    if saw_log:
        return "logs"
    return None


def detect_pb_otlp_kind(buf: bytes | bytearray | memoryview) -> Literal["traces", "logs"] | None:
    """Sniff whether a binary protobuf buffer is an OTLP traces or logs export request."""
    raw_bytes = bytes(buf)
    if not raw_bytes:
        return None
    budget = Budget()
    saw_traces = False
    saw_logs = False
    try:
        for fnum, wtype, res_raw in iter_pb(raw_bytes, budget):
            if fnum != 1 or wtype != WIRE_LEN:
                return None
            for rfnum, rwtype, scope_raw in iter_pb(res_raw, budget):
                if rfnum not in (1, 2, 3) or rwtype != WIRE_LEN:
                    return None
                if rfnum != 2:
                    continue
                for sfnum, swtype, rec_raw in iter_pb(scope_raw, budget):
                    if sfnum not in (1, 2, 3) or swtype != WIRE_LEN:
                        return None
                    if sfnum != 2:
                        continue
                    kind = _classify_pb_inner_record(rec_raw, budget)
                    if kind == "traces":
                        saw_traces = True
                    elif kind == "logs":
                        saw_logs = True
                    if saw_traces and saw_logs:
                        return None
    except Exception:
        return None
    if saw_traces:
        return "traces"
    if saw_logs:
        return "logs"
    return None

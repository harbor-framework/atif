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

"""Public OTLP payload decoders (`decode_otlp_traces_payload`, `decode_otlp_logs_payload`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from atif.adapters._common._helpers import first_present

from .json_norm import (
    charge_native,
    is_protobuf_payload,
    load_json_object,
    normalize_attributes,
    normalize_id,
    normalize_shared_attributes,
    parse_nano_int,
    unwrap_any_value,
)
from .limits import Budget, OtlpLimits, reject_malformed
from .protobuf import decode_pb_export_logs_request, decode_pb_export_trace_request


def _normalize_span_dict(
    raw_span: Mapping[str, Any],
    budget: Budget | None = None,
    already_native: bool = False,
) -> dict[str, Any]:
    budget = budget or Budget()
    events_out: list[dict[str, Any]] = []
    for ev in raw_span.get("events") or []:
        if not isinstance(ev, Mapping):
            continue
        budget.take_event(len(events_out) + 1)
        t_ns = parse_nano_int(first_present(ev, "timeUnixNano", "time_unix_nano"))
        events_out.append(
            {
                "time_unix_nano": t_ns,
                "name": str(ev.get("name") or ""),
                "attributes": normalize_attributes(
                    ev.get("attributes"), budget, already_native=already_native
                ),
            }
        )

    links_out: list[dict[str, Any]] = []
    for lnk in raw_span.get("links") or []:
        if not isinstance(lnk, Mapping):
            continue
        budget.take_link(len(links_out) + 1)
        links_out.append(
            {
                "trace_id": normalize_id(first_present(lnk, "traceId", "trace_id"), 16),
                "span_id": normalize_id(first_present(lnk, "spanId", "span_id"), 8),
                "trace_state": str(first_present(lnk, "traceState", "trace_state") or ""),
                "attributes": normalize_attributes(
                    lnk.get("attributes"), budget, already_native=already_native
                ),
            }
        )

    raw_status = raw_span.get("status")
    status_code: Any = 0
    status_msg = ""
    if isinstance(raw_status, Mapping):
        status_code = raw_status.get("code", 0)
        status_msg = str(raw_status.get("message") or "")

    return {
        "trace_id": normalize_id(first_present(raw_span, "traceId", "trace_id"), 16),
        "span_id": normalize_id(first_present(raw_span, "spanId", "span_id"), 8),
        "trace_state": str(first_present(raw_span, "traceState", "trace_state") or ""),
        "parent_span_id": normalize_id(
            first_present(raw_span, "parentSpanId", "parent_span_id"), 8
        ),
        "name": str(raw_span.get("name") or ""),
        "kind": raw_span.get("kind", 0),
        "start_time_unix_nano": parse_nano_int(
            first_present(raw_span, "startTimeUnixNano", "start_time_unix_nano")
        ),
        "end_time_unix_nano": parse_nano_int(
            first_present(raw_span, "endTimeUnixNano", "end_time_unix_nano")
        ),
        "attributes": normalize_attributes(
            raw_span.get("attributes"), budget, already_native=already_native
        ),
        "events": events_out,
        "links": links_out,
        "status": {"code": status_code, "message": status_msg},
    }


def _normalize_log_record_dict(
    raw_rec: Mapping[str, Any],
    budget: Budget | None = None,
    already_native: bool = False,
) -> dict[str, Any]:
    budget = budget or Budget()
    attrs = normalize_attributes(raw_rec.get("attributes"), budget, already_native=already_native)
    ev_name = str(
        first_present(raw_rec, "eventName", "event_name")
        or first_present(attrs, "event.name", "gcp.label.event.name", "gen_ai.event.name")
        or ""
    )
    raw_body = raw_rec.get("body")
    body = (
        charge_native(raw_body, budget, 1) if already_native else unwrap_any_value(raw_body, budget)
    )
    return {
        "time_unix_nano": parse_nano_int(first_present(raw_rec, "timeUnixNano", "time_unix_nano")),
        "observed_time_unix_nano": parse_nano_int(
            first_present(raw_rec, "observedTimeUnixNano", "observed_time_unix_nano")
        ),
        "severity_number": raw_rec.get("severityNumber") or raw_rec.get("severity_number") or 0,
        "severity_text": str(first_present(raw_rec, "severityText", "severity_text") or ""),
        "body": body,
        "attributes": attrs,
        "trace_id": normalize_id(first_present(raw_rec, "traceId", "trace_id"), 16),
        "span_id": normalize_id(first_present(raw_rec, "spanId", "span_id"), 8),
        "event_name": ev_name,
    }


@dataclass(frozen=True)
class _RequestSchema:
    resource_keys: tuple[str, ...]
    scope_keys: tuple[str, ...]
    items_keys: tuple[str, ...]
    resource_out_key: str
    scope_out_key: str
    items_out_key: str
    item_normalizer: Callable[[Mapping[str, Any], Budget, bool], dict[str, Any]]
    take_item: Callable[[Budget], None]


_TRACE_SCHEMA = _RequestSchema(
    resource_keys=("resourceSpans", "resource_spans"),
    scope_keys=("scopeSpans", "scope_spans", "instrumentationLibrarySpans"),
    items_keys=("spans",),
    resource_out_key="resource_spans",
    scope_out_key="scope_spans",
    items_out_key="spans",
    item_normalizer=_normalize_span_dict,
    take_item=Budget.take_span,
)

_LOGS_SCHEMA = _RequestSchema(
    resource_keys=("resourceLogs", "resource_logs"),
    scope_keys=("scopeLogs", "scope_logs", "instrumentationLibraryLogs"),
    items_keys=("logRecords", "log_records"),
    resource_out_key="resource_logs",
    scope_out_key="scope_logs",
    items_out_key="log_records",
    item_normalizer=_normalize_log_record_dict,
    take_item=Budget.take_log_record,
)


def _normalize_scope_entry(
    raw_scope_container: Mapping[str, Any],
    schema: _RequestSchema,
    res_values: int,
    res_bytes: int,
    budget: Budget,
    already_native: bool = False,
) -> dict[str, Any]:
    scope_obj = (
        raw_scope_container.get("scope") or raw_scope_container.get("instrumentationLibrary") or {}
    )
    scope_norm: dict[str, Any] = {}
    scope_values = scope_bytes = 0
    if isinstance(scope_obj, Mapping):
        scope_attrs, scope_values, scope_bytes = normalize_shared_attributes(
            scope_obj.get("attributes"), budget, already_native=already_native
        )
        scope_norm = {
            "name": str(scope_obj.get("name") or ""),
            "version": str(scope_obj.get("version") or ""),
            "attributes": scope_attrs,
        }
        # The scope name and version are copied onto every row as well.
        extra_bytes = len(scope_norm["name"]) + len(scope_norm["version"])
        scope_bytes += extra_bytes
        budget.take_bytes(extra_bytes)
    items_norm: list[dict[str, Any]] = []
    for item in first_present(raw_scope_container, *schema.items_keys) or []:
        if isinstance(item, Mapping):
            schema.take_item(budget)
            items_norm.append(schema.item_normalizer(item, budget, already_native))
    # Resource and scope attributes are copied onto every span/log row.
    budget.take_values((res_values + scope_values) * len(items_norm))
    budget.take_bytes((res_bytes + scope_bytes) * len(items_norm))
    return {
        "scope": scope_norm,
        schema.items_out_key: items_norm,
        "schema_url": str(first_present(raw_scope_container, "schemaUrl", "schema_url") or ""),
    }


def _normalize_request_dict(
    raw: Mapping[str, Any],
    schema: _RequestSchema,
    budget: Budget | None = None,
    already_native: bool = False,
) -> dict[str, Any]:
    budget = budget or Budget()
    res_raw = first_present(raw, *schema.resource_keys) or []
    out_resources: list[dict[str, Any]] = []
    for res_entry in res_raw:
        budget.take_container()
        if not isinstance(res_entry, Mapping):
            continue
        raw_res = res_entry.get("resource")
        res_obj: Mapping[str, Any] = raw_res if isinstance(raw_res, Mapping) else {}
        res_attrs, res_values, res_bytes = normalize_shared_attributes(
            res_obj.get("attributes"), budget, already_native=already_native
        )
        scopes_raw = first_present(res_entry, *schema.scope_keys) or []
        out_scopes: list[dict[str, Any]] = []
        for sc in scopes_raw:
            budget.take_container()
            if isinstance(sc, Mapping):
                out_scopes.append(
                    _normalize_scope_entry(
                        sc, schema, res_values, res_bytes, budget, already_native
                    )
                )
        out_resources.append(
            {
                "resource": {"attributes": res_attrs},
                schema.scope_out_key: out_scopes,
                "schema_url": str(first_present(res_entry, "schemaUrl", "schema_url") or ""),
            }
        )
    return {schema.resource_out_key: out_resources}


def _normalize_trace_request_dict(
    raw: Mapping[str, Any], budget: Budget | None = None, already_native: bool = False
) -> dict[str, Any]:
    return _normalize_request_dict(raw, _TRACE_SCHEMA, budget, already_native)


def _normalize_logs_request_dict(
    raw: Mapping[str, Any], budget: Budget | None = None, already_native: bool = False
) -> dict[str, Any]:
    return _normalize_request_dict(raw, _LOGS_SCHEMA, budget, already_native)


def _decode_otlp_payload(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    what: str,
    top_key: str,
    pb_decoder: Callable[[bytes | memoryview, Budget], dict[str, Any]],
    dict_normalizer: Callable[[Mapping[str, Any], Budget, bool], dict[str, Any]],
    content_type: str | None,
    limits: OtlpLimits | None,
) -> dict[str, Any]:
    serialize = getattr(payload, "SerializeToString", None)
    if callable(serialize):
        raw_proto = serialize()
        if isinstance(raw_proto, (bytes, bytearray)):
            payload = raw_proto
            content_type = "application/x-protobuf"
    if isinstance(payload, Mapping):
        return dict_normalizer(payload, Budget(limits), False)
    if isinstance(payload, str):
        return dict_normalizer(
            load_json_object(payload, what), Budget(limits, body_len=len(payload)), False
        )
    raw_bytes = bytes(payload)
    if not raw_bytes:
        return {top_key: []}
    body_len = len(raw_bytes)
    if is_protobuf_payload(raw_bytes, content_type):
        decoded = pb_decoder(raw_bytes, Budget(limits, body_len=body_len))
        return dict_normalizer(decoded, Budget(limits, body_len=body_len), True)
    parsed = load_json_object(raw_bytes.decode("utf-8"), what)
    return dict_normalizer(parsed, Budget(limits, body_len=body_len), False)


@reject_malformed
def decode_otlp_traces_payload(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    content_type: str | None = None,
    limits: OtlpLimits | None = None,
) -> dict[str, Any]:
    """Decodes an OTLP `ExportTraceServiceRequest` (JSON, protobuf, or dict).

    Raises `OtlpLimitError` when the payload exceeds `limits` (default
    `DEFAULT_OTLP_LIMITS`) and `ValueError` when it is malformed.
    """
    return _decode_otlp_payload(
        payload,
        what="trace",
        top_key="resource_spans",
        pb_decoder=decode_pb_export_trace_request,
        dict_normalizer=_normalize_trace_request_dict,
        content_type=content_type,
        limits=limits,
    )


@reject_malformed
def decode_otlp_logs_payload(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    content_type: str | None = None,
    limits: OtlpLimits | None = None,
) -> dict[str, Any]:
    """Decodes an OTLP `ExportLogsServiceRequest` (JSON, protobuf, or dict).

    Raises `OtlpLimitError` when the payload exceeds `limits` (default
    `DEFAULT_OTLP_LIMITS`) and `ValueError` when it is malformed.
    """
    return _decode_otlp_payload(
        payload,
        what="logs",
        top_key="resource_logs",
        pb_decoder=decode_pb_export_logs_request,
        dict_normalizer=_normalize_logs_request_dict,
        content_type=content_type,
        limits=limits,
    )

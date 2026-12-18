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

"""Staging row extractors (`OtelSpanRecord`, `OtelLogRecord`) from OTLP payloads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

from atif.adapters._common._helpers import safe_int
from atif.adapters.otel.records import OtelLogRecord, OtelSpanRecord

from .parse.messages import extract_details_payload
from .parse.metrics import extract_step_metrics
from .parse.salvage import attr_str, is_pure_digits
from .parse.session import extract_explicit_session_id
from .wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from .wire.json_norm import parse_nano_int
from .wire.limits import OtlpLimits, reject_malformed

_SPAN_KIND_NAMES: dict[int, str] = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}

_STATUS_CODE_NAMES: dict[int, str] = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}


def _normalize_span_kind_str(raw_kind: Any) -> str | None:
    if raw_kind is None or isinstance(raw_kind, bool):
        return None
    if isinstance(raw_kind, int):
        return _SPAN_KIND_NAMES.get(raw_kind, str(raw_kind))
    s = str(raw_kind).strip().upper().removeprefix("SPAN_KIND_")
    if is_pure_digits(s):
        return _SPAN_KIND_NAMES.get(int(s), s)
    return s or None


def _normalize_status_code_str(raw_code: Any) -> str | None:
    if raw_code is None or isinstance(raw_code, bool):
        return None
    if isinstance(raw_code, int):
        return _STATUS_CODE_NAMES.get(raw_code, str(raw_code))
    s = str(raw_code).strip().upper().removeprefix("STATUS_CODE_")
    if is_pure_digits(s):
        return _STATUS_CODE_NAMES.get(int(s), s)
    return s or None


def _iter_resource_scope_items(
    decoded: Mapping[str, Any],
    *,
    resource_key: str,
    scope_key: str,
    item_key: str,
) -> Iterator[
    tuple[dict[str, Any], str | None, str | None, str | None, dict[str, Any], Mapping[str, Any]]
]:
    for r_entry in decoded.get(resource_key) or []:
        if not isinstance(r_entry, Mapping):
            continue
        res_attrs = dict((r_entry.get("resource") or {}).get("attributes") or {})
        raw_svc = res_attrs.get("service.name")
        service_name = (
            str(raw_svc).strip() if raw_svc is not None and str(raw_svc).strip() else None
        )
        for s_entry in r_entry.get(scope_key) or []:
            if not isinstance(s_entry, Mapping):
                continue
            scope = s_entry.get("scope") or {}
            scope_name = str(scope.get("name") or "") or None
            scope_ver = str(scope.get("version") or "") or None
            scope_attrs = dict(scope.get("attributes") or {})
            for item in s_entry.get(item_key) or []:
                if isinstance(item, Mapping):
                    yield res_attrs, service_name, scope_name, scope_ver, scope_attrs, item


def _backfill_session_ids[RowT: (OtelSpanRecord, OtelLogRecord)](
    items: list[RowT], trace_explicit_sid: Mapping[str, str]
) -> list[RowT]:
    if not trace_explicit_sid:
        return items
    return [
        replace(item, session_id=trace_explicit_sid[item.trace_id])
        if item.session_id is None and item.trace_id in trace_explicit_sid
        else item
        for item in items
    ]


@reject_malformed
def extract_otel_span_records(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    content_type: str | None = None,
    limits: OtlpLimits | None = None,
) -> list[OtelSpanRecord]:
    """Decodes an OTLP trace payload into normalized `OtelSpanRecord` rows for `otel_spans`."""
    decoded = decode_otlp_traces_payload(payload, content_type=content_type, limits=limits)
    raw_items: list[OtelSpanRecord] = []
    trace_explicit_sid: dict[str, str] = {}

    for (
        res_attrs,
        service_name,
        scope_name,
        scope_ver,
        scope_attrs,
        sp,
    ) in _iter_resource_scope_items(
        decoded,
        resource_key="resource_spans",
        scope_key="scope_spans",
        item_key="spans",
    ):
        attrs = dict(sp.get("attributes") or {})
        trace_id = str(sp.get("trace_id") or "")
        span_id = str(sp.get("span_id") or "")
        if not trace_id or not span_id:
            digest = hashlib.sha256(
                json.dumps(sp, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            trace_id = trace_id or digest[:32]
            span_id = span_id or digest[32:48]

        explicit_sid = extract_explicit_session_id(attrs, scope_attrs, res_attrs)
        if explicit_sid and trace_id and trace_id not in trace_explicit_sid:
            trace_explicit_sid[trace_id] = explicit_sid

        start_ns = parse_nano_int(sp.get("start_time_unix_nano"))
        end_ns = parse_nano_int(sp.get("end_time_unix_nano"))
        dur_ns = max(0, end_ns - start_ns) if end_ns > 0 and start_ns > 0 else 0
        raw_status = sp.get("status")
        status: Mapping[str, Any] = raw_status if isinstance(raw_status, Mapping) else {}
        metrics = extract_step_metrics(attrs, duration_ms=None, response_id=None) or {}

        op_val = attr_str(
            attrs,
            (
                "gen_ai.operation.name",
                "openinference.span.kind",
                "langsmith.span.kind",
                "traceloop.span.kind",
                "ai.operationId",
            ),
        )
        prov_val = attr_str(
            attrs, ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "ai.model.provider")
        )
        ag_val = attr_str(
            attrs,
            (
                "gen_ai.agent.name",
                "gen_ai.subagent.name",
                "gen_ai.workflow.name",
                "gcp.vertex.agent.name",
                "agent.name",
                "openinference.agent.name",
                "traceloop.workflow.name",
                "ai.telemetry.functionId",
            ),
        ) or attr_str(res_attrs, ("gen_ai.agent.name",))
        req_m = attr_str(attrs, ("gen_ai.request.model", "llm.model_name", "ai.model.id"))
        resp_m = attr_str(attrs, ("gen_ai.response.model",))
        t_name = attr_str(
            attrs, ("gen_ai.tool.name", "mcp.tool.name", "tool.name", "ai.toolCall.name")
        )
        if t_name is None and (attr_str(attrs, ("traceloop.span.kind",)) or "").lower() == "tool":
            t_name = attr_str(attrs, ("traceloop.entity.name",))
        t_cid = attr_str(
            attrs, ("gen_ai.tool.call.id", "tool.call.id", "tool_call.id", "ai.toolCall.id")
        )

        raw_items.append(
            OtelSpanRecord(
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=str(sp.get("parent_span_id") or ""),
                session_id=explicit_sid,
                service_name=service_name,
                scope_name=scope_name,
                scope_version=scope_ver,
                span_name=str(sp.get("name") or ""),
                span_kind=_normalize_span_kind_str(sp.get("kind")),
                operation_name=op_val,
                provider_name=prov_val,
                agent_name=ag_val,
                request_model=req_m,
                response_model=resp_m,
                tool_name=t_name,
                tool_call_id=t_cid,
                status_code=_normalize_status_code_str(status.get("code")),
                status_message=str(status.get("message") or "") or None,
                start_time_unix_nano=start_ns,
                end_time_unix_nano=end_ns,
                duration_ns=dur_ns,
                input_tokens=metrics.get("input_tokens"),
                output_tokens=metrics.get("output_tokens"),
                resource_attributes=res_attrs,
                scope_attributes=scope_attrs,
                attributes=attrs,
                events=list(sp.get("events") or []),
                links=list(sp.get("links") or []),
                raw_span=dict(sp),
            )
        )

    return _backfill_session_ids(raw_items, trace_explicit_sid)


@reject_malformed
def extract_otel_log_records(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    content_type: str | None = None,
    limits: OtlpLimits | None = None,
) -> list[OtelLogRecord]:
    """Decodes an OTLP logs payload into normalized `OtelLogRecord` rows for `otel_logs`."""
    decoded = decode_otlp_logs_payload(payload, content_type=content_type, limits=limits)
    raw_items: list[OtelLogRecord] = []
    trace_explicit_sid: dict[str, str] = {}

    for (
        res_attrs,
        service_name,
        scope_name,
        scope_ver,
        scope_attrs,
        rec,
    ) in _iter_resource_scope_items(
        decoded,
        resource_key="resource_logs",
        scope_key="scope_logs",
        item_key="log_records",
    ):
        attrs = dict(rec.get("attributes") or {})
        body = rec.get("body")
        body_map = extract_details_payload(body)
        trace_id = str(rec.get("trace_id") or "")
        span_id = str(rec.get("span_id") or "")
        t_ns = parse_nano_int(rec.get("time_unix_nano"))
        obs_ns = parse_nano_int(rec.get("observed_time_unix_nano"))
        ev_name = str(
            rec.get("event_name")
            or attrs.get("event.name")
            or attrs.get("gcp.label.event.name")
            or attrs.get("gen_ai.event.name")
            or ""
        )
        sev_num = safe_int(rec.get("severity_number"), default=0)
        sev_txt = str(rec.get("severity_text") or "")

        explicit_sid = extract_explicit_session_id(attrs, body_map, scope_attrs, res_attrs)
        if explicit_sid and trace_id and trace_id not in trace_explicit_sid:
            trace_explicit_sid[trace_id] = explicit_sid

        dedup_payload = {
            "trace_id": trace_id,
            "span_id": span_id,
            "time_unix_nano": t_ns,
            "observed_time_unix_nano": obs_ns,
            "event_name": ev_name,
            "severity_number": sev_num,
            "severity_text": sev_txt,
            "service_name": service_name or "",
            "scope_name": scope_name or "",
            "scope_version": scope_ver or "",
            "resource_attributes": res_attrs,
            "scope_attributes": scope_attrs,
            "body": body,
            "attributes": attrs,
        }
        log_id = hashlib.sha256(
            json.dumps(dedup_payload, sort_keys=True, ensure_ascii=False, default=str).encode(
                "utf-8"
            )
        ).hexdigest()

        raw_items.append(
            OtelLogRecord(
                log_id=log_id,
                trace_id=trace_id,
                span_id=span_id,
                session_id=explicit_sid,
                service_name=service_name,
                scope_name=scope_name,
                scope_version=scope_ver,
                event_name=ev_name,
                severity_number=sev_num,
                severity_text=sev_txt,
                time_unix_nano=t_ns,
                observed_time_unix_nano=obs_ns,
                resource_attributes=res_attrs,
                scope_attributes=scope_attrs,
                attributes=attrs,
                body=body,
                raw_log=dict(rec),
            )
        )

    return _backfill_session_ids(raw_items, trace_explicit_sid)

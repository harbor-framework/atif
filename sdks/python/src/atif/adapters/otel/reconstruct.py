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

"""Reconstruction & ATIF-B translation of staged `otel_spans` and `otel_logs` rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters.otel.records import OtelLogRecord, OtelSpanRecord

from .parse.session import extract_explicit_session_id
from .translator import OtlpAtifTranslator, consolidate_otlp_events_to_bundles
from .wire.limits import OtlpLimits, reject_malformed


def _status_code_str_to_int(code_str: str | None) -> int:
    if not code_str:
        return 0
    up = code_str.strip().upper()
    if up in ("OK", "STATUS_CODE_OK", "1"):
        return 1
    if up in ("ERROR", "STATUS_CODE_ERROR", "2"):
        return 2
    return 0


def _wrap_staged_entry(
    *,
    resource_attrs: Mapping[str, Any] | None,
    scope_name: str | None,
    scope_version: str | None,
    scope_attributes: Mapping[str, Any] | None,
    scope_items_key: str,
    entry: dict[str, Any],
) -> dict[str, Any]:
    return {
        "resource": {"attributes": dict(resource_attrs or {})},
        scope_items_key.replace("spans", "scope_spans").replace("log_records", "scope_logs"): [
            {
                "scope": {
                    "name": scope_name or "",
                    "version": scope_version or "",
                    "attributes": dict(scope_attributes or {}),
                },
                scope_items_key: [entry],
            }
        ],
    }


def reconstruct_otlp_requests_from_staged(
    spans: Sequence[OtelSpanRecord],
    logs: Sequence[OtelLogRecord],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Rebuilds normalized OTLP `traces` and `logs` dicts from staged warehouse rows."""
    traces_req: dict[str, Any] | None = None
    if spans:
        rs_list: list[dict[str, Any]] = []
        for sp in spans:
            attrs = dict(sp.attributes or {})
            if sp.session_id and not extract_explicit_session_id(
                attrs, sp.scope_attributes, sp.resource_attributes
            ):
                attrs["gen_ai.conversation.id"] = sp.session_id
            raw_sp = dict(sp.raw_span or {})
            span_dict = {
                "trace_id": sp.trace_id,
                "span_id": sp.span_id,
                "trace_state": str(raw_sp.get("trace_state") or ""),
                "parent_span_id": sp.parent_span_id,
                "name": sp.span_name,
                "kind": raw_sp.get("kind", sp.span_kind or 0),
                "start_time_unix_nano": sp.start_time_unix_nano,
                "end_time_unix_nano": sp.end_time_unix_nano,
                "attributes": attrs,
                "events": list(sp.events or []),
                "links": list(sp.links or []),
                "status": {
                    "code": _status_code_str_to_int(sp.status_code),
                    "message": sp.status_message or "",
                },
            }
            rs_list.append(
                _wrap_staged_entry(
                    resource_attrs=sp.resource_attributes,
                    scope_name=sp.scope_name,
                    scope_version=sp.scope_version,
                    scope_attributes=sp.scope_attributes,
                    scope_items_key="spans",
                    entry=span_dict,
                )
            )
        traces_req = {"resource_spans": rs_list}

    logs_req: dict[str, Any] | None = None
    if logs:
        rl_list: list[dict[str, Any]] = []
        for rec in logs:
            attrs = dict(rec.attributes or {})
            if rec.session_id and not extract_explicit_session_id(
                attrs, rec.scope_attributes, rec.resource_attributes
            ):
                attrs["gen_ai.conversation.id"] = rec.session_id
            rec_dict = {
                "time_unix_nano": rec.time_unix_nano,
                "observed_time_unix_nano": rec.observed_time_unix_nano,
                "severity_number": rec.severity_number,
                "severity_text": rec.severity_text,
                "body": rec.body,
                "attributes": attrs,
                "trace_id": rec.trace_id,
                "span_id": rec.span_id,
                "event_name": rec.event_name,
            }
            rl_list.append(
                _wrap_staged_entry(
                    resource_attrs=rec.resource_attributes,
                    scope_name=rec.scope_name,
                    scope_version=rec.scope_version,
                    scope_attributes=rec.scope_attributes,
                    scope_items_key="log_records",
                    entry=rec_dict,
                )
            )
        logs_req = {"resource_logs": rl_list}

    return traces_req, logs_req


@reject_malformed
def translate_staged_otel_to_bundles(
    spans: Sequence[OtelSpanRecord],
    logs: Sequence[OtelLogRecord],
    *,
    self_contained: bool = False,
    limits: OtlpLimits | None = None,
) -> list[dict[str, Any]]:
    """Translates correlated staged `otel_spans` + `otel_logs` rows into ATIF-B bundle dicts."""
    traces_req, logs_req = reconstruct_otlp_requests_from_staged(spans, logs)
    if traces_req is None and logs_req is None:
        return []
    events = OtlpAtifTranslator().translate(traces=traces_req, logs=logs_req, limits=limits)
    if not events:
        return []
    return consolidate_otlp_events_to_bundles(events, self_contained=self_contained)

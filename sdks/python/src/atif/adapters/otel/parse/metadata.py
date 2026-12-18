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

"""Structured `ErrorInfo`, runtime environments, and `gen_ai.evaluation.result` extraction."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import ns_to_rfc3339

from ..wire.json_norm import parse_nano_int
from .classify import log_event_name
from .errors import (
    ERROR_FINISH_REASONS,
    DescendantError,
    build_error_info,
    concrete_error_message,
    error_info_category,
    extract_grpc_status_code,
    extract_http_status_code,
    extract_log_error_message,
    extract_span_error_info,
    extract_span_exception,
    infer_error_category,
    is_error_finish_reason,
    is_explicit_ok_status,
    is_span_error,
)
from .messages import extract_details_payload
from .reasoning import OTEL_EXT_NS
from .salvage import attr_float, attr_str, decode_payload
from .span_model import OtelSpan, ParsedOtelLogRecord

__all__ = [
    "ERROR_FINISH_REASONS",
    "DescendantError",
    "build_environment_definitions",
    "build_error_info",
    "collect_evaluations",
    "concrete_error_message",
    "error_info_category",
    "extract_grpc_status_code",
    "extract_http_status_code",
    "extract_log_error_message",
    "extract_span_error_info",
    "extract_span_exception",
    "infer_error_category",
    "is_error_finish_reason",
    "is_explicit_ok_status",
    "is_span_error",
]


def build_environment_definitions(
    sp: OtelSpan,
    *,
    cwd: str = "",
) -> list[dict[str, Any]] | None:
    """Builds ATIF v2.0 `environments[]` from span/resource runtime attributes.

    Returns:
        Single-element environment list, or None when no environment attributes are present.
    """
    env: dict[str, Any] = {}
    if cwd:
        env["cwd"] = cwd
    os_type = attr_str(sp.resource_attrs, ("os.type",))
    if os_type:
        env["os"] = os_type
    env_ext: dict[str, Any] = {}
    for src, dst in (
        ("cloud.platform", "platform"),
        ("cloud.region", "region"),
        ("service.name", "service_name"),
    ):
        val = attr_str(sp.resource_attrs, (src,))
        if val:
            env_ext[dst] = val
    if env_ext:
        env["name"] = env_ext.get("service_name") or env_ext.get("platform") or "otel"
        env["extensions"] = {OTEL_EXT_NS: env_ext}
    return [env] if env else None


def _extract_evaluation_entry(
    attrs: Mapping[str, Any],
    body_map: Mapping[str, Any],
    span_id: str,
    ts_ns: int,
) -> dict[str, Any] | None:
    entry: dict[str, Any] = {}
    name = attr_str(attrs, ("gen_ai.evaluation.name", "name")) or attr_str(
        body_map, ("gen_ai.evaluation.name", "name")
    )
    if name:
        entry["name"] = name
    score = attr_float(attrs, ("gen_ai.evaluation.score.value", "score_value"))
    if score is None:
        score = attr_float(body_map, ("gen_ai.evaluation.score.value", "score_value"))
    if score is not None:
        entry["score_value"] = score
    label = attr_str(attrs, ("gen_ai.evaluation.score.label", "score_label")) or attr_str(
        body_map, ("gen_ai.evaluation.score.label", "score_label")
    )
    if label:
        entry["score_label"] = label
    expl = attr_str(attrs, ("gen_ai.evaluation.explanation", "explanation")) or attr_str(
        body_map, ("gen_ai.evaluation.explanation", "explanation")
    )
    if expl:
        entry["explanation"] = expl
    err_t = attr_str(attrs, ("error.type",)) or attr_str(body_map, ("error.type",))
    if err_t:
        entry["error_type"] = err_t
    rid = attr_str(attrs, ("gen_ai.response.id", "ai.response.id")) or attr_str(
        body_map, ("gen_ai.response.id", "ai.response.id")
    )
    if rid:
        entry["response_id"] = rid
    if span_id:
        entry["span_id"] = span_id
    if ts_ns > 0:
        entry["timestamp"] = ns_to_rfc3339(ts_ns)
    return entry or None


def collect_evaluations(
    logs: Sequence[ParsedOtelLogRecord],
    spans: Sequence[OtelSpan] = (),
) -> list[dict[str, Any]]:
    """Extracts `gen_ai.evaluation.result` entries from log records and span events."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        fp = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
        if fp not in seen:
            seen.add(fp)
            out.append(entry)

    for rec in logs:
        if log_event_name(rec) != "gen_ai.evaluation.result":
            continue
        body_map = extract_details_payload(rec.body)
        _add(_extract_evaluation_entry(rec.attrs, body_map, rec.span_id, rec.time_ns))
    for sp in spans:
        for ev in sp.events:
            if ev.get("name") != "gen_ai.evaluation.result":
                continue
            raw_ev_attrs = ev.get("attributes")
            ev_attrs: Mapping[str, Any] = raw_ev_attrs if isinstance(raw_ev_attrs, Mapping) else {}
            body_dec = decode_payload(ev_attrs.get("gen_ai.event.content"))
            body_map = (
                dict(body_dec.value)
                if (body_dec is not None and isinstance(body_dec.value, Mapping))
                else {}
            )
            _add(
                _extract_evaluation_entry(
                    ev_attrs, body_map, sp.span_id, parse_nano_int(ev.get("time_unix_nano"))
                )
            )
    return out

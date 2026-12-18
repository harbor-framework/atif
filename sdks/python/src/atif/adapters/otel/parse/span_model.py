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

"""Internal span/log models, flattening, and deduplication."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from atif.adapters._common._helpers import ns_to_rfc3339

from ..wire.json_norm import parse_nano_int
from .salvage import attr_str

LLM_SIGNAL_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.request.model",
    "gen_ai.response.model",
    "llm.model_name",
    "ai.model.id",
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.input.messages_ref",
    "gen_ai.output.messages_ref",
    "gcp.vertex.agent.llm_request",
    "gcp.vertex.agent.llm_response",
    "pydantic_ai.all_messages_events",
    "all_messages_events",
)
INFERENCE_SPAN_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "gen_ai.client.inference.operation.details",
        "gen_ai.system.message",
        "gen_ai.user.message",
        "gen_ai.assistant.message",
        "gen_ai.tool.message",
        "gen_ai.choice",
        "gen_ai.content.prompt",
        "gen_ai.content.completion",
    }
)


@dataclass
class ParsedOtelLogRecord:
    """Internal normalized representation of an OTLP log record."""

    trace_id: str
    span_id: str
    time_ns: int
    ts: str
    event_name: str
    body: Any
    attrs: dict[str, Any]
    resource_attrs: dict[str, Any]
    scope_name: str
    severity_number: Any = 0
    severity_text: str = ""
    index: int = 0
    scope_attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class OtelSpan:
    """Internal normalized representation of an OTLP span with correlated logs."""

    trace_id: str
    span_id: str
    parent_span_id: str
    name: str
    kind: Any
    start_ns: int
    end_ns: int
    start_ts: str
    end_ts: str
    resource_attrs: dict[str, Any]
    scope_name: str
    scope_version: str
    attrs: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    links: list[dict[str, Any]] = field(default_factory=list)
    status_code: Any = 0
    status_message: str = ""
    has_end_time: bool = False
    logs: list[ParsedOtelLogRecord] = field(default_factory=list)
    scope_attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class TrajectoryState:
    """Per-trajectory incremental state tracked during ATIF-E emission."""

    trajectory_id: str
    session_id: str
    agent_name: str
    started: bool = False
    env_name: str | None = None
    last_step_event_id: str | None = None
    seen_system_hash: str | None = None
    seen_msg_fingerprints: list[str] = field(default_factory=list)
    call_to_action_id: dict[str, str] = field(default_factory=dict)
    trace_call_to_action_id: dict[tuple[str, str], str] = field(default_factory=dict)
    used_action_ids: set[str] = field(default_factory=set)
    completed_action_ids: set[str] = field(default_factory=set)
    trace_ids: list[str] = field(default_factory=list)
    trace_id_set: set[str] = field(default_factory=set)
    otel_ext: dict[str, Any] | None = None
    status: str | None = None
    error: dict[str, Any] | None = None

    def register_call_action(self, call_id: str, action_id: str, trace_id: str = "") -> None:
        """Records a provider tool-call or span ID mapping both globally and per trace."""
        self.call_to_action_id[call_id] = action_id
        if trace_id:
            self.trace_call_to_action_id[(trace_id, call_id)] = action_id

    def resolve_call_action(self, call_id: str, trace_id: str = "") -> str | None:
        """Resolves `call_id` within `trace_id` first, falling back to the trajectory-wide map."""
        if not call_id:
            return None
        if trace_id and (scoped := self.trace_call_to_action_id.get((trace_id, call_id))):
            return scoped
        return self.call_to_action_id.get(call_id)


def flatten_spans(req: Mapping[str, Any]) -> list[OtelSpan]:
    """Flattens a decoded `ExportTraceServiceRequest` dict into `OtelSpan` items."""
    spans: list[OtelSpan] = []
    for rs in req.get("resource_spans") or []:
        if not isinstance(rs, Mapping):
            continue
        res = rs.get("resource") or {}
        res_attrs = dict(res.get("attributes") or {})
        for ss in rs.get("scope_spans") or []:
            if not isinstance(ss, Mapping):
                continue
            scope = ss.get("scope") or {}
            scope_name = str(scope.get("name") or "")
            scope_version = str(scope.get("version") or "")
            scope_attrs = dict(scope.get("attributes") or {})
            for sp in ss.get("spans") or []:
                if not isinstance(sp, Mapping):
                    continue
                raw_start_ns = parse_nano_int(sp.get("start_time_unix_nano"))
                raw_end_ns = parse_nano_int(sp.get("end_time_unix_nano"))
                start_ns = raw_start_ns or raw_end_ns
                end_ns = max(raw_end_ns, start_ns)
                start_ts = ns_to_rfc3339(start_ns)
                end_ts = start_ts if end_ns == start_ns else ns_to_rfc3339(end_ns)
                status = sp.get("status") or {}
                spans.append(
                    OtelSpan(
                        trace_id=str(sp.get("trace_id") or ""),
                        span_id=str(sp.get("span_id") or ""),
                        parent_span_id=str(sp.get("parent_span_id") or ""),
                        name=str(sp.get("name") or ""),
                        kind=sp.get("kind", 0),
                        start_ns=start_ns,
                        end_ns=end_ns,
                        start_ts=start_ts,
                        end_ts=end_ts,
                        resource_attrs=res_attrs,
                        scope_name=scope_name,
                        scope_version=scope_version,
                        attrs=dict(sp.get("attributes") or {}),
                        events=list(sp.get("events") or []),
                        links=list(sp.get("links") or []),
                        status_code=status.get("code", 0),
                        status_message=str(status.get("message") or ""),
                        has_end_time=raw_end_ns > 0,
                        scope_attrs=scope_attrs,
                    )
                )
    return spans


def dedupe_spans(spans: list[OtelSpan]) -> list[OtelSpan]:
    """Keeps the first span per `(trace_id, span_id)`; spans without an id are kept."""
    seen: set[tuple[str, str]] = set()
    out: list[OtelSpan] = []
    for sp in spans:
        if sp.span_id:
            key = (sp.trace_id, sp.span_id)
            if key in seen:
                continue
            seen.add(key)
        out.append(sp)
    return out


def flatten_logs(req: Mapping[str, Any]) -> list[ParsedOtelLogRecord]:
    """Flattens a decoded `ExportLogsServiceRequest` dict into `ParsedOtelLogRecord` items."""
    records: list[ParsedOtelLogRecord] = []
    idx = 0
    for rl in req.get("resource_logs") or []:
        if not isinstance(rl, Mapping):
            continue
        res = rl.get("resource") or {}
        res_attrs = dict(res.get("attributes") or {})
        for sl in rl.get("scope_logs") or []:
            if not isinstance(sl, Mapping):
                continue
            scope = sl.get("scope") or {}
            scope_name = str(scope.get("name") or "")
            scope_attrs = dict(scope.get("attributes") or {})
            for rec in sl.get("log_records") or []:
                if not isinstance(rec, Mapping):
                    continue
                t_ns = parse_nano_int(rec.get("time_unix_nano")) or parse_nano_int(
                    rec.get("observed_time_unix_nano")
                )
                attrs = dict(rec.get("attributes") or {})
                event_name = (
                    str(rec.get("event_name") or "")
                    or attr_str(attrs, ("event.name", "gcp.label.event.name", "gen_ai.event.name"))
                    or ""
                )
                records.append(
                    ParsedOtelLogRecord(
                        trace_id=str(rec.get("trace_id") or ""),
                        span_id=str(rec.get("span_id") or ""),
                        time_ns=t_ns,
                        ts=ns_to_rfc3339(t_ns),
                        event_name=event_name,
                        body=rec.get("body"),
                        attrs=attrs,
                        resource_attrs=res_attrs,
                        scope_name=scope_name,
                        severity_number=rec.get("severity_number", 0),
                        severity_text=str(rec.get("severity_text") or ""),
                        index=idx,
                        scope_attrs=scope_attrs,
                    )
                )
                idx += 1
    return records

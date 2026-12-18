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

"""Top-level OTLP trace/log -> ATIF-E translator and public entry points."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from atif.adapters._common.events import consolidate_events

from .emit.emit_logs import emit_standalone_logs
from .parse.span_model import OtelSpan, TrajectoryState, dedupe_spans, flatten_logs, flatten_spans
from .trace_runner import correlate_logs_with_spans, translate_single_trace
from .wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from .wire.json_norm import approx_serialized_size
from .wire.limits import DEFAULT_OTLP_LIMITS, OtlpLimitError, OtlpLimits, reject_malformed


class OtlpAtifTranslator:
    """Translates decoded OTLP traces & GenAI logs into ATIF v2.0 `ATIF-E` events."""

    @reject_malformed
    def translate(
        self,
        *,
        traces: Mapping[str, Any] | None = None,
        logs: Mapping[str, Any] | None = None,
        session_id_override: str | None = None,
        agent_name_override: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> list[dict[str, Any]]:
        """Translates decoded traces and logs into ATIF-E event dicts.

        Raises `OtlpLimitError` when the events would be more than
        `max_translation_amplification` times the size of the input (and above
        `min_translation_output_budget_bytes`).
        """
        events = self._translate(
            traces=traces,
            logs=logs,
            session_id_override=session_id_override,
            agent_name_override=agent_name_override,
        )
        if events:
            lim = limits or DEFAULT_OTLP_LIMITS
            out_bytes = approx_serialized_size(events)
            if out_bytes > lim.min_translation_output_budget_bytes:
                budget_bytes = max(
                    lim.min_translation_output_budget_bytes,
                    lim.max_translation_amplification * approx_serialized_size(traces, logs),
                )
                if out_bytes > budget_bytes:
                    raise OtlpLimitError(
                        f"OTLP translation output exceeds {budget_bytes} bytes "
                        f"({lim.max_translation_amplification}x the input)"
                    )
        return events

    def _translate(
        self,
        *,
        traces: Mapping[str, Any] | None,
        logs: Mapping[str, Any] | None,
        session_id_override: str | None,
        agent_name_override: str | None,
    ) -> list[dict[str, Any]]:
        spans = dedupe_spans(flatten_spans(traces)) if traces else []
        log_records = flatten_logs(logs) if logs else []
        standalone_logs = correlate_logs_with_spans(spans, log_records)

        events: list[dict[str, Any]] = []
        ev_counter = 0

        def next_event_id(prefix: str) -> str:
            nonlocal ev_counter
            ev_counter += 1
            return f"{prefix}-{ev_counter}"

        traces_by_id: dict[str, list[OtelSpan]] = {}
        for sp in spans:
            tid = sp.trace_id or f"trace-{len(traces_by_id) + 1}"
            traces_by_id.setdefault(tid, []).append(sp)

        known_trajs: dict[str, TrajectoryState] = {}
        trace_session_ids: dict[str, str] = {}
        ordered_traces = sorted(
            traces_by_id.items(),
            key=lambda item: (
                min((sp.start_ns for sp in item[1] if sp.start_ns > 0), default=1 << 63),
                item[0],
            ),
        )
        for trace_id, trace_spans in ordered_traces:
            trace_session_ids[trace_id] = translate_single_trace(
                trace_id=trace_id,
                trace_spans=trace_spans,
                known_trajs=known_trajs,
                events=events,
                next_event_id=next_event_id,
                session_id_override=session_id_override,
                agent_name_override=agent_name_override,
            )

        if standalone_logs:
            emit_standalone_logs(
                logs=standalone_logs,
                known_trajs=known_trajs,
                events=events,
                next_event_id=next_event_id,
                session_id_override=session_id_override,
                agent_name_override=agent_name_override,
                initial_trace_sessions=trace_session_ids,
            )
        return _fill_missing_action_names(events)


@reject_malformed
def translate_otlp_traces_to_atif_events(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    logs: bytes | bytearray | str | Mapping[str, Any] | None = None,
    content_type: str | None = None,
    logs_content_type: str | None = None,
    session_id_override: str | None = None,
    agent_name_override: str | None = None,
    limits: OtlpLimits | None = None,
) -> list[dict[str, Any]]:
    """Translates an OTLP trace (and optional logs) payload to ATIF-E events."""
    decoded_traces = decode_otlp_traces_payload(payload, content_type=content_type, limits=limits)
    decoded_logs = (
        decode_otlp_logs_payload(logs, content_type=logs_content_type, limits=limits)
        if logs is not None
        else None
    )
    return OtlpAtifTranslator().translate(
        traces=decoded_traces,
        logs=decoded_logs,
        session_id_override=session_id_override,
        agent_name_override=agent_name_override,
        limits=limits,
    )


@reject_malformed
def translate_otlp_logs_to_atif_events(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    content_type: str | None = None,
    session_id_override: str | None = None,
    agent_name_override: str | None = None,
    limits: OtlpLimits | None = None,
) -> list[dict[str, Any]]:
    """Translates an OTLP `ExportLogsServiceRequest` payload to ATIF-E events."""
    decoded_logs = decode_otlp_logs_payload(payload, content_type=content_type, limits=limits)
    return OtlpAtifTranslator().translate(
        traces=None,
        logs=decoded_logs,
        session_id_override=session_id_override,
        agent_name_override=agent_name_override,
        limits=limits,
    )


def _fill_missing_action_names(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    declared: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for ev in events:
        payload = ev.get("event")
        if not isinstance(payload, Mapping):
            out.append(ev)
            continue
        traj_id = str(ev.get("trajectory_id") or "")
        step = payload.get("step")
        if isinstance(step, Mapping):
            for act in step.get("actions") or ():
                if isinstance(act, Mapping) and act.get("action_id"):
                    declared.add((traj_id, str(act["action_id"])))
        act = payload.get("action")
        if isinstance(act, Mapping):
            aid = str(act.get("action_id") or "")
            if aid and (traj_id, aid) not in declared and not act.get("name"):
                patched = {
                    **act,
                    "type": act.get("type") or "tool",
                    "name": act.get("type") or "tool_output",
                }
                ev = {**ev, "event": {**payload, "action": patched}}
            if aid:
                declared.add((traj_id, aid))
        out.append(ev)
    return out


def consolidate_otlp_events_to_bundles(
    events: Iterable[dict[str, Any]],
    *,
    self_contained: bool = False,
) -> list[dict[str, Any]]:
    """Consolidate multi-session OTLP ATIF-E events into one bundle dict per session."""
    by_session: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        by_session.setdefault(str(ev.get("session_id") or ""), []).append(ev)
    bundles: list[dict[str, Any]] = []
    for sess_events in by_session.values():
        if not any(ev.get("type") != "extension" for ev in sess_events):
            continue
        doc = consolidate_events(
            _fill_missing_action_names(sess_events),
            bundle=True,
            self_contained=self_contained,
        )
        bundles.append(
            doc.model_dump(mode="json", exclude_none=True) if hasattr(doc, "model_dump") else doc
        )
    return bundles


@reject_malformed
def translate_otlp_traces(
    payload: bytes | bytearray | str | Mapping[str, Any],
    *,
    logs: bytes | bytearray | str | Mapping[str, Any] | None = None,
    content_type: str | None = None,
    logs_content_type: str | None = None,
    session_id_override: str | None = None,
    agent_name_override: str | None = None,
    self_contained: bool = False,
    limits: OtlpLimits | None = None,
) -> list[dict[str, Any]]:
    """Translates OTLP trace/log payloads into consolidated `TrajectoryBundle` dicts."""
    events = translate_otlp_traces_to_atif_events(
        payload,
        logs=logs,
        content_type=content_type,
        logs_content_type=logs_content_type,
        session_id_override=session_id_override,
        agent_name_override=agent_name_override,
        limits=limits,
    )
    return consolidate_otlp_events_to_bundles(events, self_contained=self_contained)

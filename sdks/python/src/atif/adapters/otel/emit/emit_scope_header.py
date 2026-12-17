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

"""ATIF v2.0 trajectory header patch builder for carved OTel agent scopes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..graph.hop import Hop
from ..graph.scope import ScopeMap
from ..parse.classify import SpanKind, classify_span, extract_tool_call_id
from ..parse.metadata import build_environment_definitions, extract_span_error_info
from ..parse.reasoning import OTEL_EXT_NS
from ..parse.semconv import build_agent_meta_from_spans, build_trajectory_status_fields
from ..parse.span_model import OtelSpan, TrajectoryState


def _resolve_scope_status_fields(
    scope_spans: Sequence[OtelSpan], gov_span: OtelSpan
) -> dict[str, Any]:
    status_span = next(
        (
            sp
            for sp in scope_spans
            if classify_span(sp) == SpanKind.AGENT and extract_span_error_info(sp)
        ),
        gov_span,
    )
    return build_trajectory_status_fields(status_span)


def record_started_scope_state(
    t_state: TrajectoryState,
    *,
    trace_id: str,
    header_patch: Mapping[str, Any],
    env_name: str | None = None,
) -> None:
    """Seeds incremental trajectory metadata after emitting the initial header patch."""
    t_state.env_name = env_name
    exts = header_patch.get("extensions")
    raw_ext = exts.get(OTEL_EXT_NS) if isinstance(exts, Mapping) else None
    t_state.otel_ext = raw_ext if isinstance(raw_ext, dict) else None
    t_state.trace_ids = [trace_id] if trace_id else []
    t_state.trace_id_set = {trace_id} if trace_id else set()
    if header_patch.get("status") is not None:
        t_state.status = str(header_patch["status"])
    if isinstance(header_patch.get("error"), Mapping):
        t_state.error = dict(header_patch["error"])


def record_trace_id(t_state: TrajectoryState, trace_id: str) -> None:
    """Appends an unseen `trace_id` and updates the initial header extension in place."""
    if not trace_id or trace_id in t_state.trace_id_set:
        return
    t_state.trace_id_set.add(trace_id)
    t_state.trace_ids.append(trace_id)
    if t_state.otel_ext is not None:
        t_state.otel_ext["trace_id"] = t_state.trace_ids[0]
        if len(t_state.trace_ids) > 1:
            t_state.otel_ext["trace_ids"] = t_state.trace_ids


def build_scope_continuation_patch(
    *,
    t_state: TrajectoryState,
    trace_id: str,
    gov_span: OtelSpan,
    scope_spans: Sequence[OtelSpan],
) -> dict[str, Any] | None:
    """Updates `trace_ids` in place and returns a patch when status or error changes."""
    record_trace_id(t_state, trace_id)
    patch: dict[str, Any] = {}
    status_fields = _resolve_scope_status_fields(scope_spans, gov_span)
    new_status = status_fields.get("status")
    new_error = status_fields.get("error")
    if (
        new_status is not None
        and new_status != t_state.status
        and t_state.status != "failed"
        and (t_state.error is None or new_status in ("failed", "cancelled"))
    ):
        patch["status"] = new_status
        t_state.status = new_status
    if (
        new_error is not None
        and t_state.error is None
        and t_state.status
        in (
            "failed",
            "cancelled",
        )
    ):
        patch["error"] = new_error
        t_state.error = dict(new_error) if isinstance(new_error, Mapping) else None
    return patch or None


def build_scope_header_patch(  # noqa: PLR0913 - structured trajectory header builder
    *,
    trace_id: str,
    scope_idx: int,
    gov_span: OtelSpan,
    scope_spans: Sequence[OtelSpan],
    scope_hops: Sequence[Hop],
    scopes: ScopeMap,
    root_traj_id: str,
    agent_name: str,
    known_trajs: Mapping[str, TrajectoryState],
    action_of_tool: Mapping[str, tuple[str, dict[str, Any]]],
    cwd: str,
    step_event_of_tool: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Builds the ATIF v2.0 trajectory header patch and default environment name for a scope."""
    agent_meta = build_agent_meta_from_spans(
        agent_name, gov_span, scope_spans, check_resource_agent_id=(scope_idx == 0)
    )
    sys_text = next((h.content.system_text for h in scope_hops if h.content.system_text), None)
    if sys_text:
        agent_meta["system_instructions"] = sys_text
    otel_ext: dict[str, Any] = {"trace_id": trace_id}
    if gov_span.resource_attrs.get("service.name"):
        otel_ext["service_name"] = gov_span.resource_attrs["service.name"]
    if gov_span.scope_name or gov_span.scope_version:
        otel_ext["instrumentation_scope"] = {
            "name": gov_span.scope_name,
            "version": gov_span.scope_version,
        }
    patch: dict[str, Any] = {"agent": agent_meta, "extensions": {OTEL_EXT_NS: otel_ext}}
    envs = build_environment_definitions(gov_span, cwd=cwd)
    env_name: str | None = None
    if envs:
        patch["environments"] = envs
        env_name = envs[0].get("name")
    patch.update(_resolve_scope_status_fields(scope_spans, gov_span))

    if scope_idx > 0:
        sc = scopes.scopes[scope_idx]
        p_idx = sc.parent if sc.parent is not None else 0
        parent_tid = scopes.trajectory_id(root_traj_id, p_idx)
        patch["parent_trajectory_id"] = parent_tid
        patch["parent_reason"] = "subagent"
        parent_aid: str | None = None
        if sc.parent_tool is not None:
            linked = action_of_tool.get(sc.parent_tool.span_id)
            parent_aid = (
                linked[0]
                if linked is not None
                else (
                    extract_tool_call_id(sc.parent_tool.attrs)
                    or f"otel-tool-{sc.parent_tool.span_id}"
                )
            )
        elif sc.invoke is not None and sc.invoke.span_id in action_of_tool:
            parent_aid = action_of_tool[sc.invoke.span_id][0]
        if parent_aid:
            patch["parent_action_id"] = parent_aid
        if sc.parent_tool is None:
            spawn_eid = (
                step_event_of_tool.get(sc.invoke.span_id)
                if (step_event_of_tool is not None and sc.invoke is not None)
                else None
            )
            if spawn_eid:
                patch["parent_event_id"] = spawn_eid
            elif (
                not parent_aid
                and parent_tid in known_trajs
                and known_trajs[parent_tid].last_step_event_id
            ):
                patch["parent_event_id"] = known_trajs[parent_tid].last_step_event_id
    return patch, env_name

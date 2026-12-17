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
    status_span = next(
        (
            sp
            for sp in scope_spans
            if classify_span(sp) == SpanKind.AGENT and extract_span_error_info(sp)
        ),
        gov_span,
    )
    patch.update(build_trajectory_status_fields(status_span))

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

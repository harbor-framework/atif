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

"""ATIF-E step & action emitters for resolved OTel LLM hops."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event

from ..graph.hop import Hop
from ..graph.hop_grouping import timing_span
from ..graph.prompt_index import ScopePromptIndex
from ..graph.scope import ScopeMap
from ..graph.tool_binding import DeclaredToolCall, allocate_action_id
from ..parse.classify import SpanKind
from ..parse.errors import DescendantError, error_info_category, should_clear_cancelled_error
from ..parse.messages import merge_span_details
from ..parse.metadata import extract_span_error_info
from ..parse.metrics import extract_step_metrics
from ..parse.reasoning import OTEL_EXT_NS, redacted_reasoning_part
from ..parse.salvage import attr_str
from ..parse.semconv import extract_model_meta_from_attrs, map_otel_stop_reason
from ..parse.span_model import OtelSpan, TrajectoryState
from .emit_hop_actions import (
    declare_hop_actions,
    declared_exit_code,
    emit_hop_action_completions,
    emit_system_if_changed,
)
from .emit_tool import subagent_delegation_action

__all__ = ["emit_hop_step"]


def _build_hop_extensions(hop: Hop, trace_id: str, capture_state: str | None) -> dict[str, Any]:
    otel_ext: dict[str, Any] = {
        "trace_id": trace_id,
        "span_id": hop.primary.span_id,
        "span_name": hop.primary.name,
    }
    if capture_state:
        otel_ext["capture_state"] = capture_state
    if hop.content.input_source:
        otel_ext["input_source"] = hop.content.input_source
    if hop.content.output_source:
        otel_ext["output_source"] = hop.content.output_source
    if hop.content.truncated:
        otel_ext["truncated"] = list(hop.content.truncated)
    if hop.content.unresolved_refs:
        otel_ext["content_refs"] = dict(hop.content.unresolved_refs)
    return {OTEL_EXT_NS: otel_ext}


def _build_content_and_actions(  # noqa: PLR0913 - structured hop content/action builder
    *,
    hop: Hop,
    declared: Sequence[DeclaredToolCall],
    call_action_ids: Sequence[str],
    extra_refs: Sequence[dict[str, Any]],
    unpaired_children: Sequence[int],
    metrics: Mapping[str, Any] | None,
    timing_end_ts: str,
    scopes: ScopeMap,
    root_traj_id: str,
    t_state: TrajectoryState,
    used_action_ids: set[str],
    action_of_tool: dict[str, tuple[str, dict[str, Any]]],
    cwd: str,
    env_name: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    eff_attrs = hop.content.eff_attrs
    content_parts: list[dict[str, Any]] = []
    has_inline_reasoning = any(
        "reasoning" in p or p.get("type") == "reasoning"
        for m in hop.content.output_msgs
        for p in (m.get("parts") or [])
    )
    if not has_inline_reasoning and metrics and (metrics.get("reasoning_tokens") or 0) > 0:
        content_parts.append(redacted_reasoning_part())

    call_pos = 0
    referenced: set[str] = set()
    for out_msg in hop.content.output_msgs:
        content_parts.extend(out_msg.get("parts") or [])
        for _ in out_msg.get("tool_calls") or []:
            if call_pos < len(call_action_ids):
                aid = call_action_ids[call_pos]
                if aid not in referenced:
                    referenced.add(aid)
                    content_parts.append({"type": "action", "action_id": aid})
            call_pos += 1
    content_parts.extend(extra_refs)

    step_actions: list[dict[str, Any]] = []
    for d in declared:
        if d.call_id:
            t_state.register_call_action(d.call_id, d.action_id, hop.primary.trace_id)
        if d.tool_span is not None and d.tool_span.span_id:
            t_state.register_call_action(d.tool_span.span_id, d.action_id, hop.primary.trace_id)
        decl_attrs = merge_span_details(d.tool_span) if d.tool_span is not None else eff_attrs
        exit_code = declared_exit_code(d.tool_span, decl_attrs)
        canon = canonicalize_action(
            d.name, d.arguments, cwd=cwd, exit_code=exit_code, extra_attrs=decl_attrs
        )
        act_obj: dict[str, Any] = {
            "action_id": d.action_id,
            "type": "tool",
            "name": d.name,
            "arguments": d.arguments,
            "start_time": timing_end_ts,
        }
        if env_name:
            act_obj["environment_name"] = env_name
        if canon is not None:
            act_obj["canonical"] = canon
        step_actions.append(act_obj)

    for c_idx in unpaired_children:
        c_span = scopes.scopes[c_idx].invoke
        if c_span is None:
            continue
        aid = allocate_action_id(f"act_{c_span.span_id}", c_span.span_id, used_action_ids)
        cname = scopes.agent_name(c_idx) or "subagent"
        content_parts.append({"type": "action", "action_id": aid})
        step_actions.append(
            subagent_delegation_action(
                action_id=aid,
                child_trajectory_id=scopes.trajectory_id(root_traj_id, c_idx),
                agent_name=cname,
                child_span=c_span,
            )
        )
        action_of_tool[c_span.span_id] = (aid, {})
    return content_parts, step_actions


def _build_agent_step_dict(  # noqa: PLR0913 - structured hop step builder
    *,
    trace_id: str,
    hop: Hop,
    timing: OtelSpan,
    span_by_id: Mapping[str, OtelSpan],
    t_state: TrajectoryState,
    content_parts: list[dict[str, Any]],
    step_actions: list[dict[str, Any]],
    metrics: Mapping[str, Any] | None,
    descendant_error: DescendantError | None = None,
    compaction: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    eff_attrs = hop.content.eff_attrs
    finish_reason = hop.content.finish_reason or next(
        (str(m["finish_reason"]) for m in hop.content.output_msgs if m.get("finish_reason")),
        None,
    )
    err_info = extract_span_error_info(
        hop.primary,
        eff_attrs=eff_attrs,
        finish_reason=finish_reason,
        child_spans=hop.group[1:],
        descendant_error=descendant_error,
        default_message="LLM span error",
        default_category="llm_error",
    )
    norm_stop = map_otel_stop_reason(
        finish_reason,
        errored=err_info is not None,
        has_actions=bool(step_actions),
        error_category=error_info_category(err_info),
    )
    if norm_stop == "cancelled" and should_clear_cancelled_error(
        hop.primary, eff_attrs, hop.group[1:]
    ):
        err_info = None
    errored = err_info is not None
    capture_state: str | None = None
    if not content_parts and not step_actions:
        if not errored:
            content_parts = [{"text": ""}]
        if hop.content.unresolved_refs:
            capture_state = "offloaded"
        elif hop.primary.parent_span_id and hop.primary.parent_span_id not in span_by_id:
            capture_state = "pending_parent"
        else:
            capture_state = "uncaptured"

    step_dict: dict[str, Any] = {
        "source": "agent",
        "start_time": timing.start_ts,
        "end_time": timing.end_ts,
        "extensions": _build_hop_extensions(hop, trace_id, capture_state),
    }
    model_meta = extract_model_meta_from_attrs(eff_attrs)
    if model_meta:
        step_dict["model"] = model_meta
    sa_s = attr_str(eff_attrs, ("gen_ai.agent.name", "agent.name"))
    if sa_s and sa_s != t_state.agent_name:
        step_dict["agent_name"] = sa_s
    if compaction:
        step_dict["compaction"] = dict(compaction)
    if content_parts:
        step_dict["content"] = content_parts
    if step_actions:
        step_dict["actions"] = step_actions
    if norm_stop:
        step_dict["stop_reason"] = norm_stop
    if metrics:
        step_dict["metrics"] = dict(metrics)
    if err_info is not None:
        step_dict["error"] = err_info
    return step_dict


def emit_hop_step(  # noqa: PLR0913 - structured hop emitter carrying trace/scope context
    *,
    trace_id: str,
    hop: Hop,
    hi: int,
    hops: Sequence[Hop],
    assigned_tools: Sequence[OtelSpan],
    unpaired_children: Sequence[int],
    span_by_id: Mapping[str, OtelSpan],
    scopes: ScopeMap,
    root_traj_id: str,
    t_state: TrajectoryState,
    used_action_ids: set[str],
    action_of_tool: dict[str, tuple[str, dict[str, Any]]],
    lifted_mcp_by_span_id: Mapping[str, Mapping[str, str]],
    cwd: str,
    env_name: str | None,
    next_event_id: Callable[[str], str],
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]],
    nested_tools_by_parent: Mapping[str, Sequence[OtelSpan]],
    prompt_index: ScopePromptIndex,
    hop_pos: int,
    hop_ids_by_scope: Mapping[int, Sequence[int]] | None = None,
    descendant_error: DescendantError | None = None,
    compaction: Mapping[str, Any] | None = None,
    children_map: Mapping[str, Sequence[OtelSpan]] | None = None,
    kind_cache: dict[int, SpanKind] | None = None,
    step_event_of_tool: dict[str, str] | None = None,
) -> str:
    """Emits system (if changed), agent step, and clamped action completion events for one hop."""
    _ = hi
    primary = hop.primary
    timing = timing_span(hop)
    emit_system_if_changed(
        trace_id=trace_id,
        hop=hop,
        t_state=t_state,
        next_event_id=next_event_id,
        out_events=out_events,
    )
    declared, call_action_ids, extra_refs = declare_hop_actions(
        hop, assigned_tools, used_action_ids
    )
    dur_ms = (
        (timing.end_ns - timing.start_ns) / 1_000_000.0
        if timing.has_end_time and timing.end_ns >= timing.start_ns
        else None
    )
    resp_id = (
        attr_str(hop.content.eff_attrs, ("gen_ai.response.id", "llm.response.id", "ai.response.id"))
        or primary.span_id
    )
    metrics = extract_step_metrics(hop.content.eff_attrs, duration_ms=dur_ms, response_id=resp_id)
    content_parts, step_actions = _build_content_and_actions(
        hop=hop,
        declared=declared,
        call_action_ids=call_action_ids,
        extra_refs=extra_refs,
        unpaired_children=unpaired_children,
        metrics=metrics,
        timing_end_ts=timing.end_ts,
        scopes=scopes,
        root_traj_id=root_traj_id,
        t_state=t_state,
        used_action_ids=used_action_ids,
        action_of_tool=action_of_tool,
        cwd=cwd,
        env_name=env_name,
    )
    step_dict = _build_agent_step_dict(
        trace_id=trace_id,
        hop=hop,
        timing=timing,
        span_by_id=span_by_id,
        t_state=t_state,
        content_parts=content_parts,
        step_actions=step_actions,
        metrics=metrics,
        descendant_error=descendant_error,
        compaction=compaction,
    )
    ag_eid = next_event_id(f"otel-ag-{primary.span_id[:8]}")
    out_events.append(
        (
            (primary.start_ns, 1, len(out_events)),
            make_atif_event(
                session_id=t_state.session_id,
                trajectory_id=t_state.trajectory_id,
                event_id=ag_eid,
                timestamp=primary.start_ts,
                response_id=resp_id,
                step=step_dict,
            ),
        )
    )
    t_state.last_step_event_id = ag_eid
    if step_event_of_tool is not None:
        for d in declared:
            if d.tool_span is not None and d.tool_span.span_id:
                step_event_of_tool[d.tool_span.span_id] = ag_eid
        for c_idx in unpaired_children:
            c_span = scopes.scopes[c_idx].invoke
            if c_span is not None and c_span.span_id:
                step_event_of_tool[c_span.span_id] = ag_eid

    emit_hop_action_completions(
        hop=hop,
        hops=hops,
        declared=declared,
        scopes=scopes,
        root_traj_id=root_traj_id,
        t_state=t_state,
        action_of_tool=action_of_tool,
        lifted_mcp_by_span_id=lifted_mcp_by_span_id,
        cwd=cwd,
        env_name=env_name,
        next_event_id=next_event_id,
        out_events=out_events,
        nested_tools_by_parent=nested_tools_by_parent,
        prompt_index=prompt_index,
        hop_pos=hop_pos,
        hop_ids_by_scope=hop_ids_by_scope,
        children_map=children_map,
        kind_cache=kind_cache,
        timing_end_ns=timing.end_ns,
    )
    return ag_eid

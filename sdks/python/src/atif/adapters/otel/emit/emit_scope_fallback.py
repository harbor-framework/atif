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

"""Scope header, user-turn, and model-less/tool-only fallback emitters."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import ns_to_rfc3339
from atif.adapters._common.events import make_atif_event

from ..graph.descendant_errors import find_tool_descendant_error
from ..graph.scope import ScopeMap
from ..graph.tool_binding import allocate_action_id
from ..graph.turns import UserTurn, subagent_fallback_user_turn
from ..parse.classify import SpanKind, extract_tool_call_id, extract_tool_name
from ..parse.errors import error_info_category
from ..parse.messages import merge_span_details
from ..parse.metadata import extract_span_error_info
from ..parse.reasoning import OTEL_EXT_NS
from ..parse.span_model import OtelSpan, TrajectoryState
from .emit_scope_header import build_scope_header_patch
from .emit_tool import build_completed_tool_action, subagent_delegation_action, tool_span_arguments

__all__ = [
    "build_scope_header_patch",
    "emit_modelless_or_tool_only_scope",
    "emit_user_turn",
]


def _title_of(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= 120 else f"{line[:119]}\u2026"


def emit_user_turn(
    *,
    trace_id: str,
    turn: UserTurn,
    t_state: TrajectoryState,
    header_patch: dict[str, Any] | None,
    title_set: list[bool],
    next_event_id: Callable[[str], str],
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]],
) -> None:
    """Emits a user step event and populates the trajectory title from the first opening turn."""
    if (
        not title_set[0]
        and turn.opens_conversation
        and turn.text.strip()
        and header_patch is not None
    ):
        header_patch["title"] = _title_of(turn.text)
        title_set[0] = True
    otel_ext: dict[str, Any] = {"trace_id": trace_id}
    if turn.input_ref:
        otel_ext["content_refs"] = {"gen_ai.input.messages": turn.input_ref}
    ts_str = ns_to_rfc3339(turn.ns)
    eid = next_event_id(f"otel-usr-{turn.key[:8]}")
    out_events.append(
        (
            (turn.ns, 0, len(out_events)),
            make_atif_event(
                session_id=t_state.session_id,
                trajectory_id=t_state.trajectory_id,
                event_id=eid,
                timestamp=ts_str,
                step={
                    "source": "user",
                    "start_time": ts_str,
                    "end_time": ts_str,
                    "content": turn.content,
                    "extensions": {OTEL_EXT_NS: otel_ext},
                },
            ),
        )
    )
    t_state.last_step_event_id = eid


def _build_scope_tool_action(
    *,
    ts: OtelSpan,
    action_id: str,
    child_subagent: tuple[str, str] | None,
    nested_tools_by_parent: Mapping[str, Sequence[OtelSpan]],
    lifted_mcp_by_span_id: Mapping[str, Mapping[str, str]],
    cwd: str,
    env_name: str | None,
    children_map: Mapping[str, Sequence[OtelSpan]] | None,
    kind_cache: dict[int, SpanKind],
) -> tuple[dict[str, Any], dict[str, Any]]:
    tname = extract_tool_name(ts)
    eff_attrs = merge_span_details(ts)
    args = tool_span_arguments(ts, eff_attrs=eff_attrs)
    desc_err = find_tool_descendant_error(ts, children_map, kind_cache) if children_map else None
    act, _ = build_completed_tool_action(
        action_id=action_id,
        tool_name=tname,
        sp=ts,
        eff_attrs=eff_attrs,
        nested=nested_tools_by_parent.get(ts.span_id, ()),
        args_dict=args,
        cwd=cwd,
        lifted_mcp=lifted_mcp_by_span_id.get(ts.span_id),
        child_subagent=child_subagent,
        env_name=env_name,
        descendant_error=desc_err,
    )
    return act, args


def emit_modelless_or_tool_only_scope(  # noqa: PLR0913 - structured scope fallback emitter
    *,
    trace_id: str,
    scope_idx: int,
    agent_span: OtelSpan | None,
    scope_spans: Sequence[OtelSpan],
    scope_tools: Sequence[OtelSpan],
    unpaired_children: Sequence[int],
    all_spans: Sequence[OtelSpan],
    scopes: ScopeMap,
    root_traj_id: str,
    t_state: TrajectoryState,
    header_patch: dict[str, Any] | None,
    title_set: list[bool],
    used_action_ids: set[str],
    action_of_tool: dict[str, tuple[str, dict[str, Any]]],
    lifted_mcp_by_span_id: Mapping[str, Mapping[str, str]],
    cwd: str,
    env_name: str | None,
    next_event_id: Callable[[str], str],
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]],
    nested_tools_by_parent: Mapping[str, Sequence[OtelSpan]],
    children_map: Mapping[str, Sequence[OtelSpan]] | None = None,
    kind_cache: dict[int, SpanKind] | None = None,
    step_event_of_tool: dict[str, str] | None = None,
) -> None:
    """Emits steps for a scope without LLM hops (2-step subagents, routers, or tool-only traces)."""
    cache = kind_cache if kind_cache is not None else {}
    has_children = scopes.has_children(scope_idx)
    if scope_idx > 0 or has_children:
        anchor = agent_span or (
            scope_tools[0] if scope_tools else (scope_spans[0] if scope_spans else None)
        )
        if anchor is None:
            return
        if scope_idx > 0:
            turn = subagent_fallback_user_turn(
                spans=all_spans,
                scopes=scopes,
                scope_idx=scope_idx,
                ns=max(0, anchor.start_ns - 1_000),
                key=anchor.span_id or "sub",
                action_of_tool=action_of_tool,
            )
            emit_user_turn(
                trace_id=trace_id,
                turn=turn,
                t_state=t_state,
                header_patch=header_patch,
                title_set=title_set,
                next_event_id=next_event_id,
                out_events=out_events,
            )
        content: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        for ts in scope_tools:
            cid = extract_tool_call_id(ts.attrs)
            aid = allocate_action_id(cid or f"otel-tool-{ts.span_id}", ts.span_id, used_action_ids)
            child_idx = scopes.child_of_tool(ts.span_id)
            child_sub = (
                (
                    scopes.trajectory_id(root_traj_id, child_idx),
                    scopes.agent_name(child_idx) or extract_tool_name(ts),
                )
                if child_idx is not None
                else None
            )
            act, args = _build_scope_tool_action(
                ts=ts,
                action_id=aid,
                child_subagent=child_sub,
                nested_tools_by_parent=nested_tools_by_parent,
                lifted_mcp_by_span_id=lifted_mcp_by_span_id,
                cwd=cwd,
                env_name=env_name,
                children_map=children_map,
                kind_cache=cache,
            )
            action_of_tool[ts.span_id] = (aid, args)
            content.append({"type": "action", "action_id": aid})
            actions.append(act)
        for c_idx in unpaired_children:
            c_span = scopes.scopes[c_idx].invoke
            if c_span is None:
                continue
            aid = allocate_action_id(f"act_{c_span.span_id}", c_span.span_id, used_action_ids)
            cname = scopes.agent_name(c_idx) or "subagent"
            content.append({"type": "action", "action_id": aid})
            actions.append(
                subagent_delegation_action(
                    action_id=aid,
                    child_trajectory_id=scopes.trajectory_id(root_traj_id, c_idx),
                    agent_name=cname,
                    child_span=c_span,
                )
            )
            action_of_tool[c_span.span_id] = (aid, {})
        if not content and not actions:
            content = [{"text": ""}]
        err_info = extract_span_error_info(anchor, default_message="Agent step failed")
        is_cancelled = error_info_category(err_info) == "cancelled"
        if is_cancelled:
            err_info = None
        stop_reason = (
            "cancelled"
            if is_cancelled
            else ("errored" if err_info is not None else ("tools" if actions else "completed"))
        )
        step_d: dict[str, Any] = {
            "source": "agent",
            "agent_name": t_state.agent_name,
            "start_time": anchor.start_ts,
            "end_time": anchor.end_ts,
            "stop_reason": stop_reason,
            "content": content,
            "extensions": {OTEL_EXT_NS: {"trace_id": trace_id, "span_id": anchor.span_id}},
        }
        if actions:
            step_d["actions"] = actions
        if err_info is not None:
            step_d["error"] = err_info
        eid = next_event_id(f"otel-step-{anchor.span_id[:8]}")
        out_events.append(
            (
                (anchor.start_ns, 1, len(out_events)),
                make_atif_event(
                    session_id=t_state.session_id,
                    trajectory_id=t_state.trajectory_id,
                    event_id=eid,
                    timestamp=anchor.start_ts,
                    step=step_d,
                ),
            )
        )
        t_state.last_step_event_id = eid
        if step_event_of_tool is not None:
            for ts in scope_tools:
                if ts.span_id:
                    step_event_of_tool[ts.span_id] = eid
            for c_idx in unpaired_children:
                c_span = scopes.scopes[c_idx].invoke
                if c_span is not None and c_span.span_id:
                    step_event_of_tool[c_span.span_id] = eid
        return

    for ts in scope_tools:
        cid = extract_tool_call_id(ts.attrs)
        aid = allocate_action_id(cid or f"act-{ts.span_id}", ts.span_id, used_action_ids)
        act, args = _build_scope_tool_action(
            ts=ts,
            action_id=aid,
            child_subagent=None,
            nested_tools_by_parent=nested_tools_by_parent,
            lifted_mcp_by_span_id=lifted_mcp_by_span_id,
            cwd=cwd,
            env_name=env_name,
            children_map=children_map,
            kind_cache=cache,
        )
        action_of_tool[ts.span_id] = (aid, args)
        eid = next_event_id(f"otel-tstep-{ts.span_id[:8]}")
        out_events.append(
            (
                (ts.start_ns, 1, len(out_events)),
                make_atif_event(
                    session_id=t_state.session_id,
                    trajectory_id=t_state.trajectory_id,
                    event_id=eid,
                    timestamp=ts.start_ts,
                    response_id=ts.span_id,
                    step={
                        "source": "agent",
                        "start_time": ts.start_ts,
                        "end_time": ts.end_ts,
                        "stop_reason": "errored" if act.get("errored") else "tools",
                        "content": [{"type": "action", "action_id": aid}],
                        "actions": [act],
                        "extensions": {OTEL_EXT_NS: {"trace_id": trace_id, "span_id": ts.span_id}},
                    },
                ),
            )
        )
        t_state.last_step_event_id = eid
        if step_event_of_tool is not None and ts.span_id:
            step_event_of_tool[ts.span_id] = eid

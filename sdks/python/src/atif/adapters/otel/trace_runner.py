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

"""Per-trace ATIF-E scope orchestration, subagent lineage, and evaluation emission."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from typing import Any

from atif.adapters._common.events import make_atif_event

from .emit.emit_llm import emit_hop_step
from .emit.emit_logs import is_native_atif_log
from .emit.emit_scope_fallback import (
    emit_modelless_or_tool_only_scope,
    emit_user_turn,
)
from .emit.emit_scope_header import (
    build_scope_continuation_patch,
    build_scope_header_patch,
    record_started_scope_state,
)
from .graph.compaction import collect_scope_compactions
from .graph.descendant_errors import find_llm_hop_descendant_error
from .graph.hop_grouping import collect_hops, collect_tool_spans, index_nested_tools
from .graph.mcp_lift import suppress_gateway_mcp_spans
from .graph.prompt_index import ScopePromptIndex
from .graph.scope import ScopeMap
from .graph.tool_binding import bind_scope_tools
from .graph.turns import hop_user_turn
from .parse.classify import SpanKind, classify_span, resolve_agent_name
from .parse.metadata import collect_evaluations
from .parse.reasoning import OTEL_EVAL_EXT_NS, OTEL_EXT_NS
from .parse.session import resolve_cwd, resolve_session_id
from .parse.span_model import OtelSpan, ParsedOtelLogRecord, TrajectoryState


def _emit_system_compaction_step(
    *,
    trace_id: str,
    comp_span: OtelSpan,
    comp_info: dict[str, Any],
    t_state: TrajectoryState,
    next_event_id: Callable[[str], str],
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]],
) -> None:
    step_d: dict[str, Any] = {
        "source": "system",
        "start_time": comp_span.start_ts,
        "end_time": comp_span.end_ts,
        "compaction": dict(comp_info),
        "extensions": {
            OTEL_EXT_NS: {
                "trace_id": trace_id,
                "span_id": comp_span.span_id,
                "span_name": comp_span.name,
            }
        },
    }
    if comp_info.get("summary"):
        step_d["content"] = [{"text": str(comp_info["summary"])}]
    eid = next_event_id(f"otel-cmp-{comp_span.span_id[:8]}")
    out_events.append(
        (
            (comp_span.start_ns, 0, len(out_events)),
            make_atif_event(
                session_id=t_state.session_id,
                trajectory_id=t_state.trajectory_id,
                event_id=eid,
                timestamp=comp_span.start_ts,
                step=step_d,
            ),
        )
    )
    t_state.last_step_event_id = eid


def correlate_logs_with_spans(
    spans: list[OtelSpan], log_records: list[ParsedOtelLogRecord]
) -> list[ParsedOtelLogRecord]:
    """Attaches matching `(trace_id, span_id)` logs onto spans and returns standalone logs.

    Native ATIF-E passthrough logs stay in the standalone stream even when they carry
    a matching `(trace_id, span_id)`, because correlated-span emitters do not process them.
    """
    span_lookup: dict[tuple[str, str], OtelSpan] = {
        (sp.trace_id, sp.span_id): sp for sp in spans if sp.span_id
    }
    standalone_logs: list[ParsedOtelLogRecord] = []
    for rec in log_records:
        key = (rec.trace_id, rec.span_id)
        if rec.span_id and key in span_lookup and not is_native_atif_log(rec):
            span_lookup[key].logs.append(rec)
        else:
            standalone_logs.append(rec)
    return standalone_logs


def translate_single_trace(
    *,
    trace_id: str,
    trace_spans: list[OtelSpan],
    known_trajs: dict[str, TrajectoryState],
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
    session_id_override: str | None,
    agent_name_override: str | None,
) -> str:
    """Translates spans for one OTel `trace_id` into ATIF-E records and returns its `session_id`."""
    sorted_spans = sorted(trace_spans, key=lambda s: (s.start_ns, s.end_ns, s.span_id))
    session_id = session_id_override or resolve_session_id(sorted_spans, trace_id)
    root_traj_id = session_id
    span_by_id = {sp.span_id: sp for sp in sorted_spans if sp.span_id}
    scopes = ScopeMap.build(sorted_spans, span_by_id)
    hops = collect_hops(sorted_spans, span_by_id, scopes)
    all_tools = collect_tool_spans(sorted_spans, span_by_id)

    children_map: dict[str, list[OtelSpan]] = {}
    for sp in sorted_spans:
        pid = sp.parent_span_id if sp.parent_span_id in span_by_id else ""
        children_map.setdefault(pid, []).append(sp)
    span_traj_map = {
        sp.span_id: scopes.trajectory_id(root_traj_id, scopes.of(sp.span_id))
        for sp in sorted_spans
        if sp.span_id
    }
    suppressed_mcp_ids, lifted_mcp_by_span_id = suppress_gateway_mcp_spans(
        sorted_spans, children_map, span_traj_map, root_traj_id
    )
    all_tools = [t for t in all_tools if t.span_id not in suppressed_mcp_ids]
    nested_tools_by_parent = index_nested_tools(sorted_spans, span_by_id)

    spans_by_scope: dict[int, list[OtelSpan]] = {}
    for sp in sorted_spans:
        spans_by_scope.setdefault(scopes.of(sp.span_id), []).append(sp)
    hop_ids_by_scope: dict[int, list[int]] = {}
    for hi, h in enumerate(hops):
        hop_ids_by_scope.setdefault(h.scope, []).append(hi)
    tools_by_scope: dict[int, list[OtelSpan]] = {}
    for t in all_tools:
        tools_by_scope.setdefault(scopes.of(t.span_id), []).append(t)

    action_of_tool: dict[str, tuple[str, dict[str, Any]]] = {}
    step_event_of_tool: dict[str, str] = {}
    kind_cache: dict[int, SpanKind] = {}
    for idx in range(len(scopes.scopes)):
        scope_spans = spans_by_scope.get(idx)
        if not scope_spans:
            continue
        traj_id = scopes.trajectory_id(root_traj_id, idx)
        hop_ids = hop_ids_by_scope.get(idx, [])
        scope_tools = tools_by_scope.get(idx, [])
        unpaired = scopes.unpaired_children(idx)
        agent_span = scopes.scopes[idx].invoke or next(
            (sp for sp in scope_spans if classify_span(sp) == SpanKind.AGENT),
            None,
        )
        gov_span = agent_span or scope_spans[0]
        scope_logs = [rec for sp in scope_spans for rec in sp.logs]
        agent_name = (
            (agent_name_override if idx == 0 else None)
            or scopes.agent_name(idx)
            or resolve_agent_name(scope_spans, scope_logs)
        )
        t_state = known_trajs.get(traj_id)
        if t_state is None:
            t_state = TrajectoryState(
                trajectory_id=traj_id, session_id=session_id, agent_name=agent_name
            )
            known_trajs[traj_id] = t_state

        cwd = resolve_cwd(gov_span.attrs, gov_span.resource_attrs)
        header_patch: dict[str, Any] | None = None
        env_name: str | None = t_state.env_name
        already_started = t_state.started
        scope_out: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        if not already_started:
            t_state.started = True
            header_patch, env_name = build_scope_header_patch(
                trace_id=trace_id,
                scope_idx=idx,
                gov_span=gov_span,
                scope_spans=scope_spans,
                scope_hops=[hops[hi] for hi in hop_ids],
                scopes=scopes,
                root_traj_id=root_traj_id,
                agent_name=agent_name,
                known_trajs=known_trajs,
                action_of_tool=action_of_tool,
                cwd=cwd,
                step_event_of_tool=step_event_of_tool,
            )
            record_started_scope_state(
                t_state, trace_id=trace_id, header_patch=header_patch, env_name=env_name
            )
            scope_out.append(
                (
                    (-1, 0, 0),
                    make_atif_event(
                        session_id=session_id,
                        trajectory_id=traj_id,
                        event_id=next_event_id(f"otel-{trace_id[:8]}"),
                        timestamp=gov_span.start_ts,
                        trajectory=header_patch,
                    ),
                )
            )
        elif (
            cont_patch := build_scope_continuation_patch(
                t_state=t_state,
                trace_id=trace_id,
                gov_span=gov_span,
                scope_spans=scope_spans,
            )
        ) is not None:
            scope_out.append(
                (
                    (-1, 0, 0),
                    make_atif_event(
                        session_id=session_id,
                        trajectory_id=traj_id,
                        event_id=next_event_id(f"otel-upd-{trace_id[:8]}"),
                        timestamp=gov_span.start_ts,
                        trajectory=cont_patch,
                    ),
                )
            )

        used_action_ids = t_state.used_action_ids
        title_set = [already_started]
        scope_hops = [hops[hi] for hi in hop_ids]
        compaction_by_hop, unmatched_compactions = collect_scope_compactions(
            scope_spans, span_by_id, scope_hops, traj_id
        )
        for comp_sp, comp_info in unmatched_compactions:
            _emit_system_compaction_step(
                trace_id=trace_id,
                comp_span=comp_sp,
                comp_info=comp_info,
                t_state=t_state,
                next_event_id=next_event_id,
                out_events=scope_out,
            )
        if hop_ids:
            bound_tools = bind_scope_tools(hops, hop_ids, scope_tools, span_by_id)
            prompt_index = ScopePromptIndex(hops=hops, hop_ids=hop_ids)
            unpaired_by_hop: list[list[int]] = [[] for _ in hop_ids]
            if unpaired:
                hop_starts = [hops[hi].primary.start_ns for hi in hop_ids]
                for c_idx in unpaired:
                    c_inv = scopes.scopes[c_idx].invoke
                    c_start = c_inv.start_ns if c_inv is not None else (1 << 62)
                    target = max(0, bisect_right(hop_starts, c_start) - 1)
                    unpaired_by_hop[target].append(c_idx)

            last_turn_key: str | None = None
            for pos, hi in enumerate(hop_ids):
                ht = hop_user_turn(
                    trace_id=trace_id,
                    spans=scope_spans,
                    scopes=scopes,
                    hops=hops,
                    scope_idx=idx,
                    hi=hi,
                    is_first_hop=(pos == 0 and not already_started),
                    is_trace_first_hop=(pos == 0),
                    hop_ids=hop_ids,
                    action_of_tool=action_of_tool,
                )
                if ht is not None and ht.turn_key != last_turn_key:
                    last_turn_key = ht.turn_key
                    emit_user_turn(
                        trace_id=trace_id,
                        turn=ht.turn,
                        t_state=t_state,
                        header_patch=header_patch,
                        title_set=title_set,
                        next_event_id=next_event_id,
                        out_events=scope_out,
                    )
                emit_hop_step(
                    trace_id=trace_id,
                    hop=hops[hi],
                    hi=hi,
                    hops=hops,
                    assigned_tools=bound_tools[pos],
                    unpaired_children=unpaired_by_hop[pos],
                    span_by_id=span_by_id,
                    scopes=scopes,
                    root_traj_id=root_traj_id,
                    t_state=t_state,
                    used_action_ids=used_action_ids,
                    action_of_tool=action_of_tool,
                    lifted_mcp_by_span_id=lifted_mcp_by_span_id,
                    cwd=cwd,
                    env_name=env_name,
                    next_event_id=next_event_id,
                    out_events=scope_out,
                    nested_tools_by_parent=nested_tools_by_parent,
                    prompt_index=prompt_index,
                    hop_pos=pos,
                    hop_ids_by_scope=hop_ids_by_scope,
                    descendant_error=find_llm_hop_descendant_error(
                        hops[hi], children_map, kind_cache
                    ),
                    compaction=compaction_by_hop.get(hops[hi].primary.span_id),
                    children_map=children_map,
                    kind_cache=kind_cache,
                    step_event_of_tool=step_event_of_tool,
                )
        else:
            emit_modelless_or_tool_only_scope(
                trace_id=trace_id,
                scope_idx=idx,
                agent_span=agent_span,
                scope_spans=scope_spans,
                scope_tools=scope_tools,
                unpaired_children=unpaired,
                all_spans=sorted_spans,
                scopes=scopes,
                root_traj_id=root_traj_id,
                t_state=t_state,
                header_patch=header_patch,
                title_set=title_set,
                used_action_ids=used_action_ids,
                action_of_tool=action_of_tool,
                lifted_mcp_by_span_id=lifted_mcp_by_span_id,
                cwd=cwd,
                env_name=env_name,
                next_event_id=next_event_id,
                out_events=scope_out,
                nested_tools_by_parent=nested_tools_by_parent,
                children_map=children_map,
                kind_cache=kind_cache,
                step_event_of_tool=step_event_of_tool,
            )

        scope_out.sort(key=lambda item: item[0])
        events.extend(ev for _, ev in scope_out)

        evals = collect_evaluations(scope_logs, scope_spans)
        if evals:
            events.append(
                {
                    "type": "extension",
                    "session_id": session_id,
                    "trajectory_id": traj_id,
                    "extension": {
                        "namespace": OTEL_EVAL_EXT_NS,
                        "data": {"evaluations": evals},
                    },
                }
            )
    return session_id

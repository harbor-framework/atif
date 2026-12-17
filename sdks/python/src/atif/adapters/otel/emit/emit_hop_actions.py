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

"""Hop action declaration and completion emitters (tool spans, history, subagents)."""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import ns_to_rfc3339, safe_optional_int
from atif.adapters._common.events import make_atif_event

from ..graph.descendant_errors import find_tool_descendant_error
from ..graph.hop import Hop
from ..graph.hop_grouping import timing_span
from ..graph.prompt_index import ScopePromptIndex, responses_from_later_prompts_indexed
from ..graph.scope import ScopeMap
from ..graph.tool_binding import DeclaredToolCall, allocate_action_id
from ..parse.classify import SpanKind, clean_call_id, extract_tool_call_id, extract_tool_name
from ..parse.messages import merge_span_details
from ..parse.metadata import build_error_info
from ..parse.reasoning import OTEL_EXT_NS
from ..parse.salvage import attr_int
from ..parse.span_model import OtelSpan, TrajectoryState
from .emit_tool import (
    build_completed_tool_action,
    build_tool_output_parts,
    tool_span_arguments,
    tool_span_result,
)


def declared_exit_code(tool_sp: OtelSpan | None, decl_attrs: Mapping[str, Any]) -> int | None:
    """Extracts an integer exit code from a bound tool span's attrs or result dict.

    Returns:
        Integer exit code, or None when `tool_sp` is None or no integer exit code is present.
    """
    if tool_sp is None:
        return None
    ec = attr_int(decl_attrs, ("exit_code", "process.exit_code"))
    if ec is not None:
        return ec
    res = tool_span_result(tool_sp, (), decl_attrs)
    if isinstance(res, Mapping):
        return safe_optional_int(res.get("exit_code"))
    return None


def emit_system_if_changed(
    *,
    trace_id: str,
    hop: Hop,
    t_state: TrajectoryState,
    next_event_id: Callable[[str], str],
    out_events: list[tuple[tuple[int, int, int], dict[str, Any]]],
) -> None:
    """Emits a system step when the hop's system instructions differ from the previous hash."""
    if not hop.content.system_text:
        return
    sys_hash = hashlib.sha256(hop.content.system_text.encode("utf-8", errors="replace")).hexdigest()
    if sys_hash == t_state.seen_system_hash:
        return
    t_state.seen_system_hash = sys_hash
    sys_ns = max(0, hop.primary.start_ns - 2_000)
    sys_ts = ns_to_rfc3339(sys_ns)
    sys_eid = next_event_id(f"otel-sys-{hop.primary.span_id[:8]}")
    out_events.append(
        (
            (sys_ns, 0, len(out_events)),
            make_atif_event(
                session_id=t_state.session_id,
                trajectory_id=t_state.trajectory_id,
                event_id=sys_eid,
                timestamp=sys_ts,
                step={
                    "source": "system",
                    "start_time": sys_ts,
                    "end_time": sys_ts,
                    "content": [{"text": hop.content.system_text}],
                    "extensions": {OTEL_EXT_NS: {"trace_id": trace_id}},
                },
            ),
        )
    )
    t_state.last_step_event_id = sys_eid


def _merged_tool_args(tool_sp: OtelSpan) -> dict[str, Any]:
    eff = merge_span_details(tool_sp) if (tool_sp.events or tool_sp.logs) else tool_sp.attrs
    return tool_span_arguments(tool_sp, eff)


def declare_hop_actions(
    hop: Hop,
    assigned_tools: Sequence[OtelSpan],
    used_action_ids: set[str],
) -> tuple[list[DeclaredToolCall], list[str], list[dict[str, Any]]]:
    """Declares action IDs for model tool calls (two-pass cid then name) and extra tool spans."""
    primary = hop.primary
    claimed: set[int] = set()
    call_action_ids: list[str] = []
    seen_aids: set[str] = set()
    hop_raw_to_aid: dict[str, str] = {}

    by_cid: dict[str, deque[OtelSpan]] = {}
    by_name: dict[str, deque[OtelSpan]] = {}
    for t in assigned_tools:
        t_cid = extract_tool_call_id(t.attrs)
        if t_cid is not None:
            by_cid.setdefault(t_cid, deque()).append(t)
        by_name.setdefault(extract_tool_name(t), deque()).append(t)

    def _pop_unclaimed(queue: deque[OtelSpan] | None) -> OtelSpan | None:
        while queue:
            cand = queue.popleft()
            if id(cand) not in claimed:
                claimed.add(id(cand))
                return cand
        return None

    unique_calls: list[tuple[str, str | None, str, dict[str, Any]]] = []
    raw_calls = [
        (
            clean_call_id(tc.get("id")),
            str(tc.get("name") or "tool"),
            dict(tc.get("arguments") or {}),
        )
        for msg in hop.content.output_msgs
        for tc in (msg.get("tool_calls") or [])
    ]
    for idx, (cid, name, args) in enumerate(raw_calls):
        base_aid = cid or f"otel-{primary.span_id}-a{idx}"
        aid = hop_raw_to_aid.get(base_aid)
        if aid is None:
            aid = allocate_action_id(base_aid, primary.span_id, used_action_ids)
            hop_raw_to_aid[base_aid] = aid
        call_action_ids.append(aid)
        if aid not in seen_aids:
            seen_aids.add(aid)
            unique_calls.append((aid, cid, name, args))

    # Pass 1: exact call_id binding; Pass 2: name fallback (prevents unnamed calls stealing cid).
    matched: list[OtelSpan | None] = [
        _pop_unclaimed(by_cid.get(cid)) if cid is not None else None
        for _, cid, _, _ in unique_calls
    ]
    for i, (_, _, name, _) in enumerate(unique_calls):
        if matched[i] is None:
            matched[i] = _pop_unclaimed(by_name.get(name))

    declared: list[DeclaredToolCall] = []
    for (aid, cid, name, args), tool_sp in zip(unique_calls, matched, strict=True):
        eff_args = args if (args or tool_sp is None) else _merged_tool_args(tool_sp)
        declared.append(
            DeclaredToolCall(
                action_id=aid, call_id=cid, name=name, arguments=eff_args, tool_span=tool_sp
            )
        )

    extra_refs: list[dict[str, Any]] = []
    for ts in assigned_tools:
        if id(ts) in claimed:
            continue
        claimed.add(id(ts))
        cid = extract_tool_call_id(ts.attrs)
        aid = allocate_action_id(cid or f"otel-tool-{ts.span_id}", ts.span_id, used_action_ids)
        declared.append(
            DeclaredToolCall(
                action_id=aid,
                call_id=cid,
                name=extract_tool_name(ts),
                arguments=_merged_tool_args(ts),
                tool_span=ts,
                from_model=False,
            )
        )
        extra_refs.append({"type": "action", "action_id": aid})
    return declared, call_action_ids, extra_refs


def _scope_final_text(
    hops: Sequence[Hop],
    scope_idx: int,
    hop_ids_by_scope: Mapping[int, Sequence[int]] | None = None,
) -> str | None:
    iter_hops = (
        (hops[hi] for hi in reversed(hop_ids_by_scope.get(scope_idx, ())))
        if hop_ids_by_scope is not None
        else (h for h in reversed(hops) if h.scope == scope_idx)
    )
    for hop in iter_hops:
        chunks = [
            str(p["text"])
            for msg in hop.content.output_msgs
            for p in (msg.get("parts") or [])
            if isinstance(p.get("text"), str) and p["text"].strip()
        ]
        if chunks:
            return "\n\n".join(chunks)
    return None


def emit_hop_action_completions(  # noqa: PLR0913 - structured completion emitter
    *,
    hop: Hop,
    hops: Sequence[Hop],
    declared: Sequence[DeclaredToolCall],
    scopes: ScopeMap,
    root_traj_id: str,
    t_state: TrajectoryState,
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
    children_map: Mapping[str, Sequence[OtelSpan]] | None = None,
    kind_cache: dict[int, SpanKind] | None = None,
    timing_end_ns: int | None = None,
) -> None:
    """Emits clamped action-result events for all declared tool calls of a hop."""
    primary = hop.primary
    eff_timing_end_ns = timing_end_ns if timing_end_ns is not None else timing_span(hop).end_ns
    history: dict[str, tuple[int, Any, bool]] | None = None
    min_ev_ns = primary.start_ns + 1_000
    cache = kind_cache if kind_cache is not None else {}
    for d in declared:
        settled = False
        if d.tool_span is not None:
            ts = d.tool_span
            action_of_tool[ts.span_id] = (d.action_id, d.arguments)
            ts_eff = merge_span_details(ts)
            nested = nested_tools_by_parent.get(ts.span_id, ())
            child_idx = scopes.child_of_tool(ts.span_id)
            child_sub = (
                (
                    scopes.trajectory_id(root_traj_id, child_idx),
                    scopes.agent_name(child_idx) or d.name,
                )
                if child_idx is not None
                else None
            )
            desc_err = (
                find_tool_descendant_error(ts, children_map, cache)
                if children_map is not None
                else None
            )
            act_done, settled = build_completed_tool_action(
                action_id=d.action_id,
                tool_name=d.name,
                sp=ts,
                eff_attrs=ts_eff,
                nested=nested,
                args_dict=d.arguments,
                cwd=cwd,
                lifted_mcp=lifted_mcp_by_span_id.get(ts.span_id),
                child_subagent=child_sub,
                env_name=env_name,
                descendant_error=desc_err,
            )
            ev_ns = max(ts.end_ns, min_ev_ns)
            out_events.append(
                (
                    (ev_ns, 2, len(out_events)),
                    make_atif_event(
                        session_id=t_state.session_id,
                        trajectory_id=t_state.trajectory_id,
                        event_id=next_event_id(f"otel-act-{ts.span_id[:8]}"),
                        timestamp=ns_to_rfc3339(ev_ns),
                        action=act_done,
                    ),
                )
            )
        if settled:
            continue
        if history is None:
            history = responses_from_later_prompts_indexed(prompt_index, hop_pos, declared)
        hist_hit = history.get(d.action_id)
        if hist_hit is None and d.tool_span is not None:
            child_idx = scopes.child_of_tool(d.tool_span.span_id)
            if child_idx is not None:
                final_txt = _scope_final_text(hops, child_idx, hop_ids_by_scope)
                if final_txt:
                    hist_hit = (d.tool_span.end_ns, final_txt, False)
        if hist_hit is not None:
            res_ns, res_val, res_err = hist_hit
            ev_ns = max(res_ns - 1, min_ev_ns)
            action_start_ns = d.tool_span.start_ns if d.tool_span is not None else eff_timing_end_ns
            end_ns = max(ev_ns, action_start_ns)
            res_act: dict[str, Any] = {
                "action_id": d.action_id,
                "errored": res_err,
                "output": build_tool_output_parts(res_val) or [{"text": ""}],
                "end_time": ns_to_rfc3339(end_ns),
            }
            if res_err:
                res_act["error"] = build_error_info(
                    str(res_val) if isinstance(res_val, str) and res_val.strip() else "Tool error",
                    category="tool_error",
                )
            out_events.append(
                (
                    (ev_ns, 2, len(out_events)),
                    make_atif_event(
                        session_id=t_state.session_id,
                        trajectory_id=t_state.trajectory_id,
                        event_id=next_event_id(f"otel-res-{d.action_id[:8]}"),
                        timestamp=ns_to_rfc3339(ev_ns),
                        action=res_act,
                    ),
                )
            )

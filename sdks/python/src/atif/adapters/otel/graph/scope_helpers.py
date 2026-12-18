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

"""Graph ordering and router-tool pairing helpers for `scope.py`."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..parse.classify import (
    SpanKind,
    classify_span,
    explicit_agent_name,
    is_delegation_tool,
    is_merged_tool_span,
)
from ..parse.parts import parse_tool_args
from ..parse.salvage import attr_get
from ..parse.span_model import OtelSpan

_ROUTER_TARGET_KEYS = ("agent_name", "target_agent", "agent", "subagent", "subagent_name", "name")
_ROUTER_ARG_KEYS = (
    "gen_ai.tool.call.arguments",
    "gcp.vertex.agent.tool_call_args",
    "tool.parameters",
    "tool.arguments",
    "ai.toolCall.args",
)

MAX_SCOPE_DEPTH = 64


@dataclass
class Scope:
    """One agent scope within an OTel trace (root = index 0, child = index > 0)."""

    sub_id: str | None = None
    invoke: OtelSpan | None = None
    parent: int | None = None
    parent_tool: OtelSpan | None = None
    is_tool_wrapped: bool = False


def is_real_tool(sp: OtelSpan) -> bool:
    """Returns True for non-merged tool spans."""
    return classify_span(sp) == SpanKind.TOOL and not is_merged_tool_span(sp)


def has_ancestor_work_span(sp: OtelSpan, span_by_id: Mapping[str, OtelSpan]) -> bool:
    """Returns True when `sp` has an enclosing LLM or tool ancestor span."""
    cursor = sp.parent_span_id or None
    visited: set[str] = {sp.span_id}
    for _ in range(MAX_SCOPE_DEPTH):
        if not cursor or cursor in visited:
            break
        visited.add(cursor)
        parent = span_by_id.get(cursor)
        if parent is None:
            break
        if classify_span(parent) in (SpanKind.LLM, SpanKind.TOOL):
            return True
        cursor = parent.parent_span_id or None
    return False


def nearest_delegation_ancestor(
    sp: OtelSpan,
    span_by_id: Mapping[str, OtelSpan],
    del_set: set[str],
) -> str | None:
    """Walks parent pointers up to `MAX_SCOPE_DEPTH` to find the nearest delegation span id."""
    cursor = sp.parent_span_id or None
    visited: set[str] = {sp.span_id}
    for _ in range(MAX_SCOPE_DEPTH):
        if not cursor or cursor in visited:
            return None
        visited.add(cursor)
        parent = span_by_id.get(cursor)
        if parent is None:
            return None
        if parent.span_id in del_set:
            return parent.span_id
        cursor = parent.parent_span_id or None
    return None


def topo_order_delegations(
    delegations: Sequence[OtelSpan],
    parent_del: Mapping[str, str | None],
) -> list[OtelSpan]:
    """Orders delegations topologically so parent scopes always precede child scopes."""
    by_id = {d.span_id: d for d in delegations}
    visited: set[str] = set()
    out: list[OtelSpan] = []
    for d in delegations:
        chain: list[str] = []
        cur: str | None = d.span_id
        while cur is not None and cur not in visited and cur not in chain:
            chain.append(cur)
            cur = parent_del.get(cur)
        for cid in reversed(chain):
            if cid not in visited and cid in by_id:
                visited.add(cid)
                out.append(by_id[cid])
    return out


def _router_target_name(sp: OtelSpan) -> str | None:
    for arg_k in _ROUTER_ARG_KEYS:
        raw = attr_get(sp.attrs, arg_k)
        if raw is None:
            continue
        parsed = parse_tool_args(raw)
        for tk in _ROUTER_TARGET_KEYS:
            val = parsed.get(tk)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    return None


def _pop_router_match(avail: deque[OtelSpan], target_name: str | None) -> OtelSpan:
    if target_name:
        for tool_sp in avail:
            if _router_target_name(tool_sp) == target_name:
                avail.remove(tool_sp)
                return tool_sp
    return avail.popleft()


def pair_router_tools(
    spans: Sequence[OtelSpan],
    of_span: Mapping[str, int],
    tool_wrapped_set: set[str],
    scopes: list[Scope],
) -> None:
    """Pairs unlinked router/handoff delegation tools with following unwrapped child scopes."""
    router_by_scope: dict[int, list[OtelSpan]] = {}
    for sp in spans:
        if is_real_tool(sp) and sp.span_id not in tool_wrapped_set and is_delegation_tool(sp):
            router_by_scope.setdefault(of_span.get(sp.span_id, 0), []).append(sp)
    if not router_by_scope:
        return

    children_by_parent: dict[int, list[tuple[int, int, str]]] = {}
    for idx, sc in enumerate(scopes):
        if (
            idx > 0
            and sc.parent is not None
            and not sc.is_tool_wrapped
            and sc.parent_tool is None
            and sc.invoke is not None
        ):
            children_by_parent.setdefault(sc.parent, []).append(
                (idx, sc.invoke.start_ns, sc.invoke.span_id)
            )

    for p_idx, router_tools in router_by_scope.items():
        children = children_by_parent.get(p_idx)
        if not children:
            continue
        router_tools.sort(key=lambda s: (s.start_ns, s.span_id))
        children.sort(key=lambda item: (item[1], item[2]))
        avail: deque[OtelSpan] = deque()
        r_ptr = 0
        for c_idx, c_start, _ in children:
            while r_ptr < len(router_tools) and router_tools[r_ptr].start_ns <= c_start:
                avail.append(router_tools[r_ptr])
                r_ptr += 1
            if avail:
                inv = scopes[c_idx].invoke
                cname = explicit_agent_name(inv) if inv is not None else None
                scopes[c_idx].parent_tool = _pop_router_match(
                    avail, cname.lower() if cname else None
                )

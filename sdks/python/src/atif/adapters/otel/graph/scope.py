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

"""Hierarchical agent scope carving (`:sub_<span_id>`) for OTel traces."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ..parse.classify import (
    SpanKind,
    classify_span,
    explicit_agent_name,
    extract_tool_name,
    is_delegation_tool,
    is_merged_tool_span,
)
from ..parse.span_model import OtelSpan
from .scope_helpers import (
    MAX_SCOPE_DEPTH,
    Scope,
    has_ancestor_work_span,
    nearest_delegation_ancestor,
    pair_router_tools,
    topo_order_delegations,
)


@dataclass(frozen=True)
class _Ancestors:
    pa: dict[str, str]
    pt: dict[str, str]


def _kind_of(sp: OtelSpan, cache: dict[int, SpanKind]) -> SpanKind:
    key = id(sp)
    k = cache.get(key)
    if k is None:
        k = classify_span(sp)
        cache[key] = k
    return k


def _compute_ancestors(
    spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
    kind_cache: dict[int, SpanKind],
) -> _Ancestors:
    pa: dict[str, str] = {}
    pt: dict[str, str] = {}
    for sp in spans:
        if not sp.span_id:
            continue
        cursor = sp.parent_span_id or None
        seen_llm = False
        outermost_tool: str | None = None
        nearest_agent: str | None = None
        named_agent: str | None = None
        visited: set[str] = {sp.span_id}
        for _ in range(MAX_SCOPE_DEPTH):
            if not cursor or cursor in visited:
                break
            visited.add(cursor)
            parent = span_by_id.get(cursor)
            if parent is None:
                break
            pkind = _kind_of(parent, kind_cache)
            if pkind == SpanKind.AGENT:
                if nearest_agent is None:
                    nearest_agent = parent.span_id
                if explicit_agent_name(parent) is not None:
                    named_agent = parent.span_id
                    break
            elif pkind == SpanKind.LLM:
                seen_llm = True
            elif (
                pkind == SpanKind.TOOL
                and not is_merged_tool_span(parent)
                and not seen_llm
                and nearest_agent is None
            ):
                outermost_tool = parent.span_id
            cursor = parent.parent_span_id or None

        chosen_agent = named_agent or nearest_agent
        if chosen_agent is not None:
            pa[sp.span_id] = chosen_agent
        if outermost_tool is not None:
            pt[sp.span_id] = outermost_tool
    return _Ancestors(pa=pa, pt=pt)


def _find_orchestrators(
    spans: Sequence[OtelSpan], anc: _Ancestors, kind_cache: dict[int, SpanKind]
) -> set[str]:
    has_work: set[str] = set()
    child_agents: dict[str, set[str]] = {}
    for sp in spans:
        if not sp.span_id:
            continue
        pa_id = anc.pa.get(sp.span_id)
        if pa_id is None or sp.span_id in anc.pt:
            continue
        kind = _kind_of(sp, kind_cache)
        if kind == SpanKind.LLM or (kind == SpanKind.TOOL and not is_merged_tool_span(sp)):
            has_work.add(pa_id)
        elif kind == SpanKind.AGENT:
            name = explicit_agent_name(sp)
            if name:
                child_agents.setdefault(pa_id, set()).add(name.lower())
    for pa_id, names in child_agents.items():
        if len(names) >= 2:
            has_work.add(pa_id)
    return has_work


def _find_delegations(
    spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
    anc: _Ancestors,
    orchestrators: set[str],
    kind_cache: dict[int, SpanKind],
) -> tuple[list[OtelSpan], set[str]]:
    tool_has_agent: set[str] = set()
    tool_has_descendant: set[str] = set()
    for sp in spans:
        if not sp.span_id:
            continue
        kind = _kind_of(sp, kind_cache)
        if kind not in (SpanKind.LLM, SpanKind.AGENT) and not (
            kind == SpanKind.TOOL and not is_merged_tool_span(sp)
        ):
            continue
        if kind == SpanKind.AGENT and sp.span_id in anc.pt:
            tool_has_agent.add(anc.pt[sp.span_id])
        cursor = sp.parent_span_id or None
        visited: set[str] = {sp.span_id}
        for _ in range(MAX_SCOPE_DEPTH):
            if not cursor or cursor in visited:
                break
            visited.add(cursor)
            parent = span_by_id.get(cursor)
            if parent is None:
                break
            if _kind_of(parent, kind_cache) == SpanKind.TOOL and not is_merged_tool_span(parent):
                tool_has_descendant.add(parent.span_id)
            cursor = parent.parent_span_id or None

    delegations: list[OtelSpan] = []
    tool_wrapped: set[str] = set()
    for sp in spans:
        sid = sp.span_id
        if not sid:
            continue
        kind = _kind_of(sp, kind_cache)
        if kind == SpanKind.AGENT:
            if sid in anc.pt:
                continue
            pa_id = anc.pa.get(sid)
            s_name = explicit_agent_name(sp)
            if pa_id is None:
                if s_name and has_ancestor_work_span(sp, span_by_id):
                    delegations.append(sp)
                continue
            if pa_id not in orchestrators:
                continue
            parent_sp = span_by_id.get(pa_id)
            pa_name = explicit_agent_name(parent_sp) if parent_sp is not None else None
            if s_name and (pa_name is None or s_name.lower() != pa_name.lower()):
                delegations.append(sp)
        elif (
            kind == SpanKind.TOOL
            and not is_merged_tool_span(sp)
            and sid not in anc.pt
            and (sid in tool_has_agent or is_delegation_tool(sp))
            and sid in tool_has_descendant
        ):
            delegations.append(sp)
            tool_wrapped.add(sid)
    return delegations, tool_wrapped


class ScopeMap:
    """Scope membership of every span in a trace; parent scopes always precede child scopes.

    Attributes:
        scopes: Ordered list of carved execution scopes (root scope at index 0).
    """

    def __init__(self, scopes: list[Scope], of_span: dict[str, int]) -> None:
        """Initializes the instance.

        Args:
            scopes: Ordered list of execution scopes with parent scopes before children.
            of_span: Mapping from span ID to its owning scope index.
        """
        self.scopes = scopes
        self._of_span = of_span
        self._child_of_tool: dict[str, int] = {}
        self._unpaired_by_parent: dict[int, list[int]] = {}
        self._parents_with_children: set[int] = set()
        for idx, sc in enumerate(scopes):
            if idx == 0:
                continue
            if sc.parent is not None:
                self._parents_with_children.add(sc.parent)
                if not sc.is_tool_wrapped and sc.parent_tool is None:
                    self._unpaired_by_parent.setdefault(sc.parent, []).append(idx)
            if sc.parent_tool is not None and sc.parent_tool.span_id not in self._child_of_tool:
                self._child_of_tool[sc.parent_tool.span_id] = idx

    @classmethod
    def build(
        cls,
        spans: Sequence[OtelSpan],
        span_by_id: Mapping[str, OtelSpan],
    ) -> ScopeMap:
        """Carves a trace into root (0) and hierarchical delegated child scopes."""
        kind_cache: dict[int, SpanKind] = {}
        anc = _compute_ancestors(spans, span_by_id, kind_cache)
        orchestrators = _find_orchestrators(spans, anc, kind_cache)
        delegations, tool_wrapped = _find_delegations(
            spans, span_by_id, anc, orchestrators, kind_cache
        )
        if not delegations:
            return cls([Scope()], {sp.span_id: 0 for sp in spans if sp.span_id})

        del_set = {d.span_id for d in delegations}
        parent_del = {
            d.span_id: nearest_delegation_ancestor(d, span_by_id, del_set) for d in delegations
        }
        ordered = topo_order_delegations(delegations, parent_del)
        scope_of_del: dict[str, int] = {}
        scopes: list[Scope] = [Scope()]
        for d in ordered:
            p_del = parent_del.get(d.span_id)
            p_idx = scope_of_del.get(p_del, 0) if p_del is not None else 0
            is_tw = d.span_id in tool_wrapped
            idx = len(scopes)
            scope_of_del[d.span_id] = idx
            scopes.append(
                Scope(
                    sub_id=d.span_id,
                    invoke=None if is_tw else d,
                    parent=p_idx,
                    parent_tool=d if is_tw else None,
                    is_tool_wrapped=is_tw,
                )
            )

        of_span: dict[str, int] = {}
        for sp in spans:
            if not sp.span_id:
                continue
            if sp.span_id in scope_of_del and sp.span_id not in tool_wrapped:
                idx = scope_of_del[sp.span_id]
            else:
                anc_del = nearest_delegation_ancestor(sp, span_by_id, del_set)
                idx = scope_of_del.get(anc_del, 0) if anc_del is not None else 0
            of_span[sp.span_id] = idx

        for sp in spans:
            if _kind_of(sp, kind_cache) != SpanKind.AGENT or not sp.span_id:
                continue
            idx = of_span.get(sp.span_id, 0)
            if idx > 0 and scopes[idx].invoke is None:
                scopes[idx].invoke = sp

        pair_router_tools(spans, of_span, tool_wrapped, scopes)
        return cls(scopes, of_span)

    def of(self, span_id: str) -> int:
        """Returns the scope index of `span_id` (0 = root)."""
        return self._of_span.get(span_id, 0)

    def child_of_tool(self, tool_span_id: str) -> int | None:
        """Returns the child scope index delegated by `tool_span_id`, if any."""
        return self._child_of_tool.get(tool_span_id)

    def unpaired_children(self, parent_idx: int) -> list[int]:
        """Returns unwrapped child scopes of `parent_idx` not paired with a tool span."""
        return list(self._unpaired_by_parent.get(parent_idx, ()))

    def has_children(self, parent_idx: int) -> bool:
        """Returns True when `parent_idx` has at least one direct child scope."""
        return parent_idx in self._parents_with_children

    def agent_name(self, idx: int) -> str | None:
        """Returns the explicit display agent name for scope `idx`, when available."""
        if idx < 0 or idx >= len(self.scopes):
            return None
        sc = self.scopes[idx]
        if sc.invoke is not None:
            name = explicit_agent_name(sc.invoke)
            if name:
                return name
        if sc.parent_tool is not None:
            return extract_tool_name(sc.parent_tool)
        return None

    def trajectory_id(self, root_traj_id: str, idx: int) -> str:
        """Builds the hierarchical trajectory ID (`<root>:sub_<id1>:sub_<id2>`) for `idx`."""
        if idx == 0:
            return root_traj_id
        segments: list[str] = []
        cur = idx
        for _ in range(MAX_SCOPE_DEPTH):
            if cur <= 0 or cur >= len(self.scopes):
                break
            sc = self.scopes[cur]
            if sc.sub_id:
                segments.append(sc.sub_id)
            if sc.parent is None or sc.parent == cur:
                break
            cur = sc.parent
        out = root_traj_id
        for seg in reversed(segments):
            out = f"{out}:sub_{seg}"
        return out


__all__ = ["Scope", "ScopeMap"]

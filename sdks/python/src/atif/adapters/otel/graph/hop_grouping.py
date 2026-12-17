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

"""LLM hop grouping, orphan hop backfilling, and tool-span hierarchy helpers."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from typing import Any

from ..parse.classify import SpanKind, classify_span, is_merged_tool_span
from ..parse.messages import extract_llm_messages, merge_span_details, message_fingerprint
from ..parse.salvage import attr_int, attr_str
from ..parse.span_model import OtelSpan
from .compaction import enclosing_compaction_id
from .hop import Hop, resolve_hop
from .hop_backfill import backfill_orphan_hops, orphan_asst_slot
from .scope import ScopeMap

_MAX_DEPTH = 64
_SpanProfile = tuple[str | None, tuple[str, ...], tuple[str, ...], tuple[int | None, int | None]]
_backfill_orphan_hops = backfill_orphan_hops
_orphan_asst_slot = orphan_asst_slot


def _cached_kind(sp: OtelSpan, cache: dict[int, SpanKind]) -> SpanKind:
    key = id(sp)
    kind = cache.get(key)
    if kind is None:
        kind = cache[key] = classify_span(sp)
    return kind


def _sibling_profile(sp: OtelSpan, cache: dict[int, _SpanProfile]) -> _SpanProfile:
    key = id(sp)
    hit = cache.get(key)
    if hit is not None:
        return hit
    eff: Mapping[str, Any] = merge_span_details(sp) if (sp.events or sp.logs) else sp.attrs
    rid = attr_str(eff, ("gen_ai.response.id", "ai.response.id"))
    _, in_msgs, out_msgs = extract_llm_messages(eff, scope_name=sp.scope_name)
    in_fps = tuple(message_fingerprint(m) for m in in_msgs)
    out_fps = tuple(message_fingerprint(m) for m in out_msgs)
    toks = (
        attr_int(eff, ("gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens")),
        attr_int(eff, ("gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens")),
    )
    prof = (rid, in_fps, out_fps, toks)
    cache[key] = prof
    return prof


def _profiles_compatible(a: OtelSpan, b: OtelSpan, profiles: dict[int, _SpanProfile]) -> bool:
    rid_o, in_o, out_o, toks_o = _sibling_profile(a, profiles)
    rid_i, in_i, out_i, toks_i = _sibling_profile(b, profiles)
    if rid_o and rid_i:
        return rid_o == rid_i
    if out_o and out_i and out_o != out_i:
        return False
    if a.scope_name == b.scope_name and in_o and in_i and in_o != in_i:
        return False
    return not (
        (toks_o[0] is not None and toks_i[0] is not None and toks_o[0] != toks_i[0])
        or (toks_o[1] is not None and toks_i[1] is not None and toks_o[1] != toks_i[1])
    )


def _find_top(sid: str, top_of: dict[str, str]) -> str:
    root = sid
    seen: dict[str, int] = {}
    chain: list[str] = []
    while True:
        if root in seen:
            root = min(chain[seen[root] :])
            top_of[root] = root
            break
        seen[root] = len(chain)
        chain.append(root)
        nxt = top_of.get(root, root)
        if nxt == root:
            break
        root = nxt
    for node in chain:
        top_of[node] = root
    return root


def _merge_overlapping_siblings(
    llm_spans: Sequence[OtelSpan],
    top_of: dict[str, str],
    span_by_id: Mapping[str, OtelSpan] | None = None,
) -> None:
    by_parent: dict[str, list[OtelSpan]] = {}
    group_members: dict[str, list[OtelSpan]] = {}
    for sp in llm_spans:
        if sp.span_id:
            group_members.setdefault(_find_top(sp.span_id, top_of), []).append(sp)
        # Never merge roots, dangling-parent orphans, missing-start, or zero-duration spans.
        if (
            sp.span_id
            and sp.parent_span_id
            and (span_by_id is None or sp.parent_span_id in span_by_id)
            and sp.start_ns > 0
            and sp.end_ns > sp.start_ns
        ):
            by_parent.setdefault(sp.parent_span_id, []).append(sp)

    profiles: dict[int, _SpanProfile] = {}
    for siblings in by_parent.values():
        if len(siblings) < 2:
            continue
        ordered = sorted(siblings, key=lambda s: (s.start_ns, -s.end_ns, s.span_id))
        cand: list[tuple[int, int, str, OtelSpan]] = []
        cand_ends: list[int] = []
        for sp in ordered:
            pos = bisect_left(cand_ends, sp.end_ns)
            best_top: str | None = None
            best_dur = -1
            sp_members = group_members.get(sp.span_id, [sp])
            for _, dur_c, _, outer in cand[pos:]:
                if outer.start_ns > sp.start_ns or (best_top is not None and dur_c >= best_dur):
                    continue
                outer_top = _find_top(outer.span_id, top_of)
                if outer_top == sp.span_id:
                    continue
                existing = group_members.get(outer_top, [outer])
                if all(
                    _profiles_compatible(m, sm, profiles) for m in existing for sm in sp_members
                ):
                    best_top = outer_top
                    best_dur = dur_c
            if best_top is not None and top_of.get(sp.span_id) == sp.span_id:
                top_of[sp.span_id] = best_top
                group_members.setdefault(best_top, []).extend(sp_members)
                continue
            cand.insert(pos, (sp.end_ns, sp.end_ns - sp.start_ns, sp.span_id, sp))
            cand_ends.insert(pos, sp.end_ns)


def collect_hops(
    spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
    scopes: ScopeMap,
) -> list[Hop]:
    """Groups nested and compatible overlapping-sibling LLM spans into logical `Hop` items."""
    kind_cache: dict[int, SpanKind] = {}
    llm_spans = [
        sp
        for sp in spans
        if _cached_kind(sp, kind_cache) == SpanKind.LLM
        and not enclosing_compaction_id(sp, span_by_id)
    ]
    top_of: dict[str, str] = {}
    for sp in llm_spans:
        if not sp.span_id:
            continue
        top = sp
        cursor = sp.parent_span_id or None
        visited: set[str] = {sp.span_id}
        for _ in range(_MAX_DEPTH):
            if not cursor or cursor in visited:
                break
            visited.add(cursor)
            parent = span_by_id.get(cursor)
            if parent is None:
                break
            pkind = _cached_kind(parent, kind_cache)
            if pkind == SpanKind.LLM:
                top = parent
            elif pkind in (SpanKind.AGENT, SpanKind.TOOL):
                break
            cursor = parent.parent_span_id or None
        top_of[sp.span_id] = top.span_id

    _merge_overlapping_siblings(llm_spans, top_of, span_by_id)

    members_by_top: dict[str, list[OtelSpan]] = {}
    for sp in llm_spans:
        if sp.span_id:
            root = _find_top(sp.span_id, top_of)
            members_by_top.setdefault(root, []).append(sp)

    hops: list[Hop] = []
    for sp in llm_spans:
        if sp.span_id and top_of.get(sp.span_id) != sp.span_id:
            continue
        group = (
            [sp] + [c for c in members_by_top.get(sp.span_id, ()) if c.span_id != sp.span_id]
            if sp.span_id
            else [sp]
        )
        hops.append(
            Hop(primary=sp, group=group, scope=scopes.of(sp.span_id), content=resolve_hop(group))
        )
    backfill_orphan_hops(hops, span_by_id)
    return hops


def timing_span(hop: Hop) -> OtelSpan:
    """Returns the innermost (smallest positive-duration) LLM span of `hop`."""
    if not hop.group:
        return hop.primary
    return min(
        enumerate(hop.group),
        key=lambda item: (
            0 if item[1].end_ns > item[1].start_ns else 1,
            max(0, item[1].end_ns - item[1].start_ns),
            -item[0],
        ),
    )[1]


def enclosing_tool_id(
    sp: OtelSpan,
    span_by_id: Mapping[str, OtelSpan],
    kind_cache: dict[int, SpanKind] | None = None,
) -> str | None:
    """Returns the nearest enclosing non-merged `Tool` span ID, stopping at `Agent`/`LLM`."""
    cache = kind_cache if kind_cache is not None else {}
    cursor = sp.parent_span_id or None
    visited: set[str] = {sp.span_id}
    for _ in range(_MAX_DEPTH):
        if not cursor or cursor in visited:
            return None
        visited.add(cursor)
        parent = span_by_id.get(cursor)
        if parent is None:
            return None
        pkind = _cached_kind(parent, cache)
        if pkind == SpanKind.TOOL and not is_merged_tool_span(parent):
            return parent.span_id
        if pkind in (SpanKind.AGENT, SpanKind.LLM):
            return None
        cursor = parent.parent_span_id or None
    return None


def collect_tool_spans(
    spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
) -> list[OtelSpan]:
    """Returns outermost real tool spans (excluding merged synthetic spans and nested wrappers)."""
    kind_cache: dict[int, SpanKind] = {}
    return [
        sp
        for sp in spans
        if _cached_kind(sp, kind_cache) == SpanKind.TOOL
        and not is_merged_tool_span(sp)
        and not enclosing_compaction_id(sp, span_by_id)
        and enclosing_tool_id(sp, span_by_id, kind_cache) is None
    ]


def index_nested_tools(
    spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
) -> dict[str, list[OtelSpan]]:
    """Indexes nested tool spans by their nearest enclosing tool span ID in O(N)."""
    kind_cache: dict[int, SpanKind] = {}
    by_parent: dict[str, list[OtelSpan]] = {}
    for sp in spans:
        if _cached_kind(sp, kind_cache) != SpanKind.TOOL:
            continue
        enc = enclosing_tool_id(sp, span_by_id, kind_cache)
        if enc is not None:
            by_parent.setdefault(enc, []).append(sp)
    return by_parent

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

"""5-rank tool-span attribution (`bind_scope_tools`) and echoed-response extraction."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..parse.classify import (
    SpanKind,
    classify_span,
    clean_call_id,
    extract_tool_call_id,
    extract_tool_name,
)
from ..parse.metrics import extract_step_metrics
from ..parse.span_model import OtelSpan
from .hop import Hop

__all__ = [
    "DeclaredToolCall",
    "allocate_action_id",
    "bind_scope_tools",
]

_MAX_DEPTH = 64


@dataclass
class DeclaredToolCall:
    """A tool invocation declared by an LLM hop or unannounced tool span."""

    action_id: str
    call_id: str | None
    name: str
    arguments: dict[str, Any]
    tool_span: OtelSpan | None = None
    from_model: bool = True


def allocate_action_id(base: str, span_id: str, used_action_ids: set[str]) -> str:
    """Allocates a trajectory-unique `action_id` with deterministic suffixing on reuse."""
    if base not in used_action_ids:
        used_action_ids.add(base)
        return base
    first = f"{base}-{span_id}"
    if first not in used_action_ids:
        used_action_ids.add(first)
        return first
    suffix = 2
    while True:
        cand = f"{base}-{span_id}-{suffix}"
        if cand not in used_action_ids:
            used_action_ids.add(cand)
            return cand
        suffix += 1


def _enclosing_hop_pos(
    sp: OtelSpan,
    span_id_to_hop_pos: Mapping[str, int],
    span_by_id: Mapping[str, OtelSpan],
) -> int | None:
    cursor = sp.parent_span_id or None
    visited: set[str] = {sp.span_id}
    for _ in range(_MAX_DEPTH):
        if not cursor or cursor in visited:
            return None
        visited.add(cursor)
        hit = span_id_to_hop_pos.get(cursor)
        if hit is not None:
            return hit
        parent = span_by_id.get(cursor)
        if parent is None:
            return None
        if classify_span(parent) in (SpanKind.AGENT, SpanKind.LLM):
            return None
        cursor = parent.parent_span_id or None
    return None


class _NameHopIndex:
    """Tracks remaining hops declaring one tool name with O(log H) predecessor lookup."""

    def __init__(self, positions: list[int], starts: list[int]) -> None:
        self.positions = positions
        self.starts = starts
        self.pos_to_idx = {pos: i for i, pos in enumerate(positions)}
        self.parent = list(range(len(positions)))

    def _find_prev(self, idx: int) -> int:
        root = idx
        while root >= 0 and self.parent[root] != root:
            root = self.parent[root]
        cur = idx
        while cur >= 0 and self.parent[cur] != root:
            nxt = self.parent[cur]
            self.parent[cur] = root
            cur = nxt
        return root

    def remove_pos(self, pos: int) -> None:
        idx = self.pos_to_idx.get(pos)
        if idx is not None and self.parent[idx] == idx:
            self.parent[idx] = idx - 1

    def best_before(
        self,
        ts_start: int,
        hops: Sequence[Hop],
        hop_ids: Sequence[int],
    ) -> int | None:
        idx = bisect_right(self.starts, ts_start) - 1
        if idx < 0:
            return None
        best_idx = self._find_prev(idx)
        if best_idx < 0:
            return None
        best_start = self.starts[best_idx]
        best_pos = self.positions[best_idx]
        best_sid = hops[hop_ids[best_pos]].primary.span_id
        cur = self._find_prev(best_idx - 1)
        while cur >= 0 and self.starts[cur] == best_start:
            cand_pos = self.positions[cur]
            cand_sid = hops[hop_ids[cand_pos]].primary.span_id
            if cand_sid < best_sid:
                best_pos = cand_pos
                best_sid = cand_sid
            cur = self._find_prev(cur - 1)
        return best_pos


def _min_tied_span_id(
    positions: Sequence[int],
    starts: Sequence[int],
    anchor_idx: int,
    hops: Sequence[Hop],
    hop_ids: Sequence[int],
    *,
    forward: bool,
) -> int:
    target_start = starts[anchor_idx]
    best_pos = positions[anchor_idx]
    best_sid = hops[hop_ids[best_pos]].primary.span_id
    step = 1 if forward else -1
    cur = anchor_idx + step
    while 0 <= cur < len(positions) and starts[cur] == target_start:
        cand_pos = positions[cur]
        cand_sid = hops[hop_ids[cand_pos]].primary.span_id
        if cand_sid < best_sid:
            best_pos = cand_pos
            best_sid = cand_sid
        cur += step
    return best_pos


def bind_scope_tools(  # noqa: C901, PLR0912 - multi-pass 5-rank indexed attribution
    hops: Sequence[Hop],
    hop_ids: Sequence[int],
    scope_tools: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
) -> list[list[OtelSpan]]:
    """5-rank attribution of scope tool spans to their triggering LLM hop."""
    assigned: list[list[OtelSpan]] = [[] for _ in hop_ids]
    if not hop_ids or not scope_tools:
        return assigned

    call_id_to_hops: dict[str, dict[int, int]] = {}
    name_counts: list[dict[str, int]] = []
    name_pos_lists: dict[str, list[int]] = {}
    span_id_to_hop_pos: dict[str, int] = {}
    hop_starts: list[int] = []
    non_empty_positions: list[int] = []
    non_empty_starts: list[int] = []

    for pos, hi in enumerate(hop_ids):
        hop = hops[hi]
        start_ns = hop.primary.start_ns
        hop_starts.append(start_ns)
        for g in hop.group:
            if g.span_id:
                span_id_to_hop_pos[g.span_id] = pos
        counts: dict[str, int] = {}
        for msg in hop.content.output_msgs:
            for tc in msg.get("tool_calls") or []:
                cid = clean_call_id(tc.get("id"))
                if cid:
                    slot = call_id_to_hops.setdefault(cid, {})
                    slot[pos] = slot.get(pos, 0) + 1
                tname = str(tc.get("name") or "").strip()
                if tname:
                    if tname not in counts:
                        name_pos_lists.setdefault(tname, []).append(pos)
                    counts[tname] = counts.get(tname, 0) + 1
        name_counts.append(counts)
        metrics = (
            extract_step_metrics(hop.content.eff_attrs, duration_ms=None, response_id=None) or {}
        )
        if (
            (metrics.get("input_tokens") or 0) > 0
            or (metrics.get("output_tokens") or 0) > 0
            or bool(hop.content.output_msgs)
            or bool(hop.content.unresolved_refs)
        ):
            non_empty_positions.append(pos)
            non_empty_starts.append(start_ns)

    name_indexes: dict[str, _NameHopIndex] = {
        tname: _NameHopIndex(plist, [hop_starts[p] for p in plist])
        for tname, plist in name_pos_lists.items()
    }
    all_positions = list(range(len(hop_ids)))
    fallback_pos = (
        _min_tied_span_id(non_empty_positions, non_empty_starts, 0, hops, hop_ids, forward=True)
        if non_empty_positions
        else _min_tied_span_id(all_positions, hop_starts, 0, hops, hop_ids, forward=True)
    )

    def _consume_name(pos: int, tname: str) -> None:
        rem = name_counts[pos].get(tname)
        if not rem:
            return
        if rem <= 1:
            del name_counts[pos][tname]
            idx_obj = name_indexes.get(tname)
            if idx_obj is not None:
                idx_obj.remove_pos(pos)
        else:
            name_counts[pos][tname] = rem - 1

    tool_meta = [
        (
            ts,
            extract_tool_call_id(ts.attrs),
            extract_tool_name(ts),
            _enclosing_hop_pos(ts, span_id_to_hop_pos, span_by_id),
        )
        for ts in scope_tools
    ]
    chosen_pos: list[int | None] = [None] * len(tool_meta)

    # Pass 0: Rank 0 — exact non-placeholder call_id matches across all tools first.
    for i, (ts, ts_cid, ts_name, enc_pos) in enumerate(tool_meta):
        if ts_cid and (cid_hops := call_id_to_hops.get(ts_cid)):
            pos = min(
                cid_hops,
                key=lambda p: (
                    0 if p == enc_pos else 1,
                    0 if ts_name in name_counts[p] else 1,
                    0 if hop_starts[p] <= ts.start_ns else 1,
                    abs(ts.start_ns - hop_starts[p]),
                    hops[hop_ids[p]].primary.span_id,
                ),
            )
            if cid_hops[pos] <= 1:
                del cid_hops[pos]
            else:
                cid_hops[pos] -= 1
            _consume_name(pos, ts_name)
            chosen_pos[i] = pos

    # Pass 1: Rank 1 — direct span-tree descendants of a hop.
    for i, (_, _, ts_name, enc_pos) in enumerate(tool_meta):
        if chosen_pos[i] is None and enc_pos is not None:
            _consume_name(enc_pos, ts_name)
            chosen_pos[i] = enc_pos

    # Pass 2: Ranks 2-4 — declared tool name, temporal window, or nearest hop.
    for i, (ts, _, ts_name, _) in enumerate(tool_meta):
        if chosen_pos[i] is not None:
            continue
        name_idx = name_indexes.get(ts_name)
        if name_idx is not None:
            r2_pos = name_idx.best_before(ts.start_ns, hops, hop_ids)
            if r2_pos is not None:
                _consume_name(r2_pos, ts_name)
                chosen_pos[i] = r2_pos
                continue
        ne_idx = bisect_right(non_empty_starts, ts.start_ns) - 1
        if ne_idx >= 0:
            chosen_pos[i] = non_empty_positions[ne_idx]
            continue
        all_idx = bisect_right(hop_starts, ts.start_ns) - 1
        if all_idx >= 0:
            chosen_pos[i] = _min_tied_span_id(
                all_positions, hop_starts, all_idx, hops, hop_ids, forward=False
            )
            continue
        chosen_pos[i] = fallback_pos

    for (ts, _, _, _), pos in zip(tool_meta, chosen_pos, strict=True):
        if pos is not None:
            assigned[pos].append(ts)
    return assigned

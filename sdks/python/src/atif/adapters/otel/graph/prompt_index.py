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

"""Indexed O(log H) lookup of echoed tool responses in later prompts of a scope."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from heapq import merge
from typing import TYPE_CHECKING, Any

from ..parse.classify import clean_call_id
from .hop import Hop

if TYPE_CHECKING:
    from .tool_binding import DeclaredToolCall


@dataclass
class ScopePromptIndex:
    """Lazy per-scope inverted index over later-hop input and output tool call references."""

    hops: Sequence[Hop]
    hop_ids: Sequence[int]
    _built: bool = False
    in_by_call_id: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    in_by_names: dict[tuple[str, ...], list[tuple[int, int]]] = field(default_factory=dict)
    unanchored_by_tr_id: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    out_by_call_id: dict[str, list[int]] = field(default_factory=dict)
    out_by_names: dict[tuple[str, ...], list[int]] = field(default_factory=dict)

    def ensure_built(self) -> None:
        """Populates inverted indexes on first use so scopes with settled tools pay zero cost."""
        if self._built:
            return
        self._built = True
        for pos, hi in enumerate(self.hop_ids):
            hop = self.hops[hi]
            for idx, msg in enumerate(hop.content.input_msgs):
                if msg.get("role") == "assistant":
                    tcs = msg.get("tool_calls") or []
                    if tcs:
                        seen_cids: set[str] = set()
                        for tc in tcs:
                            cid = clean_call_id(tc.get("id"))
                            if cid and cid not in seen_cids:
                                seen_cids.add(cid)
                                self.in_by_call_id.setdefault(cid, []).append((pos, idx))
                        name_sig = tuple(str(tc.get("name") or "") for tc in tcs)
                        self.in_by_names.setdefault(name_sig, []).append((pos, idx))
                seen_tr: set[str] = set()
                for tr in msg.get("tool_responses") or []:
                    tr_id = clean_call_id(tr.get("id"))
                    if tr_id and tr_id not in seen_tr:
                        seen_tr.add(tr_id)
                        self.unanchored_by_tr_id.setdefault(tr_id, []).append((pos, idx))

            out_tcs = [tc for m in hop.content.output_msgs for tc in (m.get("tool_calls") or [])]
            if out_tcs:
                seen_out: set[str] = set()
                for tc in out_tcs:
                    cid = clean_call_id(tc.get("id"))
                    if cid and cid not in seen_out:
                        seen_out.add(cid)
                        self.out_by_call_id.setdefault(cid, []).append(pos)
                out_sig = tuple(str(tc.get("name") or "") for tc in out_tcs)
                self.out_by_names.setdefault(out_sig, []).append(pos)

    def count_between(
        self,
        cur_pos: int,
        later_pos: int,
        call_ids: set[str],
        name_sig: tuple[str, ...],
        *,
        by_id: bool,
    ) -> int:
        """Counts hops in `(cur_pos, later_pos)` whose output overlaps the declared calls."""
        if not by_id:
            plist = self.out_by_names.get(name_sig)
            if not plist:
                return 0
            return bisect_left(plist, later_pos) - bisect_right(plist, cur_pos)
        if not call_ids:
            return 0
        if len(call_ids) == 1:
            only = next(iter(call_ids))
            plist = self.out_by_call_id.get(only)
            if not plist:
                return 0
            return bisect_left(plist, later_pos) - bisect_right(plist, cur_pos)
        overlapping: set[int] = set()
        for cid in call_ids:
            plist = self.out_by_call_id.get(cid)
            if not plist:
                continue
            lo = bisect_right(plist, cur_pos)
            hi = bisect_left(plist, later_pos)
            for idx in range(lo, hi):
                overlapping.add(plist[idx])
        return len(overlapping)


def _iter_after(entries: Sequence[tuple[int, int]], min_pos: int, tag: int) -> Any:
    start = bisect_left(entries, (min_pos, -1))
    for i in range(start, len(entries)):
        pos, msg_idx = entries[i]
        yield (pos, tag, msg_idx)


def collect_anchored_responses(
    hop: Hop,
    inp: Sequence[Mapping[str, Any]],
    anchor: int,
    by_id: bool,
    declared: Sequence[DeclaredToolCall],
    out: dict[str, tuple[int, Any, bool]],
) -> None:
    """Extracts anchored tool responses immediately following `anchor` until next assistant msg."""
    unused = [d for d in declared if d.action_id not in out]
    if not unused:
        return
    declared_cids = {d.call_id for d in declared if d.call_id}
    for msg in inp[anchor + 1 :]:
        if msg.get("role") == "assistant":
            break
        for tr in msg.get("tool_responses") or []:
            tr_id = clean_call_id(tr.get("id"))
            tr_name = str(tr.get("name") or "").strip()
            by_id_pos = next(
                (
                    i
                    for i, d in enumerate(unused)
                    if tr_id and (d.call_id == tr_id or d.action_id == tr_id)
                ),
                None,
            )
            pos = by_id_pos
            if pos is None:
                if not by_id:
                    if tr_name:
                        pos = next((i for i, d in enumerate(unused) if d.name == tr_name), None)
                    if pos is None and not tr_name and unused:
                        pos = 0
                elif not tr_id or tr_id not in declared_cids:
                    if tr_name:
                        pos = next(
                            (
                                i
                                for i, d in enumerate(unused)
                                if not d.call_id and d.name == tr_name
                            ),
                            None,
                        )
                    if pos is None and not tr_name and not tr_id:
                        pos = next((i for i, d in enumerate(unused) if not d.call_id), None)
            if pos is not None:
                d = unused.pop(pos)
                out[d.action_id] = (
                    hop.primary.start_ns,
                    tr.get("response"),
                    bool(tr.get("errored")),
                )


def collect_unanchored_responses(
    hop: Hop,
    inp: Sequence[Mapping[str, Any]],
    msg_indices: Sequence[int],
    declared: Sequence[DeclaredToolCall],
    out: dict[str, tuple[int, Any, bool]],
) -> None:
    """Extracts tool responses by call/action ID across `msg_indices` without an anchor."""
    by_call_id = {d.call_id: d for d in declared if d.call_id}
    by_aid = {d.action_id: d for d in declared}
    for msg_idx in msg_indices:
        for tr in inp[msg_idx].get("tool_responses") or []:
            tr_id = clean_call_id(tr.get("id"))
            if not tr_id:
                continue
            target = by_call_id.get(tr_id) or by_aid.get(tr_id)
            if target is not None and target.action_id not in out:
                out[target.action_id] = (
                    hop.primary.start_ns,
                    tr.get("response"),
                    bool(tr.get("errored")),
                )


def responses_from_later_prompts_indexed(
    prompt_index: ScopePromptIndex,
    cur_pos: int,
    declared: Sequence[DeclaredToolCall],
) -> dict[str, tuple[int, Any, bool]]:
    """Extracts echoed tool responses from later hops using `ScopePromptIndex`."""
    out: dict[str, tuple[int, Any, bool]] = {}
    if not declared or cur_pos + 1 >= len(prompt_index.hop_ids):
        return out
    prompt_index.ensure_built()

    call_ids = {d.call_id for d in declared if d.call_id}
    model_declared = [d for d in declared if d.from_model]
    name_sig = tuple(d.name for d in (model_declared or declared))
    min_pos = cur_pos + 1

    # Tag: 0 = by_id assistant match, 1 = by_names assistant match, 2 = unanchored tool_response
    streams = []
    for cid in call_ids:
        entries = prompt_index.in_by_call_id.get(cid)
        if entries:
            streams.append(_iter_after(entries, min_pos, 0))
    name_entries = prompt_index.in_by_names.get(name_sig)
    if name_entries:
        streams.append(_iter_after(name_entries, min_pos, 1))
    tr_lookup_ids = call_ids | {d.action_id for d in declared}
    for tid in tr_lookup_ids:
        tr_entries = prompt_index.unanchored_by_tr_id.get(tid)
        if tr_entries:
            streams.append(_iter_after(tr_entries, min_pos, 2))
    if not streams:
        return out

    merged = merge(*streams)
    cur_later_pos: int | None = None
    id_idxs: list[int] = []
    name_idxs: list[int] = []
    tr_idxs: list[int] = []

    def _process_hop(later_pos: int) -> bool:
        hop = prompt_index.hops[prompt_index.hop_ids[later_pos]]
        inp = hop.content.input_msgs
        if id_idxs or name_idxs:
            match_by_id = bool(id_idxs)
            uniq = sorted(set(id_idxs if match_by_id else name_idxs))
            between = prompt_index.count_between(
                cur_pos, later_pos, call_ids, name_sig, by_id=match_by_id
            )
            if len(uniq) > between:
                anchor = uniq[len(uniq) - 1 - between]
                collect_anchored_responses(hop, inp, anchor, match_by_id, declared, out)
        if tr_idxs and len(out) < len(declared):
            collect_unanchored_responses(hop, inp, sorted(set(tr_idxs)), declared, out)
        return len(out) >= len(declared)

    for pos, tag, msg_idx in merged:
        if cur_later_pos is not None and pos != cur_later_pos:
            if _process_hop(cur_later_pos):
                return out
            id_idxs.clear()
            name_idxs.clear()
            tr_idxs.clear()
        cur_later_pos = pos
        if tag == 0:
            id_idxs.append(msg_idx)
        elif tag == 1:
            name_idxs.append(msg_idx)
        else:
            tr_idxs.append(msg_idx)

    if cur_later_pos is not None:
        _process_hop(cur_later_pos)
    return out

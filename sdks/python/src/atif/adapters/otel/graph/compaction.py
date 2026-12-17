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

"""Context compaction (`compact_events`) subtree suppression and hop matching."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping, Sequence
from typing import Any

from ..parse.classify import SpanKind, classify_span, is_compaction_span
from ..parse.compaction import extract_compaction_info
from ..parse.span_model import OtelSpan
from .hop import Hop, resolve_hop

_MAX_DEPTH = 64


def enclosing_compaction_id(
    sp: OtelSpan,
    span_by_id: Mapping[str, OtelSpan],
) -> str | None:
    """Returns the nearest enclosing `compact_events` ancestor span ID, or None."""
    cursor = sp.parent_span_id or None
    visited: set[str] = {sp.span_id} if sp.span_id else set()
    for _ in range(_MAX_DEPTH):
        if not cursor or cursor in visited:
            return None
        visited.add(cursor)
        parent = span_by_id.get(cursor)
        if parent is None:
            return None
        if is_compaction_span(parent):
            return parent.span_id
        cursor = parent.parent_span_id or None
    return None


def _assistant_text_of_span(sp: OtelSpan) -> str | None:
    content = resolve_hop((sp,))
    chunks = [
        str(part["text"]).strip()
        for msg in content.output_msgs
        for part in (msg.get("parts") or ())
        if isinstance(part.get("text"), str) and part["text"].strip()
    ]
    return "\n\n".join(chunks) if chunks else None


def _child_summary_for_compaction(child_llms: Sequence[OtelSpan]) -> str | None:
    ordered = sorted(child_llms, key=lambda s: (s.start_ns, s.span_id), reverse=True)
    for sp in ordered:
        txt = _assistant_text_of_span(sp)
        if txt:
            return txt
    return None


def collect_scope_compactions(
    scope_spans: Sequence[OtelSpan],
    span_by_id: Mapping[str, OtelSpan],
    scope_hops: Sequence[Hop],
    trajectory_id: str,
) -> tuple[dict[str, dict[str, Any]], list[tuple[OtelSpan, dict[str, Any]]]]:
    """Extracts `compact_events` metadata and matches valid compactions 1-to-1 to LLM hops.

    Returns:
        `(compaction_by_hop_span_id, unmatched_compactions)` where unmatched compactions can
        be emitted as standalone `source="system"` compaction steps.
    """
    comp_spans = [sp for sp in scope_spans if is_compaction_span(sp)]
    if not comp_spans:
        return {}, []

    suppressed_by_comp: dict[str, list[OtelSpan]] = {}
    for sp in scope_spans:
        if classify_span(sp) != SpanKind.LLM:
            continue
        owner_id = enclosing_compaction_id(sp, span_by_id)
        if owner_id is not None:
            suppressed_by_comp.setdefault(owner_id, []).append(sp)

    extracted: list[tuple[OtelSpan, dict[str, Any]]] = []
    for csp in comp_spans:
        child_summary = _child_summary_for_compaction(suppressed_by_comp.get(csp.span_id, ()))
        log_summary = _assistant_text_of_span(csp) if csp.logs else None
        info = extract_compaction_info(
            csp,
            trajectory_id=trajectory_id,
            child_summary=child_summary,
            log_summary=log_summary,
        )
        if info is not None:
            extracted.append((csp, info))

    if not extracted:
        return {}, []
    if not scope_hops:
        return {}, extracted

    return _match_compactions_to_hops(extracted, scope_hops)


def _match_compactions_to_hops(
    extracted: Sequence[tuple[OtelSpan, dict[str, Any]]],
    scope_hops: Sequence[Hop],
) -> tuple[dict[str, dict[str, Any]], list[tuple[OtelSpan, dict[str, Any]]]]:
    """Attaches each compaction to its immediately adjacent LLM hop in O((C + H) log H)."""
    sorted_hops = sorted(scope_hops, key=lambda h: (h.primary.start_ns, h.primary.span_id))
    hop_starts = [h.primary.start_ns for h in sorted_hops]
    n_hops = len(sorted_hops)
    matched_hops: dict[str, dict[str, Any]] = {}
    used_comp: set[int] = set()
    used_hop: set[int] = set()

    # Pass 1: immediately following hop (bisect_left) without skipping past a claimed hop.
    after_order = sorted(
        range(len(extracted)),
        key=lambda idx: (-extracted[idx][0].start_ns, extracted[idx][0].span_id),
    )
    for ci in after_order:
        csp, info = extracted[ci]
        pos = bisect_left(hop_starts, csp.start_ns)
        if pos < n_hops and pos not in used_hop:
            used_hop.add(pos)
            used_comp.add(ci)
            matched_hops[sorted_hops[pos].primary.span_id] = info

    # Pass 2: compactions after the final hop only attach to the final hop if unclaimed;
    # never jump backwards past an already-claimed hop onto an earlier turn.
    before_order = sorted(
        (idx for idx in range(len(extracted)) if idx not in used_comp),
        key=lambda idx: (extracted[idx][0].start_ns, extracted[idx][0].span_id),
    )
    for ci in before_order:
        csp, info = extracted[ci]
        pos = bisect_left(hop_starts, csp.start_ns)
        if pos == n_hops and n_hops > 0:
            prev_idx = bisect_left(hop_starts, hop_starts[n_hops - 1])
            if prev_idx not in used_hop:
                used_hop.add(prev_idx)
                used_comp.add(ci)
                matched_hops[sorted_hops[prev_idx].primary.span_id] = info

    unmatched = [item for idx, item in enumerate(extracted) if idx not in used_comp]
    return matched_hops, unmatched

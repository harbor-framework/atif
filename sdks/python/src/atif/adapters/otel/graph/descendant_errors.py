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

"""Bounded descendant error-span traversal for LLM hops (2 hops) and tools (4 hops)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence

from ..parse.classify import SpanKind, classify_span
from ..parse.errors import (
    DescendantError,
    concrete_error_message,
    extract_grpc_status_code,
    extract_http_status_code,
    extract_span_exception,
    is_span_error,
)
from ..parse.salvage import attr_str
from ..parse.span_model import OtelSpan
from .hop import Hop

_LLM_DESCENDANT_MAX_DEPTH = 2
_TOOL_DESCENDANT_MAX_DEPTH = 4
_BOUNDARY_KINDS = frozenset({SpanKind.LLM, SpanKind.TOOL, SpanKind.AGENT})


def _kind_of(sp: OtelSpan, cache: dict[int, SpanKind]) -> SpanKind:
    key = id(sp)
    kind = cache.get(key)
    if kind is None:
        kind = cache[key] = classify_span(sp)
    return kind


def _to_descendant_error(
    sp: OtelSpan,
) -> tuple[DescendantError, bool, str | None, str | None] | None:
    exc_type, exc_msg = extract_span_exception(sp)
    has_exc = exc_type is not None or exc_msg is not None
    if not (has_exc or is_span_error(sp.status_code, sp.attrs)):
        return None
    attr_exc_msg = attr_str(sp.attrs, ("exception.message", "error.message"))
    eff_exc_msg = (
        exc_msg
        if concrete_error_message(exc_msg) is not None
        else (
            attr_exc_msg
            if concrete_error_message(attr_exc_msg) is not None
            else (exc_msg or attr_exc_msg)
        )
    )
    status_msg = sp.status_message.strip() or None
    err_type = attr_str(sp.attrs, ("error.type", "exception.type")) or exc_type
    http_code = extract_http_status_code(sp.attrs)
    grpc_code = extract_grpc_status_code(sp.attrs)
    desc = DescendantError(
        span_id=sp.span_id,
        span_name=sp.name,
        exc_type=exc_type,
        exc_message=eff_exc_msg,
        status_message=status_msg,
        error_type=err_type,
        http_code=http_code,
        grpc_code=grpc_code,
    )
    concrete = concrete_error_message(eff_exc_msg) or concrete_error_message(status_msg)
    raw = eff_exc_msg or status_msg
    return desc, has_exc, concrete, raw


def _collect_non_boundary_descendants(
    roots: Sequence[OtelSpan],
    children_map: Mapping[str, Sequence[OtelSpan]],
    kind_cache: dict[int, SpanKind],
    max_depth: int,
) -> list[tuple[int, OtelSpan]]:
    root_ids = {sp.span_id for sp in roots if sp.span_id}
    visited = set(root_ids)
    queue: deque[tuple[str, int]] = deque((sp.span_id, 0) for sp in roots if sp.span_id)
    found: list[tuple[int, OtelSpan]] = []
    while queue:
        cur_id, depth = queue.popleft()
        if depth >= max_depth:
            continue
        nxt_depth = depth + 1
        for child in children_map.get(cur_id, ()):
            cid = child.span_id
            if not cid or cid in visited:
                continue
            visited.add(cid)
            if _kind_of(child, kind_cache) in _BOUNDARY_KINDS:
                continue
            found.append((nxt_depth, child))
            if nxt_depth < max_depth:
                queue.append((cid, nxt_depth))
    return found


def find_llm_hop_descendant_error(
    hop: Hop,
    children_map: Mapping[str, Sequence[OtelSpan]],
    kind_cache: dict[int, SpanKind],
) -> DescendantError | None:
    """Finds the best non-LLM/non-tool/non-agent error descendant within 2 hops of an LLM hop.

    Returns:
        The highest-ranked `DescendantError`, or `None` if no non-boundary
        descendant within 2 hops has an error or exception.
    """
    descendants = _collect_non_boundary_descendants(
        hop.group, children_map, kind_cache, _LLM_DESCENDANT_MAX_DEPTH
    )
    best_key: tuple[int, int, int, str] | None = None
    best: DescendantError | None = None
    for depth, sp in descendants:
        parsed = _to_descendant_error(sp)
        if parsed is None:
            continue
        desc, has_exc, _, _ = parsed
        if concrete_error_message(desc.exc_message) is not None:
            rank = 1
        elif has_exc:
            rank = 2
        elif concrete_error_message(desc.status_message) is not None:
            rank = 3
        elif desc.status_message:
            rank = 4
        else:
            rank = 5
        key = (rank, -depth, sp.start_ns, sp.span_id)
        if best_key is None or key < best_key:
            best_key = key
            best = desc
    return best


def find_tool_descendant_error(
    tool_sp: OtelSpan,
    children_map: Mapping[str, Sequence[OtelSpan]],
    kind_cache: dict[int, SpanKind],
) -> DescendantError | None:
    """Finds the best non-agent/non-tool/non-LLM error descendant within 4 hops of a tool span.

    Returns:
        The highest-ranked `DescendantError`, or `None` if no non-boundary
        descendant within 4 hops has an error or exception.
    """
    descendants = _collect_non_boundary_descendants(
        (tool_sp,), children_map, kind_cache, _TOOL_DESCENDANT_MAX_DEPTH
    )
    best_key: tuple[int, int, int, int, int, int, str] | None = None
    best: DescendantError | None = None
    for depth, sp in descendants:
        parsed = _to_descendant_error(sp)
        if parsed is None:
            continue
        desc, has_exc, concrete, raw = parsed
        key = (
            0 if (has_exc and concrete is not None) else 1,
            0 if concrete is not None else 1,
            0 if has_exc else 1,
            0 if (raw is not None or desc.error_type is not None) else 1,
            -depth,
            sp.start_ns,
            sp.span_id,
        )
        if best_key is None or key < best_key:
            best_key = key
            best = desc
    return best

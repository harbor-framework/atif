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

"""Orphan LLM hop backfilling from later cumulative conversation prompts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..parse.metadata import is_span_error
from ..parse.span_model import OtelSpan
from .hop import Hop


def orphan_asst_slot(
    hops: Sequence[Hop],
    hop_ids: Sequence[int],
    i_pos: int,
    j_pos: int,
    asst_count: int,
) -> int | None:
    offset, target = 0, None
    for k_pos in range(j_pos):
        hk = hops[hop_ids[k_pos]]
        hc = hk.content
        if "output" in hc.truncated or (
            hc.output_source is None
            and hc.input_msgs
            and "gen_ai.output.messages" in hc.unresolved_refs
        ):
            return None
        if hc.output_source is not None:
            cnt = sum(1 for m in hc.output_msgs if m.get("role") == "assistant")
        elif k_pos != i_pos and is_span_error(
            hk.primary.status_code, hc.eff_attrs, finish_reason=hc.finish_reason
        ):
            cnt = 0
        else:
            cnt = 1
        if k_pos == i_pos:
            if cnt != 1:
                return None
            target = offset
        offset += cnt
    return target if (target is not None and offset == asst_count and target < asst_count) else None


def backfill_orphan_hops(hops: list[Hop], span_by_id: Mapping[str, OtelSpan]) -> None:
    """Backfills content-less dangling-parent LLM hops from a later hop's cumulative prompt."""
    by_scope: dict[int, list[int]] = {}
    for idx, h in enumerate(hops):
        by_scope.setdefault(h.scope, []).append(idx)
    for hop_ids in by_scope.values():
        next_with_input: list[tuple[int, int] | None] = [None] * len(hop_ids)
        later_found: tuple[int, int] | None = None
        for idx_rev in range(len(hop_ids) - 1, -1, -1):
            next_with_input[idx_rev] = later_found
            hj = hop_ids[idx_rev]
            if hops[hj].content.input_msgs:
                later_found = (idx_rev, hj)

        for i_pos, hi in enumerate(hop_ids):
            h_cur = hops[hi]
            hc = h_cur.content
            pid = h_cur.primary.parent_span_id
            if (
                hc.input_msgs
                or hc.output_msgs
                or hc.input_source is not None
                or hc.output_source is not None
                or not pid
                or pid in span_by_id
                or is_span_error(
                    h_cur.primary.status_code, hc.eff_attrs, finish_reason=hc.finish_reason
                )
            ):
                continue
            later_match = next_with_input[i_pos]
            if later_match is None:
                continue
            j_pos, hj = later_match
            later_in = hops[hj].content.input_msgs
            asst_indices = [k for k, m in enumerate(later_in) if m["role"] == "assistant"]
            slot = orphan_asst_slot(hops, hop_ids, i_pos, j_pos, len(asst_indices))
            if slot is None:
                continue
            asst_idx = asst_indices[slot]
            hc.input_msgs, hc.input_source = list(later_in[:asst_idx]), "later_prompt_backfill"
            hc.output_msgs, hc.output_source = [later_in[asst_idx]], "later_prompt_backfill"
            hc.unresolved_refs.pop("gen_ai.input.messages", None)
            hc.unresolved_refs.pop("gen_ai.output.messages", None)
            if hc.system_text is None and hops[hj].content.system_text:
                hc.system_text = hops[hj].content.system_text
            if hc.system_text is not None:
                hc.unresolved_refs.pop("gen_ai.system_instructions", None)

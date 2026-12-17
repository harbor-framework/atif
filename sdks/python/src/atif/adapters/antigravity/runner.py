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

"""Top-level batch translation entrypoints for Antigravity transcript logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import atif.adapters.antigravity.companion as ag_companion
import atif.adapters.antigravity.events as ag_events
import atif.adapters.antigravity.metadata as ag_metadata
import atif.adapters.antigravity.parser as ag_parser
from atif.adapters._common import consolidate_events

from .translator import AntigravityTranslator

if TYPE_CHECKING:
    from atif.v2 import AtifTrajectoriesDocument, TrajectoryWithSteps


def translate_antigravity_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    agent_name: str = "",
    generator_calls: Sequence[Mapping[str, Any]] | None = None,
    lookup_companion_db: bool = False,
) -> list[dict[str, Any]]:
    """Translates Antigravity `transcript*.jsonl` into ATIF-E `TrajectoryEvent`s."""
    records = ag_parser.coerce_records(raw_data)
    cid = ag_events.resolve_antigravity_cid(
        records,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        raw_data=raw_data,
    )
    calls = list(generator_calls) if generator_calls is not None else []
    if generator_calls is None and lookup_companion_db:
        calls = ag_companion.load_companion_generator_calls(filename, cid)
    last_agent_idx, retried_sys_indices = ag_metadata.compute_record_flags(records)
    translator = AntigravityTranslator(
        session_id=str(session_id or "").strip() or cid,
        trajectory_id=cid,
        agent_name=str(agent_name or "").strip() or "antigravity",
        generator_calls=calls,
    )
    events: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        retried, is_last = idx in retried_sys_indices, idx == last_agent_idx
        events.extend(
            translator.feed(idx, rec, retried_system_error=retried, is_last_agent_turn=is_last)
        )
    events.extend(translator.finalize())
    return events


def translate_antigravity(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    agent_name: str = "",
    generator_calls: Sequence[Mapping[str, Any]] | None = None,
    lookup_companion_db: bool = False,
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translates Antigravity logs into a consolidated ATIF v2.0 document.

    Returns an :class:`~atif.v2.AtifTrajectoriesDocument` when ``bundle=True``, or
    a single :class:`~atif.v2.TrajectoryWithSteps` when ``bundle=False``.
    """
    events = translate_antigravity_to_atif_events(
        raw_data,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        agent_name=agent_name,
        generator_calls=generator_calls,
        lookup_companion_db=lookup_companion_db,
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)

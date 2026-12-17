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

"""ATIF-E event construction and lazy SDK consolidation wrappers for adapters."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from atif.adapters._common._helpers import utc_now_iso


def make_atif_event(
    *,
    session_id: str | None = None,
    trajectory_id: str | None = None,
    event_id: str,
    timestamp: str,
    branch: dict[str, Any] | None = None,
    response_id: str | None = None,
    seq: int | None = None,
    session: dict[str, Any] | None = None,
    trajectory: dict[str, Any] | None = None,
    step: dict[str, Any] | None = None,
    action: dict[str, Any] | None = None,
    extensions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a canonical ATIF v2.0 ``EventRecord`` dictionary."""
    event: dict[str, Any] = {
        "event_id": event_id,
        "timestamp": timestamp or utc_now_iso(),
    }
    if seq is not None:
        event["seq"] = seq
    if branch is not None:
        event["branch"] = branch
    if response_id:
        event["response_id"] = response_id

    payload_count = sum(x is not None for x in (session, trajectory, step, action))
    if payload_count > 1 or (payload_count == 0 and branch is None):
        raise ValueError(
            "TrajectoryEvent must specify one of session/trajectory/step/action "
            "or standalone branch"
        )
    if session is not None:
        event["session"] = session
    elif trajectory is not None:
        event["trajectory"] = trajectory
    elif step is not None:
        event["step"] = step
    elif action is not None:
        event["action"] = action
    if extensions:
        event["extensions"] = extensions

    record: dict[str, Any] = {"type": "event"}
    if session_id:
        record["session_id"] = session_id
    if trajectory_id and session is None:
        record["trajectory_id"] = trajectory_id
    record["event"] = event
    return record


def consolidate_events(
    events: Sequence[dict[str, Any]],
    *,
    bundle: bool = True,
    self_contained: bool = False,
) -> Any:
    """Consolidate ATIF-E event dicts using ``atif[pydantic]``.

    Returns an :class:`~atif.v2.documents.AtifTrajectoriesDocument` when
    ``bundle=True`` (default) or the primary :class:`~atif.v2.documents.TrajectoryWithSteps`
    when ``bundle=False``. Raises :class:`~atif.errors.MissingExtraError` when
    ``pydantic`` is not installed.
    """
    from atif.codec import parse_record
    from atif.consolidation import consolidate
    from atif.hydration import hydrate

    parsed = [
        parse_record(json.dumps(ev, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
        for ev in events
    ]
    doc = hydrate(consolidate(parsed, self_contained=self_contained), recompute=False)
    if bundle:
        return doc
    if not doc.trajectories:
        raise ValueError("No trajectories produced by consolidating event stream.")
    return doc.trajectories[0]

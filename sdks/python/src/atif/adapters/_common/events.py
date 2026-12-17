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

from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Literal, overload

from atif.adapters._common._helpers import EPOCH_ISO

if TYPE_CHECKING:
    from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps


def iter_apply_hints(
    events: Iterable[dict[str, Any]],
    *,
    model: str | None = None,
    agent_version: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Lazily backfill optional ``model`` and ``agent_version`` on the first agent trajectory."""
    if not model and not agent_version:
        yield from events
        return
    done = False
    for rec in events:
        if not done and rec.get("type") == "event":
            ev = rec.get("event")
            traj = ev.get("trajectory") if isinstance(ev, Mapping) else None
            agent = traj.get("agent") if isinstance(traj, Mapping) else None
            if isinstance(ev, Mapping) and isinstance(traj, Mapping) and isinstance(agent, Mapping):
                new_agent = dict(agent)
                changed = False
                if agent_version and not new_agent.get("version"):
                    new_agent["version"] = agent_version
                    changed = True
                if model and not new_agent.get("model"):
                    new_agent["model"] = {"name": model}
                    changed = True
                elif (
                    model
                    and isinstance(new_agent.get("model"), Mapping)
                    and not new_agent["model"].get("name")
                ):
                    new_agent["model"] = {**new_agent["model"], "name": model}
                    changed = True
                done = True
                if changed:
                    yield {**rec, "event": {**ev, "trajectory": {**traj, "agent": new_agent}}}
                    continue
        yield rec


def apply_hints(
    events: list[dict[str, Any]],
    *,
    model: str | None = None,
    agent_version: str | None = None,
) -> list[dict[str, Any]]:
    """Backfill optional ``model`` and ``agent_version`` onto the first agent trajectory patch."""
    if not model and not agent_version:
        return events
    return list(iter_apply_hints(events, model=model, agent_version=agent_version))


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
        "timestamp": timestamp or EPOCH_ISO,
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


@overload
def consolidate_events(
    events: Iterable[Mapping[str, Any]],
    *,
    bundle: Literal[True] = True,
    self_contained: bool = False,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> AtifTrajectoriesDocument: ...


@overload
def consolidate_events(
    events: Iterable[Mapping[str, Any]],
    *,
    bundle: Literal[False],
    self_contained: bool = False,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> TrajectoryWithSteps: ...


@overload
def consolidate_events(
    events: Iterable[Mapping[str, Any]],
    *,
    bundle: bool,
    self_contained: bool = False,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps: ...


def consolidate_events(
    events: Iterable[Mapping[str, Any]],
    *,
    bundle: bool = True,
    self_contained: bool = False,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Consolidate ATIF-E event dicts using ``atif[pydantic]``.

    Validates each event mapping directly through the SDK's internal mapping parser
    (avoiding a per-event JSON encode/decode round-trip). Returns an
    :class:`~atif.v2.documents.AtifTrajectoriesDocument` when ``bundle=True`` (default)
    or the primary :class:`~atif.v2.documents.TrajectoryWithSteps` when ``bundle=False``.
    Raises :class:`~atif.errors.MissingExtraError` when ``pydantic`` is not installed.
    """
    from atif.codec import _parse_record_mapping
    from atif.consolidation import consolidate
    from atif.hydration import hydrate
    from atif.v2.models import DocumentMeta
    from atif.v2.records import MetaRecord

    def _iter_records() -> Iterator[Any]:
        if meta_extensions:
            yield MetaRecord(
                meta=DocumentMeta(
                    schema_version="ATIF-v2.0",
                    document_type="events",
                    extensions={k: dict(v) for k, v in meta_extensions.items()},
                )
            )
        for ev in events:
            yield _parse_record_mapping(ev)

    doc = hydrate(consolidate(_iter_records(), self_contained=self_contained), recompute=False)
    if bundle:
        return doc
    if not doc.trajectories:
        raise ValueError("No trajectories produced by consolidating event stream.")
    return doc.trajectories[0]

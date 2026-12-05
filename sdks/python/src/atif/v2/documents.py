"""Non-wire in-memory document models matching ATIF v2.0 Specification Appendix B."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from atif.v2.models import DocumentMeta, Step, Trajectory
from atif.v2.primitives import Role
from atif.v2.records import (
    AtifRecord,
    EventRecord,
    ExtensionRecord,
    MetaRecord,
    SessionRecord,
    StepRecord,
    TrajectoryRecord,
    UnknownRecord,
)

DEFAULT_MAX_DELTA_DEPTH = 256


def _copy_step(step: Step) -> Step:
    """Return a deep, unaliased copy of ``step`` preserving ``model_fields_set`` and extras."""
    return step.model_copy(deep=True)


def _resolve_delta_steps_shallow(
    by_id: Mapping[str, TrajectoryWithSteps],
    trajectory_id: str,
    *,
    max_depth: int = DEFAULT_MAX_DELTA_DEPTH,
) -> list[Step]:
    """Iteratively assemble uncopied effective ``Step`` references for ``trajectory_id``."""
    if max_depth <= 0:
        raise ValueError("max_depth must be positive")
    if trajectory_id not in by_id:
        raise KeyError(f"Trajectory not found: {trajectory_id!r}")

    chain: list[tuple[TrajectoryWithSteps, int | None]] = []
    visited: set[str] = set()
    current_id = trajectory_id

    while True:
        if current_id in visited:
            raise ValueError(
                f"Cycle detected in parent_trajectory_id chain involving {current_id!r}"
            )
        if len(chain) >= max_depth:
            raise ValueError(f"Delta parent chain depth exceeds max_depth ({max_depth})")
        visited.add(current_id)

        current = by_id[current_id]
        traj = current.trajectory
        if traj.parent_steps_excluded is not True:
            chain.append((current, None))
            break

        parent_id = traj.parent_trajectory_id
        if parent_id is None or parent_id not in by_id:
            raise KeyError(
                f"Delta parent trajectory {parent_id!r} required by {current_id!r} not found"
            )
        if current.steps:
            prefix_end = current.steps[0].step_id - 1
        elif traj.first_step_id is not None:
            prefix_end = traj.first_step_id - 1
        else:
            prefix_end = traj.parent_step_id or 0
        chain.append((current, prefix_end))
        current_id = parent_id

    resolved: list[Step] = []
    for bundle, prefix_end in reversed(chain):
        if prefix_end is None:
            resolved = list(bundle.steps)
        else:
            if prefix_end < 0:
                raise ValueError(
                    f"Delta trajectory {bundle.trajectory_id!r} requires invalid negative "
                    f"inherited prefix length ({prefix_end})."
                )
            prefix = [step for step in resolved if step.step_id <= prefix_end]
            if len(prefix) != prefix_end or any(
                step.step_id != idx + 1 for idx, step in enumerate(prefix)
            ):
                actual_ids = [step.step_id for step in prefix]
                missing = sorted(set(range(1, prefix_end + 1)) - set(actual_ids))
                raise ValueError(
                    f"Delta trajectory {bundle.trajectory_id!r} requires contiguous "
                    f"inherited steps 1..{prefix_end} from parent "
                    f"{bundle.trajectory.parent_trajectory_id!r}, but parent chain is "
                    f"missing step_id(s) {missing} (found {actual_ids})."
                )
            resolved = prefix
            resolved.extend(bundle.steps)
    return resolved


def _same_object_sequence(live: Sequence[Any], recorded: Sequence[Any]) -> bool:
    """Return ``True`` iff ``live`` and ``recorded`` contain the exact same objects in order."""
    return len(live) == len(recorded) and all(a is b for a, b in zip(live, recorded, strict=True))


def _is_subseq_plus_tail(live: Sequence[Any], recorded: Sequence[Any]) -> bool:
    """Return ``True`` when surviving ``recorded`` items stay in order with new items only last."""
    rec_pos = {id(obj): (idx, obj) for idx, obj in enumerate(recorded)}
    last_pos = -1
    seen_new = False
    for obj in live:
        entry = rec_pos.get(id(obj))
        if entry is not None and entry[1] is obj:
            if seen_new or entry[0] <= last_pos:
                return False
            last_pos = entry[0]
        else:
            seen_new = True
    return True


class TrajectoryWithSteps(BaseModel):
    """In-memory bundle pairing a consolidated :class:`Trajectory` with its :class:`Step` list.

    When loaded from NDJSON via :func:`atif.load`, original ``TrajectoryRecord`` envelope
    extras (``_record_extra``) and each loaded ``StepRecord``'s own ``session_id``
    presence/value and envelope extras (``_step_envelopes``) are preserved for lossless
    round-tripping in :meth:`to_records`. ``_step_envelopes`` is keyed by ``Step`` object
    identity (``id(step)`` with a strong reference guard), so programmatically appended steps
    or steps replaced with a new object (e.g. ``tws.steps[i] = tws.steps[i].model_copy(...)``)
    fall back to inheriting :attr:`session_id` with no extra envelope keys.
    """

    model_config = ConfigDict(allow_inf_nan=False)

    type: Annotated[Literal["trajectory"], Role.IDENTITY] = "trajectory"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str, Role.IDENTITY]
    trajectory: Trajectory
    steps: list[Step] = Field(default_factory=list)
    _record_extra: dict[str, Any] = PrivateAttr(default_factory=dict)
    _step_envelopes: dict[int, tuple[Step, str | None, dict[str, Any]]] = PrivateAttr(
        default_factory=dict
    )

    def _register_step_envelope(
        self,
        step: Step,
        *,
        session_id: str | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self._step_envelopes[id(step)] = (step, session_id, dict(extra) if extra else {})

    def _build_trajectory_record(self) -> TrajectoryRecord:
        return TrajectoryRecord(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            trajectory=self.trajectory,
            **self._record_extra,
        )

    def _build_step_record(self, step: Step) -> StepRecord:
        entry = self._step_envelopes.get(id(step))
        if entry is not None and entry[0] is step:
            _, step_session_id, step_extra = entry
            return StepRecord(
                session_id=step_session_id,
                trajectory_id=self.trajectory_id,
                step=step,
                **step_extra,
            )
        return StepRecord(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            step=step,
        )

    def _logical_step_envelopes(self) -> list[tuple[str | None, dict[str, Any]]]:
        """Return per-step ``(session_id, extra)`` pairs independent of ``id(step)`` addresses."""
        envelopes: list[tuple[str | None, dict[str, Any]]] = []
        for step in self.steps:
            entry = self._step_envelopes.get(id(step))
            if entry is not None and entry[0] is step:
                envelopes.append((entry[1], entry[2]))
            else:
                envelopes.append((self.session_id, {}))
        return envelopes

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return NotImplemented
        return (
            self.type == other.type
            and self.session_id == other.session_id
            and self.trajectory_id == other.trajectory_id
            and self.trajectory == other.trajectory
            and self.steps == other.steps
            and self._record_extra == other._record_extra
            and self._logical_step_envelopes() == other._logical_step_envelopes()
        )

    def to_records(self) -> list[TrajectoryRecord | StepRecord]:
        """Expand into wire :class:`TrajectoryRecord` followed by its :class:`StepRecord` lines."""
        records: list[TrajectoryRecord | StepRecord] = [self._build_trajectory_record()]
        for step in self.steps:
            records.append(self._build_step_record(step))
        return records


class AtifEventsDocument(BaseModel):
    """In-memory representation of an ATIF v2.0 ``events`` NDJSON document (``.atif-e.jsonl``).

    When loaded via :func:`atif.load`, preserves ``MetaRecord`` envelope extras
    (``_meta_extra``) and original interleaved encounter order whenever ``events`` is
    unmodified (identical object sequence) and ``extensions`` / ``unknown_records`` have not
    been reordered or had items inserted before existing entries. Whenever those lists are
    mutated in a way that contradicts ``_record_order``, :meth:`to_records` uses the live
    lists directly as the source of truth (``events``, then ``extensions``, then
    ``unknown_records``).
    """

    model_config = ConfigDict(allow_inf_nan=False)

    meta: DocumentMeta
    events: list[EventRecord] = Field(default_factory=list)
    extensions: list[ExtensionRecord] = Field(default_factory=list)
    unknown_records: list[UnknownRecord] = Field(default_factory=list)
    _origin: Path | None = PrivateAttr(default=None)
    _meta_extra: dict[str, Any] = PrivateAttr(default_factory=dict)
    _record_order: list[tuple[Literal["event", "extension", "unknown"], Any]] = PrivateAttr(
        default_factory=list
    )

    def _can_replay_order(self) -> bool:
        if not self._record_order:
            return False
        recorded_events = [obj for kind, obj in self._record_order if kind == "event"]
        if not _same_object_sequence(self.events, recorded_events):
            return False
        recorded_exts = [obj for kind, obj in self._record_order if kind == "extension"]
        if not _is_subseq_plus_tail(self.extensions, recorded_exts):
            return False
        recorded_unks = [obj for kind, obj in self._record_order if kind == "unknown"]
        return _is_subseq_plus_tail(self.unknown_records, recorded_unks)

    def to_records(self) -> list[AtifRecord]:
        """Flatten this document into wire :data:`~atif.v2.records.AtifRecord` lines."""
        meta_rec = MetaRecord(meta=self.meta, **self._meta_extra)
        if not self._can_replay_order():
            return [meta_rec, *self.events, *self.extensions, *self.unknown_records]

        live_extensions = {id(ext) for ext in self.extensions}
        live_unknown = {id(unk) for unk in self.unknown_records}
        emitted: set[int] = set()
        out: list[AtifRecord] = [meta_rec]

        for kind, obj in self._record_order:
            obj_id = id(obj)
            if obj_id in emitted:
                continue
            if (
                kind == "event"
                or (kind == "extension" and obj_id in live_extensions)
                or (kind == "unknown" and obj_id in live_unknown)
            ):
                out.append(obj)
                emitted.add(obj_id)

        for ext in self.extensions:
            if id(ext) not in emitted:
                out.append(ext)
        for unk in self.unknown_records:
            if id(unk) not in emitted:
                out.append(unk)
        return out


class AtifTrajectoriesDocument(BaseModel):
    """In-memory representation of an ATIF v2.0 ``trajectories`` document (``.atif.jsonl``).

    When loaded via :func:`atif.load`, preserves ``MetaRecord`` envelope extras
    (``_meta_extra``), per-record envelope extras, per-step ``session_id`` presence, and
    original interleaved encounter order whenever ``sessions``, ``trajectories``, and each
    trajectory's ``steps`` remain identical object sequences and ``extensions`` /
    ``unknown_records`` have not been reordered or inserted before existing entries. Whenever
    any of those lists are mutated, :meth:`to_records` falls back to canonical list order
    (``sessions``, each trajectory followed by its ``steps``, ``extensions``,
    ``unknown_records``).
    """

    model_config = ConfigDict(allow_inf_nan=False)

    meta: DocumentMeta
    sessions: list[SessionRecord] = Field(default_factory=list)
    trajectories: list[TrajectoryWithSteps] = Field(default_factory=list)
    extensions: list[ExtensionRecord] = Field(default_factory=list)
    unknown_records: list[UnknownRecord] = Field(default_factory=list)
    _origin: Path | None = PrivateAttr(default=None)
    _meta_extra: dict[str, Any] = PrivateAttr(default_factory=dict)
    _record_order: list[
        tuple[Literal["session", "trajectory", "step", "extension", "unknown"], Any]
    ] = PrivateAttr(default_factory=list)

    def get_trajectory(self, trajectory_id: str) -> TrajectoryWithSteps | None:
        """Return the :class:`TrajectoryWithSteps` matching ``trajectory_id``, or ``None``."""
        for item in self.trajectories:
            if item.trajectory_id == trajectory_id:
                return item
        return None

    def root_trajectories(self) -> list[TrajectoryWithSteps]:
        """Return all root trajectories (those without ``parent_trajectory_id``)."""
        return [item for item in self.trajectories if item.trajectory.parent_trajectory_id is None]

    def children_of(self, trajectory_id: str) -> list[TrajectoryWithSteps]:
        """Return direct child trajectories whose ``parent_trajectory_id == trajectory_id``."""
        return [
            item
            for item in self.trajectories
            if item.trajectory.parent_trajectory_id == trajectory_id
        ]

    def resolve_delta_steps(
        self,
        trajectory_id: str,
        *,
        max_depth: int = DEFAULT_MAX_DELTA_DEPTH,
    ) -> list[Step]:
        """Return unaliased deep copies of the full step list for ``trajectory_id``.

        Walks ``parent_trajectory_id`` links iteratively (bounded by ``max_depth``). For Delta
        Mode trajectories (``parent_steps_excluded is True``), splices the parent's leading
        prefix steps ``1 .. first_step_id - 1`` (or ``1 .. (parent_step_id or 0)`` when the
        trajectory has zero serialized steps).

        Raises:
            KeyError: If ``trajectory_id`` or a required Delta parent is absent from this document.
            ValueError: If a cycle is detected, Delta chain depth exceeds ``max_depth``, or the
                parent chain does not supply contiguous inherited steps ``1..prefix_end``.
        """
        by_id = {item.trajectory_id: item for item in self.trajectories}
        resolved = _resolve_delta_steps_shallow(by_id, trajectory_id, max_depth=max_depth)
        return [_copy_step(step) for step in resolved]

    def _can_replay_order(self) -> bool:
        if not self._record_order:
            return False
        recorded_sessions = [obj for kind, obj in self._record_order if kind == "session"]
        if not _same_object_sequence(self.sessions, recorded_sessions):
            return False
        recorded_trajs = [obj for kind, obj in self._record_order if kind == "trajectory"]
        if not _same_object_sequence(self.trajectories, recorded_trajs):
            return False
        recorded_steps: dict[int, list[Step]] = {id(tws): [] for tws in recorded_trajs}
        for kind, obj in self._record_order:
            if kind == "step":
                tws, step = obj
                recorded_steps[id(tws)].append(step)
        for tws in self.trajectories:
            if not _same_object_sequence(tws.steps, recorded_steps[id(tws)]):
                return False
        recorded_exts = [obj for kind, obj in self._record_order if kind == "extension"]
        if not _is_subseq_plus_tail(self.extensions, recorded_exts):
            return False
        recorded_unks = [obj for kind, obj in self._record_order if kind == "unknown"]
        return _is_subseq_plus_tail(self.unknown_records, recorded_unks)

    def _logical_record_order(self) -> list[tuple[str, Any]]:
        """Encode effective emission order via positional indices (``O(N)``, address-free)."""
        if not self._can_replay_order():
            out: list[tuple[str, Any]] = [("session", i) for i in range(len(self.sessions))]
            for ti, item in enumerate(self.trajectories):
                out.append(("trajectory", ti))
                for si in range(len(item.steps)):
                    out.append(("step", (ti, si)))
            out.extend(("extension", i) for i in range(len(self.extensions)))
            out.extend(("unknown", i) for i in range(len(self.unknown_records)))
            return out

        sess_idx = {id(s): i for i, s in enumerate(self.sessions)}
        traj_idx = {id(t): i for i, t in enumerate(self.trajectories)}
        step_idx = {
            (id(t), id(s)): (ti, si)
            for ti, t in enumerate(self.trajectories)
            for si, s in enumerate(t.steps)
        }
        ext_idx = {id(e): i for i, e in enumerate(self.extensions)}
        unk_idx = {id(u): i for i, u in enumerate(self.unknown_records)}
        emitted: set[int] = set()
        out = []
        for kind, obj in self._record_order:
            if kind == "step":
                tws, step = obj
                sid = id(step)
                if sid not in emitted:
                    out.append(("step", step_idx[(id(tws), sid)]))
                    emitted.add(sid)
                continue

            obj_id = id(obj)
            if obj_id in emitted:
                continue
            if kind == "session":
                out.append(("session", sess_idx[obj_id]))
                emitted.add(obj_id)
            elif kind == "trajectory":
                out.append(("trajectory", traj_idx[obj_id]))
                emitted.add(obj_id)
            elif kind == "extension" and obj_id in ext_idx:
                out.append(("extension", ext_idx[obj_id]))
                emitted.add(obj_id)
            elif kind == "unknown" and obj_id in unk_idx:
                out.append(("unknown", unk_idx[obj_id]))
                emitted.add(obj_id)

        for i, ext in enumerate(self.extensions):
            if id(ext) not in emitted:
                out.append(("extension", i))
        for i, unk in enumerate(self.unknown_records):
            if id(unk) not in emitted:
                out.append(("unknown", i))
        return out

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return NotImplemented
        return (
            self.meta == other.meta
            and self.sessions == other.sessions
            and self.trajectories == other.trajectories
            and self.extensions == other.extensions
            and self.unknown_records == other.unknown_records
            and self._meta_extra == other._meta_extra
            and self._logical_record_order() == other._logical_record_order()
        )

    def to_records(self) -> list[AtifRecord]:
        """Flatten this document into wire :data:`~atif.v2.records.AtifRecord` lines."""
        meta_rec = MetaRecord(meta=self.meta, **self._meta_extra)
        if not self._can_replay_order():
            records: list[AtifRecord] = [meta_rec, *self.sessions]
            for item in self.trajectories:
                records.extend(item.to_records())
            records.extend(self.extensions)
            records.extend(self.unknown_records)
            return records

        live_extensions = {id(e) for e in self.extensions}
        live_unknown = {id(u) for u in self.unknown_records}
        emitted: set[int] = set()
        out: list[AtifRecord] = [meta_rec]

        for kind, obj in self._record_order:
            if kind == "step":
                tws, step = obj
                step_id = id(step)
                if step_id not in emitted:
                    out.append(tws._build_step_record(step))
                    emitted.add(step_id)
                continue

            obj_id = id(obj)
            if obj_id in emitted:
                continue
            if kind == "trajectory":
                out.append(obj._build_trajectory_record())
                emitted.add(obj_id)
            elif (
                kind == "session"
                or (kind == "extension" and obj_id in live_extensions)
                or (kind == "unknown" and obj_id in live_unknown)
            ):
                out.append(obj)
                emitted.add(obj_id)

        for ext in self.extensions:
            if id(ext) not in emitted:
                out.append(ext)
        for unk in self.unknown_records:
            if id(unk) not in emitted:
                out.append(unk)
        return out


__all__ = [
    "DEFAULT_MAX_DELTA_DEPTH",
    "AtifEventsDocument",
    "AtifTrajectoriesDocument",
    "TrajectoryWithSteps",
]

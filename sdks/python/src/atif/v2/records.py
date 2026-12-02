"""Universal ATIF v2.0 NDJSON record envelopes (``AtifRecord``) and singleton ``TypeAdapter``."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Discriminator, Tag, TypeAdapter

from atif.v2.models import (
    DocumentMeta,
    ExtensionPayload,
    ManifestTrajectory,
    Session,
    Step,
    Trajectory,
    TrajectoryEvent,
    _rebuild_manifest_models,
)
from atif.v2.primitives import Role, WireModel


class MetaRecord(WireModel):
    """Line-1 ``type="meta"`` record envelope."""

    type: Annotated[Literal["meta"], Role.IDENTITY] = "meta"
    meta: DocumentMeta


class EventRecord(WireModel):
    """Streaming ``type="event"`` record envelope."""

    type: Annotated[Literal["event"], Role.IDENTITY] = "event"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    event: TrajectoryEvent


class SessionRecord(WireModel):
    """Consolidated ``type="session"`` record envelope."""

    type: Annotated[Literal["session"], Role.IDENTITY] = "session"
    session_id: Annotated[str, Role.IDENTITY]
    session: Session


ManifestSessionRecord = SessionRecord


class TrajectoryRecord(WireModel):
    """Consolidated ``type="trajectory"`` body record envelope."""

    type: Annotated[Literal["trajectory"], Role.IDENTITY] = "trajectory"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str, Role.IDENTITY]
    trajectory: Trajectory


class ManifestTrajectoryRecord(WireModel):
    """Lightweight ``type="trajectory"`` entry embedded inside ``meta.manifest``."""

    type: Annotated[Literal["trajectory"], Role.IDENTITY] = "trajectory"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str, Role.IDENTITY]
    trajectory: ManifestTrajectory


class StepRecord(WireModel):
    """Consolidated ``type="step"`` record envelope."""

    type: Annotated[Literal["step"], Role.IDENTITY] = "step"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str, Role.IDENTITY]
    step: Step


class ExtensionRecord(WireModel):
    """Standalone pass-through ``type="extension"`` record envelope."""

    type: Annotated[Literal["extension"], Role.IDENTITY] = "extension"
    session_id: Annotated[str | None, Role.IDENTITY] = None
    trajectory_id: Annotated[str | None, Role.IDENTITY] = None
    extension: ExtensionPayload


class UnknownRecord(WireModel):
    """Forward-compatible envelope for unrecognized ``ATIF-v2.x`` record ``type`` values."""

    type: Annotated[str, Role.IDENTITY]


_rebuild_manifest_models(
    session_record_cls=SessionRecord,
    manifest_trajectory_record_cls=ManifestTrajectoryRecord,
)
MetaRecord.model_rebuild()

_KNOWN_RECORD_TYPES: frozenset[str] = frozenset(
    {"meta", "event", "session", "trajectory", "step", "extension"}
)


def _record_tag(value: Any) -> str | None:
    tag = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    if isinstance(tag, str):
        return tag if tag in _KNOWN_RECORD_TYPES else "unknown"
    return None


AtifRecord = Annotated[
    Annotated[MetaRecord, Tag("meta")]
    | Annotated[EventRecord, Tag("event")]
    | Annotated[SessionRecord, Tag("session")]
    | Annotated[TrajectoryRecord, Tag("trajectory")]
    | Annotated[StepRecord, Tag("step")]
    | Annotated[ExtensionRecord, Tag("extension")]
    | Annotated[UnknownRecord, Tag("unknown")],
    Discriminator(_record_tag),
]

# Reused across every NDJSON line to avoid per-line TypeAdapter compilation overhead.
_RECORD_ADAPTER: TypeAdapter[AtifRecord] = TypeAdapter(AtifRecord)

__all__ = [
    "AtifRecord",
    "EventRecord",
    "ExtensionRecord",
    "ManifestSessionRecord",
    "ManifestTrajectoryRecord",
    "MetaRecord",
    "SessionRecord",
    "StepRecord",
    "TrajectoryRecord",
    "UnknownRecord",
]

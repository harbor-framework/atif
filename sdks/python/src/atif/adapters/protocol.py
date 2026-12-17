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

"""Zero-dependency protocols and value types for ATIF v2.0 harness adapters and stores."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, ClassVar, Literal, Protocol, TextIO, runtime_checkable

ENTRY_POINT_GROUP = "atif.adapters"
STORE_ENTRY_POINT_GROUP = "atif.session_stores"
ADAPTER_EXTENSION_NAMESPACE = "com.harborframework.adapter"

PathLike = Path | str | os.PathLike[str]
StreamSource = PathLike | BinaryIO | TextIO
BytesSource = bytes | bytearray | str
AdapterSource = Literal["builtin", "plugin"]

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


def normalize_agent_name(name: str) -> str:
    """Normalize a harness identifier to lowercase hyphen-separated form."""
    return name.strip().lower().replace("_", "-")


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    """Static metadata describing a harness :class:`StreamAdapter` or :class:`SessionStore`."""

    name: str
    label: str
    version: str
    description: str = ""
    source: AdapterSource = "plugin"


@dataclass(frozen=True, slots=True)
class ConvertOptions:
    """Options passed to :meth:`StreamAdapter.iter_events` and :meth:`StoreSession.iter_events`.

    All optional identifiers and hints default to ``None``. Set ``normalize=False`` to omit
    built-in canonical action enrichment (for example, when applying a custom
    :class:`~atif.normalization.ActionNormalizer` or inspecting raw tool calls). Use
    ``adapter_options`` for harness-specific knobs.
    """

    session_id: str | None = None
    trajectory_id: str | None = None
    filename: str | None = None
    model: str | None = None
    agent_version: str | None = None
    normalize: bool = True
    adapter_options: Mapping[str, Any] = _EMPTY_MAPPING


@runtime_checkable
class StreamAdapter(Protocol):
    """Protocol for converting a single binary harness log stream into ATIF v2.0 events."""

    info: ClassVar[AdapterInfo]

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        """Return ``True`` if ``sample`` / ``filename`` looks like this harness's log format."""
        ...

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield ATIF v2.0 ``EventRecord`` dictionaries parsed from ``stream``."""
        ...


@dataclass(frozen=True, slots=True)
class SessionRef:
    """Descriptor for a single session discovered inside a :class:`SessionStore`."""

    agent: str
    session_id: str
    parent_session_id: str | None = None
    etag: str | None = None
    modified_at: float | None = None
    size: int | None = None
    path: Path | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class StoreSession(Protocol):
    """An open handle to a :class:`SessionStore` supporting discovery and event streaming."""

    def discover(self) -> list[SessionRef]:
        """Return discovered sessions (newest-first when timestamps are available)."""
        ...

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield ATIF v2.0 ``EventRecord`` dictionaries for ``ref``."""
        ...

    def close(self) -> None:
        """Release any resources held by this open store session."""
        ...


@runtime_checkable
class SessionStore(Protocol):
    """Protocol for multi-session harness stores (filesystem directories or databases)."""

    info: ClassVar[AdapterInfo]
    default_locations: ClassVar[tuple[str, ...]]

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` for ``location`` (or ``default_locations`` if ``None``)."""
        ...


def has_step_or_action_events(events: Iterable[Mapping[str, Any]]) -> bool:
    """Return ``True`` if ``events`` contains at least one ``step`` or ``action`` event record."""
    for rec in events:
        if rec.get("type") != "event":
            continue
        ev = rec.get("event")
        if isinstance(ev, Mapping) and ("step" in ev or "action" in ev):
            return True
    return False


__all__ = [
    "ADAPTER_EXTENSION_NAMESPACE",
    "ENTRY_POINT_GROUP",
    "STORE_ENTRY_POINT_GROUP",
    "AdapterInfo",
    "AdapterSource",
    "BytesSource",
    "ConvertOptions",
    "PathLike",
    "SessionRef",
    "SessionStore",
    "StoreSession",
    "StreamAdapter",
    "StreamSource",
    "has_step_or_action_events",
    "normalize_agent_name",
]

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

"""Zero-dependency protocols and value types for ATIF v2.0 hub-and-spoke adapters."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Literal, Protocol, TextIO, runtime_checkable

from atif.adapters.formats import (
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    normalize_format_name,
    validate_version_specifier,
)
from atif.findings import Finding, Severity

ENTRY_POINT_GROUP = "atif.adapters"
ADAPTER_EXTENSION_NAMESPACE = "com.harborframework.adapter"

PathLike = Path | str | os.PathLike[str]
StreamSource = PathLike | BinaryIO | TextIO
BytesSource = bytes | bytearray | str
AdapterSource = Literal["builtin", "plugin", "local"]
EmitsFormat = Literal["atif-e@2.0", "atif@2.0"]
AcceptsFormat = Literal["atif@2.0", "atif-e@2.0"]
AdapterCapability = Literal["import", "export", "path_import", "path_export", "store"]

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


def normalize_agent_name(name: str) -> str:
    """Normalize a harness or format identifier to lowercase hyphen-separated form."""
    return normalize_format_name(name)


@dataclass(frozen=True, slots=True)
class ConvertResult:
    """Unified outcome for adapter methods and top-level SDK conversions.

    Used identically at the adapter boundary (:meth:`Importer.import_stream`,
    :meth:`Exporter.export_stream`, :meth:`PathImporter.import_path`,
    :meth:`PathExporter.export_path`) and top-level hub orchestration
    (:func:`~atif.adapters.convert`, :func:`~atif.adapters.convert_stream`,
    :func:`~atif.adapters.dump`). Cross-harness ``A -> ATIF v2.0 -> B`` conversions
    merge findings and ``adapter_ids`` across hops into a single :class:`ConvertResult`.
    """

    records_written: int = 0
    findings: tuple[Finding, ...] = ()
    from_format: str = ""
    to_format: str = ""
    adapter_ids: tuple[str, ...] = ()

    @property
    def has_errors(self) -> bool:
        """Return ``True`` if any finding has ``Severity.ERROR``."""
        return any(f.severity == Severity.ERROR for f in self.findings)

    @property
    def warnings(self) -> tuple[Finding, ...]:
        """Return all ``Severity.WARNING`` findings in order."""
        return tuple(f for f in self.findings if f.severity == Severity.WARNING)


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    """Metadata describing an adapter's identity, version bounds, and capabilities."""

    format: str
    label: str = ""
    version: str = "0.0.0"
    description: str = ""
    source: AdapterSource = "plugin"
    supported_versions: str | None = None
    export_versions: tuple[str, ...] = ()
    emits_format: EmitsFormat = ATIF_V2_EVENTS_FORMAT
    capabilities: tuple[AdapterCapability, ...] = ()
    entry_point: str = ""
    loaded: bool = True

    def __post_init__(self) -> None:
        norm = normalize_format_name(self.format)
        if norm != self.format:
            object.__setattr__(self, "format", norm)
        if not self.label:
            object.__setattr__(self, "label", self.format)
        validate_version_specifier(self.supported_versions)

    @property
    def name(self) -> str:
        """Canonical lowercase hyphen-separated harness name (alias for :attr:`format`)."""
        return self.format


@dataclass(frozen=True, slots=True)
class ConvertOptions:
    """Options passed to adapter import/export and session store calls.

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
class Adapter(Protocol):
    """Base protocol implemented by every ATIF adapter (built-in, plugin, or local)."""

    format: str


@runtime_checkable
class Importer(Adapter, Protocol):
    """Capability protocol for converting a native harness binary stream into ATIF v2.0.

    Optional class/instance attributes read by the SDK with sensible defaults:

    - ``supported_versions: str | None = None`` — PEP 440 range (e.g. ``">=0.177.1,<0.180.0"``)
      or exact version label accepted on import.
    - ``emits_format: Literal["atif-e@2.0", "atif@2.0"] = "atif-e@2.0"`` — wire document type
      written to ``destination``; the core SDK auto-consolidates ``atif-e@2.0`` when the caller
      requests ``atif@2.0``.
    """

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Read native bytes from ``source`` and write ATIF v2.0 NDJSON to ``destination``."""
        ...


@runtime_checkable
class Exporter(Adapter, Protocol):
    """Capability protocol for exporting an ATIF v2.0 binary stream into a native harness format.

    Optional class/instance attributes read by the SDK with sensible defaults:

    - ``export_versions: tuple[str, ...] = ()`` — concrete native wire version(s) this exporter
      can emit (e.g. ``("2.1.34",)``).
    - ``accepts_format: Literal["atif@2.0", "atif-e@2.0"] = "atif@2.0"`` — ATIF v2.0 input
      document type expected on ``source``.
    """

    def export_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        target_version: str | None = None,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Read ATIF v2.0 NDJSON from ``source`` and write native bytes to ``destination``."""
        ...


@runtime_checkable
class PathImporter(Adapter, Protocol):
    """Optional fast-path import protocol for Rust/PyO3 native file I/O or companion-file logs."""

    def import_path(
        self,
        source: Path,
        destination: Path,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Convert native file/directory at ``source`` into ATIF v2.0 at ``destination``."""
        ...


@runtime_checkable
class PathExporter(Adapter, Protocol):
    """Optional fast-path export protocol for Rust/PyO3 native file I/O or multi-file outputs."""

    def export_path(
        self,
        source: Path,
        destination: Path,
        *,
        target_version: str | None = None,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Export an ATIF v2.0 file at ``source`` into native harness output at ``destination``."""
        ...


@runtime_checkable
class EventIteratorAdapter(Adapter, Protocol):
    """Optional pure-Python fast path yielding ATIF-E ``EventRecord`` dicts directly."""

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield ATIF v2.0 ``EventRecord`` dictionaries parsed from ``stream``."""
        ...


@runtime_checkable
class Detectable(Protocol):
    """Optional content-sniffing capability used when ``from_format`` is omitted."""

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        """Return ``True`` if ``sample`` / ``filename`` looks like this harness's format."""
        ...


@dataclass(frozen=True, slots=True)
class SessionRef:
    """Descriptor for a single session discovered inside a :class:`SessionStore`."""

    session_id: str
    agent: str = ""
    parent_session_id: str | None = None
    etag: str | None = None
    modified_at: float | None = None
    size: int | None = None
    path: Path | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    #: Shared storage files (such as a SQLite database) that must never be overwritten.
    backing_files: tuple[Path, ...] = ()

    def source_files(self) -> tuple[Path, ...]:
        """Return every file this session is read from."""
        return (self.path, *self.backing_files) if self.path is not None else self.backing_files


@runtime_checkable
class StoreSession(Protocol):
    """An open handle to a :class:`SessionStore` supporting discovery and session streaming."""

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
class SessionStore(Adapter, Protocol):
    """Capability protocol for multi-session harness stores with explicit lifecycle management."""

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` for ``location`` (or default locations if ``None``)."""
        ...


@runtime_checkable
class SimpleSessionStore(Adapter, Protocol):
    """Lightweight discovery protocol for file-per-session adapters without custom lifecycle."""

    def discover(self, root: Path | None = None) -> Iterable[SessionRef]:
        """Yield :class:`SessionRef` entries under ``root`` (or harness default location)."""
        ...


def adapter_supported_versions(adapter: Any) -> str | None:
    """Return an adapter's declared PEP 440 import version specifier, or ``None``."""
    raw = getattr(adapter, "supported_versions", None)
    if raw is None:
        info = getattr(adapter, "info", None)
        if isinstance(info, AdapterInfo):
            return info.supported_versions
        return None
    if not isinstance(raw, str):
        raise TypeError(f"supported_versions must be str | None, got {type(raw).__name__}.")
    validate_version_specifier(raw)
    return raw


def adapter_export_versions(adapter: Any) -> tuple[str, ...]:
    """Return concrete native wire versions an exporter can emit."""
    raw = getattr(adapter, "export_versions", None)
    if raw is None:
        info = getattr(adapter, "info", None)
        if isinstance(info, AdapterInfo):
            return info.export_versions
        return ()
    if isinstance(raw, str):
        return (raw,)
    return tuple(str(v) for v in raw)


def adapter_emits_format(adapter: Any) -> EmitsFormat:
    """Return the ATIF v2.0 document type emitted by an importer (default ``atif-e@2.0``)."""
    raw = getattr(adapter, "emits_format", None)
    if raw is None:
        info = getattr(adapter, "info", None)
        if isinstance(info, AdapterInfo):
            return info.emits_format
        return ATIF_V2_EVENTS_FORMAT
    norm = str(raw).strip().lower()
    if norm in (ATIF_V2_EVENTS_FORMAT, "atif-e"):
        return ATIF_V2_EVENTS_FORMAT
    if norm in (ATIF_V2_FORMAT, "atif"):
        return ATIF_V2_FORMAT
    raise ValueError(
        f"Adapter emits_format must be {ATIF_V2_EVENTS_FORMAT!r} or {ATIF_V2_FORMAT!r}, "
        f"got {raw!r}."
    )


def adapter_accepts_format(adapter: Any) -> AcceptsFormat:
    """Return the ATIF v2.0 document type accepted by an exporter (default ``atif@2.0``)."""
    raw = getattr(adapter, "accepts_format", None)
    if raw is None:
        return ATIF_V2_FORMAT
    norm = str(raw).strip().lower()
    if norm in (ATIF_V2_FORMAT, "atif"):
        return ATIF_V2_FORMAT
    if norm in (ATIF_V2_EVENTS_FORMAT, "atif-e"):
        return ATIF_V2_EVENTS_FORMAT
    raise ValueError(
        f"Adapter accepts_format must be {ATIF_V2_FORMAT!r} or {ATIF_V2_EVENTS_FORMAT!r}, "
        f"got {raw!r}."
    )


def adapter_default_locations(adapter: Any) -> tuple[str, ...]:
    """Return default filesystem/DB store locations declared on ``adapter``."""
    raw = getattr(adapter, "default_locations", ())
    if not raw:
        return ()
    if isinstance(raw, str):
        return (raw,)
    return tuple(str(loc) for loc in raw)


def adapter_allow_empty_output(adapter: Any) -> bool:
    """Return ``True`` if ``adapter`` explicitly permits valid empty-result outputs (e.g. OTLP)."""
    return bool(getattr(adapter, "allow_empty_output", False))


def adapter_runtime_id(info: AdapterInfo) -> str:
    """Build a diagnostic identifier distinguishing built-in, plugin, and local adapters."""
    if info.entry_point and info.entry_point != info.format:
        return f"{info.format}:{info.entry_point}"
    return f"{info.format}:{info.source}"


def adapter_capabilities(adapter: Any) -> tuple[AdapterCapability, ...]:
    """Inspect which capability protocols ``adapter`` implements."""
    caps: list[AdapterCapability] = []
    if isinstance(adapter, Importer):
        caps.append("import")
    if isinstance(adapter, Exporter):
        caps.append("export")
    if isinstance(adapter, PathImporter):
        caps.append("path_import")
    if isinstance(adapter, PathExporter):
        caps.append("path_export")
    if isinstance(adapter, (SessionStore, SimpleSessionStore)):
        caps.append("store")
    return tuple(caps)


def get_adapter_info(
    adapter: Any,
    *,
    source: AdapterSource | None = None,
    entry_point: str = "",
    fallback_version: str = "0.0.0",
) -> AdapterInfo:
    """Build or enrich an :class:`AdapterInfo` from an adapter instance or class."""
    existing = getattr(adapter, "info", None)
    caps = adapter_capabilities(adapter)
    sup_vers = adapter_supported_versions(adapter)
    exp_vers = adapter_export_versions(adapter)
    emits = adapter_emits_format(adapter)

    if isinstance(existing, AdapterInfo):
        return AdapterInfo(
            format=existing.format,
            label=existing.label,
            version=existing.version,
            description=existing.description,
            source=source if source is not None else existing.source,
            supported_versions=sup_vers if sup_vers is not None else existing.supported_versions,
            export_versions=exp_vers or existing.export_versions,
            emits_format=emits,
            capabilities=caps or existing.capabilities,
            entry_point=entry_point or existing.entry_point,
        )

    raw_fmt = getattr(adapter, "format", None)
    if not isinstance(raw_fmt, str) or not raw_fmt.strip():
        raise TypeError(
            f"Adapter {type(adapter).__name__} must declare a non-empty 'format: str' attribute."
        )
    fmt = normalize_format_name(raw_fmt)
    label = str(getattr(adapter, "label", "") or fmt)
    version = str(getattr(adapter, "version", "") or fallback_version)
    description = str(getattr(adapter, "description", "") or "")
    eff_source: AdapterSource = source if source is not None else "local"
    return AdapterInfo(
        format=fmt,
        label=label,
        version=version,
        description=description,
        source=eff_source,
        supported_versions=sup_vers,
        export_versions=exp_vers,
        emits_format=emits,
        capabilities=caps,
        entry_point=entry_point,
    )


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
    "AcceptsFormat",
    "Adapter",
    "AdapterCapability",
    "AdapterInfo",
    "AdapterSource",
    "BytesSource",
    "ConvertOptions",
    "ConvertResult",
    "Detectable",
    "EmitsFormat",
    "EventIteratorAdapter",
    "Exporter",
    "Finding",
    "Importer",
    "PathExporter",
    "PathImporter",
    "PathLike",
    "SessionRef",
    "SessionStore",
    "Severity",
    "SimpleSessionStore",
    "StoreSession",
    "StreamSource",
    "adapter_accepts_format",
    "adapter_allow_empty_output",
    "adapter_capabilities",
    "adapter_default_locations",
    "adapter_emits_format",
    "adapter_export_versions",
    "adapter_runtime_id",
    "adapter_supported_versions",
    "get_adapter_info",
    "has_step_or_action_events",
    "normalize_agent_name",
]

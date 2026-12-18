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

"""Lazy, cached :class:`AdapterRegistry` with PEP 440 version resolution."""

from __future__ import annotations

import importlib
import io
import os
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, cast

from atif.adapters.discovery import OpenedStore, existing_locations, open_store_session
from atif.adapters.formats import (
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    normalize_format_name,
    parse_format_spec,
    specifier_specificity,
    version_matches,
    version_sort_key,
)
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    ENTRY_POINT_GROUP,
    Adapter,
    AdapterInfo,
    BytesSource,
    ConvertOptions,
    ConvertResult,
    Detectable,
    Exporter,
    Importer,
    PathExporter,
    PathImporter,
    PathLike,
    SessionRef,
    SessionStore,
    SimpleSessionStore,
    StreamSource,
    adapter_capabilities,
    adapter_export_versions,
    adapter_supported_versions,
    get_adapter_info,
)
from atif.adapters.streams import write_event_stream
from atif.errors import AmbiguousAdapterError, UnsupportedFormatError
from atif.findings import Finding

if TYPE_CHECKING:
    from atif.normalization import ActionNormalizer
    from atif.v2.documents import AtifTrajectoriesDocument

_DETECT_PREFIX_BYTES = 65_536
_DETECT_MAX_BYTES = 16 * 1024 * 1024

_BUILTIN_ADAPTERS: dict[str, tuple[str, str]] = {
    "claude-code": ("atif.adapters.claude_code", "ClaudeCodeAdapter"),
    "codex": ("atif.adapters.codex", "CodexAdapter"),
    "cursor": ("atif.adapters.cursor", "CursorAdapter"),
    "otel": ("atif.adapters.otel", "OtelAdapter"),
}


def _is_builtin_ep_value(ep_value: str) -> bool:
    return ep_value == "atif.adapters" or ep_value.startswith(("atif.adapters.", "atif.adapters:"))


def _ep_version(ep: metadata.EntryPoint) -> str:
    return str(getattr(getattr(ep, "dist", None), "version", None) or "0.0.0")


def _load_symbol(mod_name: str, attr_name: str) -> Any:
    return getattr(importlib.import_module(mod_name), attr_name)


def _make_function_adapter(
    adapter_info: AdapterInfo,
    fn: Callable[[BinaryIO, ConvertOptions], Iterable[dict[str, Any]]],
) -> Any:
    """Wrap a bare ``(stream, options) -> Iterable[dict]`` callable as a colocated adapter."""

    class _FunctionImporterAdapter:
        format: ClassVar[str] = adapter_info.format
        info: ClassVar[AdapterInfo] = adapter_info
        supported_versions: ClassVar[str | None] = None
        emits_format: ClassVar[str] = ATIF_V2_EVENTS_FORMAT

        def iter_events(
            self, stream: BinaryIO, *, options: ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            return iter(fn(stream, options or ConvertOptions()))

        def import_stream(
            self,
            source: BinaryIO,
            destination: BinaryIO,
            *,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            return write_event_stream(
                destination,
                self.iter_events(source, options=options),
                options=options,
                meta_extensions={
                    ADAPTER_EXTENSION_NAMESPACE: {
                        "name": adapter_info.format,
                        "version": adapter_info.version,
                    }
                },
            )

    return _FunctionImporterAdapter()


def _coerce_adapter_object(
    raw: Any,
    *,
    ep_name: str = "",
    ep_value: str = "",
    ep_version: str = "0.0.0",
    source: str = "plugin",
) -> Any:
    obj = raw() if isinstance(raw, type) else raw
    if isinstance(obj, Adapter) and adapter_capabilities(obj):
        return obj
    if callable(obj) and ep_name:
        key = normalize_format_name(ep_name)
        info = AdapterInfo(
            format=key,
            label=ep_name,
            version=ep_version,
            description=f"Plugin adapter loaded from {ep_value}",
            source="plugin",
            capabilities=("import",),
            entry_point=ep_name,
        )
        return _make_function_adapter(info, obj)
    origin = (
        f"Entry point {ep_name!r} ({ep_value}) in group {ENTRY_POINT_GROUP!r}"
        if ep_name
        else f"Adapter {type(obj).__name__}"
    )
    raise TypeError(
        f"{origin} must declare 'format: str' and implement at least one capability "
        "(Importer, Exporter, PathImporter, PathExporter, or SessionStore)."
    )


def _stream_filename(stream: Any) -> str | None:
    raw = getattr(stream, "name", None)
    return str(raw) if isinstance(raw, (str, os.PathLike)) else None


def _coerce_bytes(data: BytesSource) -> bytes:
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise TypeError(f"Expected bytes, bytearray, or str; got {type(data).__name__}")


def _read_detect_sample_from_binary(
    fh: BinaryIO, *, filename: str | None, restore_pos: bool
) -> bytes:
    pos = fh.tell() if restore_pos else None
    try:
        is_jsonl = bool(filename and filename.lower().endswith(".jsonl"))
        if not is_jsonl and restore_pos is False:
            try:
                size = os.fstat(fh.fileno()).st_size
            except (OSError, AttributeError, io.UnsupportedOperation):
                size = _DETECT_MAX_BYTES + 1
            if size <= _DETECT_MAX_BYTES:
                return fh.read(_DETECT_MAX_BYTES)
        chunk = fh.read(_DETECT_PREFIX_BYTES)
        if not isinstance(chunk, (bytes, bytearray)):
            raise TypeError(f"Expected binary stream yielding bytes, got {type(chunk).__name__}")
        data = bytes(chunk)
        if len(data) == _DETECT_PREFIX_BYTES and not data.endswith(b"\n"):
            rest = fh.readline(_DETECT_MAX_BYTES - len(data))
            if isinstance(rest, (bytes, bytearray)):
                data += bytes(rest)
        return data
    finally:
        if pos is not None:
            fh.seek(pos)


def _read_detect_sample_from_path(path: Path) -> bytes:
    with path.open("rb") as fh:
        return _read_detect_sample_from_binary(fh, filename=str(path), restore_pos=False)


class AdapterRegistry:
    """Registry for built-in, entry-point plugin, and locally registered ATIF adapters.

    Use :meth:`default` for a registry pre-populated with built-ins and installed
    ``atif.adapters`` entry points, or instantiate ``AdapterRegistry()`` with
    ``include_builtins=False, include_entry_points=False`` for a clean isolated registry.
    """

    def __init__(
        self,
        *,
        include_builtins: bool = False,
        include_entry_points: bool = False,
    ) -> None:
        self._include_builtins = include_builtins
        self._include_entry_points = include_entry_points
        self._local: list[tuple[AdapterInfo, Any]] = []
        self._entry_points_cache: tuple[metadata.EntryPoint, ...] | None = None
        self._plugin_loaded: dict[str, tuple[AdapterInfo, Any]] = {}
        self._builtin_cache: dict[str, Any] = {}
        self._builtin_info_cache: dict[str, AdapterInfo] = {}

    @classmethod
    def default(cls) -> AdapterRegistry:
        """Create a registry backed by built-in adapters and ``atif.adapters`` entry points."""
        return cls(include_builtins=True, include_entry_points=True)

    def reset_cache(self) -> None:
        """Clear cached entry-point scans and lazily instantiated adapters (keeps locals)."""
        self._entry_points_cache = None
        self._plugin_loaded.clear()
        self._builtin_cache.clear()
        self._builtin_info_cache.clear()

    def register(self, adapter: Any) -> AdapterInfo:
        """Register a local adapter instance or class (overrides plugins and built-ins)."""
        obj = _coerce_adapter_object(adapter, source="local")
        info = get_adapter_info(obj, source="local")
        # Replace any prior local adapter with the same (format, supported_versions).
        self._local = [
            (existing_info, existing_obj)
            for existing_info, existing_obj in self._local
            if not (
                existing_info.format == info.format
                and existing_info.supported_versions == info.supported_versions
                and existing_info.export_versions == info.export_versions
            )
        ]
        self._local.append((info, obj))
        return info

    def _iter_plugin_entry_points(self) -> tuple[metadata.EntryPoint, ...]:
        if not self._include_entry_points:
            return ()
        if self._entry_points_cache is None:
            eps = tuple(
                ep
                for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)
                if not _is_builtin_ep_value(ep.value)
            )
            self._entry_points_cache = eps
        return self._entry_points_cache

    def _load_plugin_ep(self, ep: metadata.EntryPoint) -> tuple[AdapterInfo, Any]:
        ep_key = f"{ep.name}={ep.value}"
        cached = self._plugin_loaded.get(ep_key)
        if cached is not None:
            return cached
        ver = _ep_version(ep)
        obj = _coerce_adapter_object(
            ep.load(),
            ep_name=ep.name,
            ep_value=ep.value,
            ep_version=ver,
            source="plugin",
        )
        info = get_adapter_info(
            obj,
            source="plugin",
            entry_point=ep.name,
            fallback_version=ver,
        )
        pair = (info, obj)
        self._plugin_loaded[ep_key] = pair
        return pair

    def _builtin_info(self, key: str) -> AdapterInfo:
        cached = self._builtin_info_cache.get(key)
        if cached is not None:
            return cached
        adapter = self._get_builtin(key)
        info = get_adapter_info(adapter, source="builtin", entry_point=key)
        self._builtin_info_cache[key] = info
        return info

    def _get_builtin(self, key: str) -> Any:
        cached = self._builtin_cache.get(key)
        if cached is not None:
            return cached
        cls = _load_symbol(*_BUILTIN_ADAPTERS[key])
        inst = cls()
        self._builtin_cache[key] = inst
        return inst

    def list_adapters(self) -> list[AdapterInfo]:
        """Return adapter metadata without calling ``ep.load()`` on unloaded plugins."""
        by_key: dict[tuple[str, str | None, str], AdapterInfo] = {}
        if self._include_builtins:
            for key in _BUILTIN_ADAPTERS:
                info = self._builtin_info(key)
                by_key[(info.format, info.supported_versions, "")] = info

        for ep in self._iter_plugin_entry_points():
            ep_key = f"{ep.name}={ep.value}"
            loaded = self._plugin_loaded.get(ep_key)
            if loaded is not None:
                info = loaded[0]
                # Plugin overrides builtin with same (format, supported_versions)
                by_key.pop((info.format, info.supported_versions, ""), None)
                by_key[(info.format, info.supported_versions, info.entry_point)] = info
            else:
                norm = normalize_format_name(ep.name)
                by_key.pop((norm, None, ""), None)
                by_key[(norm, None, ep.name)] = AdapterInfo(
                    format=norm,
                    label=ep.name,
                    version=_ep_version(ep),
                    description=f"Plugin adapter ({ep.value})",
                    source="plugin",
                    entry_point=ep.name,
                )

        for info, _ in self._local:
            by_key.pop((info.format, info.supported_versions, ""), None)
            by_key[(info.format, info.supported_versions, "local")] = info

        return sorted(
            by_key.values(), key=lambda a: (a.format, a.supported_versions or "", a.entry_point)
        )

    def list_stores(self) -> list[AdapterInfo]:
        """Return metadata for adapters providing a :class:`SessionStore` (lazy)."""
        out: list[AdapterInfo] = []
        seen_formats: set[str] = set()
        for info, obj in self._local:
            if isinstance(obj, (SessionStore, SimpleSessionStore)):
                out.append(info)
                seen_formats.add(info.format)
        for ep in self._iter_plugin_entry_points():
            ep_key = f"{ep.name}={ep.value}"
            loaded = self._plugin_loaded.get(ep_key)
            if loaded is not None:
                info, obj = loaded
                if isinstance(obj, (SessionStore, SimpleSessionStore)):
                    out.append(info)
                    seen_formats.add(info.format)
        if self._include_builtins:
            for key in _BUILTIN_ADAPTERS:
                if key in seen_formats:
                    continue
                adapter = self._get_builtin(key)
                if isinstance(adapter, (SessionStore, SimpleSessionStore)):
                    out.append(self._builtin_info(key))
        out.sort(key=lambda a: a.format)
        return out

    def _candidates_for_format(self, fmt: str) -> list[tuple[int, AdapterInfo, Any]]:
        """Return ``(source_rank, info, adapter)`` candidates matching ``fmt``.

        Source rank: local (2) > plugin (1) > builtin (0).
        """
        norm = normalize_format_name(fmt)
        candidates: list[tuple[int, AdapterInfo, Any]] = []

        for info, obj in self._local:
            if info.format == norm:
                candidates.append((2, info, obj))

        # First load entry points whose name matches `norm` or `norm-*`.
        remaining_eps: list[metadata.EntryPoint] = []
        for ep in self._iter_plugin_entry_points():
            ep_norm = normalize_format_name(ep.name)
            if ep_norm == norm or ep_norm.startswith(f"{norm}-"):
                info, obj = self._load_plugin_ep(ep)
                if info.format == norm:
                    candidates.append((1, info, obj))
            else:
                remaining_eps.append(ep)

        # If no plugin matched by entry-point key prefix, inspect any remaining plugins lazily
        # (handles custom entry-point keys registering another canonical format name).
        if not candidates and remaining_eps:
            for ep in remaining_eps:
                info, obj = self._load_plugin_ep(ep)
                if info.format == norm:
                    candidates.append((1, info, obj))

        if self._include_builtins and norm in _BUILTIN_ADAPTERS:
            info = self._builtin_info(norm)
            candidates.append((0, info, self._get_builtin(norm)))

        return candidates

    def _all_loaded_adapters(self) -> list[tuple[int, AdapterInfo, Any]]:
        """Load and return all registered adapters ordered local > plugin > builtin."""
        out: list[tuple[int, AdapterInfo, Any]] = []
        seen_local_keys: set[tuple[str, str | None]] = set()
        for info, obj in self._local:
            out.append((2, info, obj))
            seen_local_keys.add((info.format, info.supported_versions))

        seen_plugin_keys: set[tuple[str, str | None]] = set()
        for ep in self._iter_plugin_entry_points():
            info, obj = self._load_plugin_ep(ep)
            key = (info.format, info.supported_versions)
            if key in seen_local_keys:
                continue
            out.append((1, info, obj))
            seen_plugin_keys.add(key)

        if self._include_builtins:
            for bkey in _BUILTIN_ADAPTERS:
                info = self._builtin_info(bkey)
                key = (info.format, info.supported_versions)
                if key in seen_local_keys or key in seen_plugin_keys:
                    continue
                out.append((0, info, self._get_builtin(bkey)))
        return out

    def get_adapter(self, format_spec: str) -> Any:
        """Resolve a registered adapter by format name (or ``{format}@{version}``)."""
        spec = parse_format_spec(format_spec, canonicalize_atif=False)
        candidates = self._candidates_for_format(spec.format)
        if not candidates:
            available = ", ".join(sorted({a.format for a in self.list_adapters()}))
            raise UnsupportedFormatError(
                f"Unknown adapter {format_spec!r}. Available adapters: {available}"
            )
        if spec.version is not None:
            matched = [
                c
                for c in candidates
                if version_matches(spec.version, adapter_supported_versions(c[2]))
                or spec.version in adapter_export_versions(c[2])
            ]
            if not matched:
                raise UnsupportedFormatError(
                    f"No adapter for {spec.format!r} supports version {spec.version!r}."
                )
            candidates = matched
        best_rank = max(c[0] for c in candidates)
        top = [c for c in candidates if c[0] == best_rank]
        if len(top) == 1:
            return top[0][2]
        if spec.version is not None:
            scored = [(specifier_specificity(adapter_supported_versions(c[2])), c) for c in top]
            max_spec = max(s for s, _ in scored)
            best = [c for s, c in scored if s == max_spec]
            if len(best) == 1:
                return best[0][2]
        else:
            unbounded = [c for c in top if adapter_supported_versions(c[2]) is None]
            if len(unbounded) == 1:
                return unbounded[0][2]
        names = tuple(c[1].entry_point or c[1].format for c in top)
        raise AmbiguousAdapterError(
            f"Multiple adapters matched {format_spec!r}; pin a version with '{spec.format}@<ver>'.",
            matches=names,
        )

    def get_importer(self, format_spec: str) -> Importer | PathImporter:
        """Resolve an :class:`Importer` (or :class:`PathImporter`) matching ``format_spec``."""
        spec = parse_format_spec(format_spec, canonicalize_atif=False)
        all_candidates = self._candidates_for_format(spec.format)
        if not all_candidates:
            available = ", ".join(sorted({a.format for a in self.list_adapters()}))
            raise UnsupportedFormatError(
                f"Unknown adapter {format_spec!r}. Available adapters: {available}"
            )
        importers = [c for c in all_candidates if isinstance(c[2], (Importer, PathImporter))]
        if not importers:
            caps = ", ".join(adapter_capabilities(all_candidates[0][2])) or "none"
            raise UnsupportedFormatError(
                f"Adapter {spec.format!r} does not implement Importer/PathImporter "
                f"(capabilities: {caps})."
            )
        matched = [
            c for c in importers if version_matches(spec.version, adapter_supported_versions(c[2]))
        ]
        if not matched:
            ranges = sorted({adapter_supported_versions(c[2]) or "*" for c in importers})
            raise UnsupportedFormatError(
                f"No importer for {spec.format!r} matches version {spec.version!r} "
                f"(supported: {', '.join(ranges)})."
            )

        # Precedence: higher source rank wins when overriding the same version spec;
        # among surviving candidates, prefer highest version specificity when pinned.
        by_spec: dict[str | None, list[tuple[int, AdapterInfo, Any]]] = {}
        for item in matched:
            by_spec.setdefault(adapter_supported_versions(item[2]), []).append(item)
        filtered: list[tuple[int, AdapterInfo, Any]] = []
        for group in by_spec.values():
            max_rank = max(item[0] for item in group)
            filtered.extend(item for item in group if item[0] == max_rank)

        if len(filtered) == 1:
            return cast(Importer | PathImporter, filtered[0][2])

        if spec.version is not None:
            scored = [
                (specifier_specificity(adapter_supported_versions(c[2])), c[0], c) for c in filtered
            ]
            best_pair = max((s, r) for s, r, _ in scored)
            winners = [c for s, r, c in scored if (s, r) == best_pair]
            if len(winners) == 1:
                return cast(Importer | PathImporter, winners[0][2])
        else:
            max_rank = max(c[0] for c in filtered)
            top_rank = [c for c in filtered if c[0] == max_rank]
            if len(top_rank) == 1:
                return cast(Importer | PathImporter, top_rank[0][2])
            unbounded = [c for c in top_rank if adapter_supported_versions(c[2]) is None]
            if len(unbounded) == 1:
                return cast(Importer | PathImporter, unbounded[0][2])

        names = tuple(c[1].entry_point or c[1].format for c in filtered)
        raise AmbiguousAdapterError(
            f"Multiple importers matched {format_spec!r}; specify '{spec.format}@<version>'.",
            matches=names,
        )

    def get_exporter(self, format_spec: str) -> tuple[Exporter | PathExporter, str | None]:
        """Resolve an :class:`Exporter` (or :class:`PathExporter`) and concrete target version."""
        spec = parse_format_spec(format_spec, canonicalize_atif=False)
        all_candidates = self._candidates_for_format(spec.format)
        if not all_candidates:
            available = ", ".join(sorted({a.format for a in self.list_adapters()}))
            raise UnsupportedFormatError(
                f"Unknown adapter {format_spec!r}. Available adapters: {available}"
            )
        exporters = [c for c in all_candidates if isinstance(c[2], (Exporter, PathExporter))]
        if not exporters:
            raise UnsupportedFormatError(
                f"Adapter {spec.format!r} does not implement Exporter (import-only)."
            )

        if spec.version is not None:
            exact = [c for c in exporters if spec.version in adapter_export_versions(c[2])]
            wild = [c for c in exporters if not adapter_export_versions(c[2])]
            pool = exact or wild
            if not pool:
                avail = sorted({v for c in exporters for v in adapter_export_versions(c[2])})
                raise UnsupportedFormatError(
                    f"Adapter {spec.format!r} does not support exporting version {spec.version!r} "
                    f"(supported export versions: {', '.join(avail)})."
                )
            max_rank = max(c[0] for c in pool)
            winners = [c for c in pool if c[0] == max_rank]
            if len(winners) > 1:
                raise AmbiguousAdapterError(
                    f"Multiple exporters matched {format_spec!r}.",
                    matches=tuple(c[1].entry_point or c[1].format for c in winners),
                )
            return cast(Exporter | PathExporter, winners[0][2]), spec.version

        max_rank = max(c[0] for c in exporters)
        winners = [c for c in exporters if c[0] == max_rank]
        if len(winners) > 1:
            raise AmbiguousAdapterError(
                f"Multiple exporters registered for {spec.format!r}; "
                f"specify '{spec.format}@<version>'.",
                matches=tuple(c[1].entry_point or c[1].format for c in winners),
            )
        chosen = winners[0][2]
        vers = adapter_export_versions(chosen)
        default_ver = max(vers, key=version_sort_key) if vers else None
        return cast(Exporter | PathExporter, chosen), default_ver

    def find_session_store(self, format_spec: str) -> SessionStore | SimpleSessionStore | None:
        """Resolve a :class:`SessionStore` / :class:`SimpleSessionStore` for ``format_spec``."""
        spec = parse_format_spec(format_spec, canonicalize_atif=False)
        candidates = [
            c
            for c in self._candidates_for_format(spec.format)
            if isinstance(c[2], (SessionStore, SimpleSessionStore))
        ]
        if not candidates:
            return None
        max_rank = max(c[0] for c in candidates)
        winners = [c for c in candidates if c[0] == max_rank]
        return cast(SessionStore | SimpleSessionStore, winners[0][2])

    def get_session_store(self, format_spec: str) -> SessionStore | SimpleSessionStore:
        """Resolve a session store by harness name, raising if absent."""
        store = self.find_session_store(format_spec)
        if store is None:
            available = ", ".join(s.format for s in self.list_stores())
            raise UnsupportedFormatError(
                f"Unknown session store {format_spec!r}. Available stores: {available}"
            )
        return store

    def detect_bytes(self, data: BytesSource, *, filename: str | None = None) -> str | None:
        """Return the unique registered adapter format name matching ``data``, or ``None``."""
        sample = _coerce_bytes(data)
        matches: list[str] = []
        seen_formats: set[str] = set()
        for _, info, adapter in self._all_loaded_adapters():
            if info.format in seen_formats:
                continue
            if not isinstance(adapter, Detectable):
                continue
            if adapter.detect(sample, filename=filename):
                seen_formats.add(info.format)
                matches.append(info.format)
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]
        raise AmbiguousAdapterError(
            f"Multiple adapters matched input ({', '.join(matches)}); "
            "pass from_format=<name> explicitly.",
            matches=tuple(matches),
        )

    def detect(self, source: StreamSource, *, filename: str | None = None) -> str | None:
        """Return the unique registered adapter format matching a path or seekable stream."""
        if isinstance(source, (bytes, bytearray)):
            raise TypeError(
                "Expected a file path or stream; use detect_adapter_bytes() for raw bytes."
            )
        if isinstance(source, (str, os.PathLike)):
            path = Path(source).expanduser()
            sample = _read_detect_sample_from_path(path)
            return self.detect_bytes(sample, filename=filename or str(path))
        if isinstance(source, io.TextIOBase):
            if not source.seekable():
                raise UnsupportedFormatError(
                    "Cannot auto-detect adapter from a non-seekable text stream; "
                    "pass from_format=<name> explicitly."
                )
            pos = source.tell()
            try:
                text_chunk = source.read(_DETECT_PREFIX_BYTES)
                if len(text_chunk) == _DETECT_PREFIX_BYTES and not text_chunk.endswith("\n"):
                    text_chunk += source.readline()
            finally:
                source.seek(pos)
            return self.detect_bytes(
                text_chunk.encode("utf-8"), filename=filename or _stream_filename(source)
            )
        if hasattr(source, "read"):
            bin_stream = cast(BinaryIO, source)
            if not bin_stream.seekable():
                raise UnsupportedFormatError(
                    "Cannot auto-detect adapter from a non-seekable binary stream; "
                    "pass from_format=<name> explicitly."
                )
            eff_name = filename or _stream_filename(bin_stream)
            sample = _read_detect_sample_from_binary(
                bin_stream, filename=eff_name, restore_pos=True
            )
            return self.detect_bytes(sample, filename=eff_name)
        raise TypeError(
            f"Expected a file path (str | os.PathLike) or open stream; got {type(source).__name__}."
        )

    # --- High-level SDK delegation methods (implemented via engine) ---

    def convert(
        self,
        source: PathLike,
        destination: PathLike,
        *,
        from_format: str | Importer | PathImporter | None = None,
        to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
    ) -> ConvertResult:
        """Convert a file at ``source`` to ``destination`` via the ATIF v2.0 hub."""
        from atif.adapters.engine import run_convert_file

        return run_convert_file(
            self,
            source,
            destination,
            from_format=from_format,
            to_format=to_format,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
        )

    def convert_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        from_format: str | Importer | None = None,
        to_format: str | Exporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
    ) -> ConvertResult:
        """Convert binary stream ``source`` to ``destination`` via the ATIF v2.0 hub."""
        from atif.adapters.engine import run_convert_stream

        return run_convert_stream(
            self,
            source,
            destination,
            from_format=from_format,
            to_format=to_format,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
        )

    def load(
        self,
        source: StreamSource,
        *,
        from_format: str | Importer | PathImporter | None = None,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> AtifTrajectoriesDocument:
        """Load a native log path or stream into a consolidated ``AtifTrajectoriesDocument``."""
        from atif.adapters.engine import run_load

        return run_load(
            self,
            source,
            from_format=from_format,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
            on_finding=on_finding,
        )

    def load_bytes(
        self,
        data: BytesSource,
        *,
        from_format: str | Importer | None = None,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> AtifTrajectoriesDocument:
        """Load an in-memory native payload into a consolidated ``AtifTrajectoriesDocument``."""
        from atif.adapters.engine import run_load_bytes

        return run_load_bytes(
            self,
            data,
            from_format=from_format,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
            on_finding=on_finding,
        )

    def dump(
        self,
        document: AtifTrajectoriesDocument,
        destination: PathLike,
        *,
        to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Export an ``AtifTrajectoriesDocument`` to ``destination`` in ``to_format``."""
        from atif.adapters.engine import run_dump

        return run_dump(self, document, destination, to_format=to_format, options=options)

    def dump_bytes(
        self,
        document: AtifTrajectoriesDocument,
        *,
        to_format: str | Exporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> bytes:
        """Export an ``AtifTrajectoriesDocument`` to ``bytes`` in ``to_format``."""
        from atif.adapters.engine import run_dump_bytes

        return run_dump_bytes(
            self, document, to_format=to_format, options=options, on_finding=on_finding
        )

    def iter_events(
        self,
        source: StreamSource,
        *,
        from_format: str | Importer | None = None,
        options: ConvertOptions | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream ATIF-E ``EventRecord`` dicts from a file path or open stream (zero-dep)."""
        from atif.adapters.engine import run_iter_events

        return run_iter_events(self, source, from_format=from_format, options=options)

    def iter_events_bytes(
        self,
        data: BytesSource,
        *,
        from_format: str | Importer | None = None,
        options: ConvertOptions | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream ATIF-E ``EventRecord`` dicts from an in-memory payload (zero-dep)."""
        from atif.adapters.engine import run_iter_events_bytes

        return run_iter_events_bytes(self, data, from_format=from_format, options=options)

    def open_store(
        self,
        format: str | SessionStore | SimpleSessionStore,
        *,
        location: PathLike | None = None,
    ) -> AbstractContextManager[OpenedStore]:
        """Open a high-level :class:`OpenedStore` handle for a registered or local store."""
        from atif.adapters.engine import run_open_store

        return run_open_store(self, format, location=location)

    def discover_sessions(
        self,
        from_format: str | SessionStore | SimpleSessionStore | None = None,
        *,
        location: PathLike | None = None,
        roots: Sequence[PathLike] | None = None,
        limit: int | None = None,
    ) -> list[SessionRef]:
        """Discover sessions sorted newest-first across registered or provided session stores."""
        from atif.adapters.engine import run_discover_sessions

        return run_discover_sessions(self, from_format, location=location, roots=roots, limit=limit)

    def load_session(
        self,
        from_format: str | SessionStore | SimpleSessionStore,
        session_id: str,
        *,
        location: PathLike | None = None,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> AtifTrajectoriesDocument:
        """Load a single session by ``session_id`` into an ``AtifTrajectoriesDocument``."""
        with self.open_store(from_format, location=location) as store:
            return store.load(
                session_id,
                options=options,
                self_contained=self_contained,
                normalizer=normalizer,
                on_finding=on_finding,
            )

    def load_all(
        self,
        from_format: str | SessionStore | SimpleSessionStore,
        *,
        location: PathLike | None = None,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
    ) -> list[tuple[SessionRef, AtifTrajectoriesDocument]]:
        """Load every discovered session from ``from_format``'s store."""
        out: list[tuple[SessionRef, AtifTrajectoriesDocument]] = []
        with self.open_store(from_format, location=location) as store:
            for ref in store.discover():
                doc = store.load(
                    ref,
                    options=options,
                    self_contained=self_contained,
                    normalizer=normalizer,
                )
                out.append((ref, doc))
        return out


_DEFAULT_REGISTRY = AdapterRegistry.default()


def reset_registry_cache() -> None:
    """Clear cached entry-point scans and lazily instantiated built-in/plugin adapters."""
    _DEFAULT_REGISTRY.reset_cache()


def list_adapters() -> list[AdapterInfo]:
    """Return metadata for all built-in and installed plugin adapters without loading plugins."""
    return _DEFAULT_REGISTRY.list_adapters()


def list_stores() -> list[AdapterInfo]:
    """Return metadata for adapters providing a :class:`SessionStore`."""
    return _DEFAULT_REGISTRY.list_stores()


def get_adapter(format_spec: str) -> Any:
    """Resolve and cache a registered adapter by format name or ``{format}@{version}``."""
    return _DEFAULT_REGISTRY.get_adapter(format_spec)


def get_importer(format_spec: str) -> Importer | PathImporter:
    """Resolve an :class:`Importer` or :class:`PathImporter` matching ``format_spec``."""
    return _DEFAULT_REGISTRY.get_importer(format_spec)


def get_exporter(format_spec: str) -> tuple[Exporter | PathExporter, str | None]:
    """Resolve an :class:`Exporter` or :class:`PathExporter` and target version."""
    return _DEFAULT_REGISTRY.get_exporter(format_spec)


def find_session_store(format_spec: str) -> SessionStore | SimpleSessionStore | None:
    """Resolve a session store for ``format_spec``, or return ``None``."""
    return _DEFAULT_REGISTRY.find_session_store(format_spec)


def get_session_store(format_spec: str) -> SessionStore | SimpleSessionStore:
    """Resolve a session store for ``format_spec``, raising if absent."""
    return _DEFAULT_REGISTRY.get_session_store(format_spec)


def existing_log_roots(format_spec: str) -> list[Path]:
    """Return expanded, existing non-symlink default log locations for ``format_spec``."""
    store = find_session_store(format_spec)
    if store is None:
        return []
    return existing_locations(store)


def adapter_meta_extensions(
    adapter_or_info: Any,
) -> dict[str, dict[str, str]]:
    """Build ``meta.extensions`` provenance recording the adapter format name and version."""
    if isinstance(adapter_or_info, str):
        info = get_adapter_info(get_adapter(adapter_or_info))
    elif isinstance(adapter_or_info, AdapterInfo):
        info = adapter_or_info
    else:
        info = get_adapter_info(adapter_or_info)
    return {
        ADAPTER_EXTENSION_NAMESPACE: {
            "name": info.format,
            "version": info.version,
        }
    }


def detect_adapter_bytes(data: BytesSource, *, filename: str | None = None) -> str | None:
    """Return the unique registered adapter format name matching ``data``, or ``None``."""
    return _DEFAULT_REGISTRY.detect_bytes(data, filename=filename)


def detect_adapter(source: StreamSource, *, filename: str | None = None) -> str | None:
    """Return the unique registered adapter format matching a file path or seekable stream."""
    return _DEFAULT_REGISTRY.detect(source, filename=filename)


def convert(
    source: PathLike,
    destination: PathLike,
    *,
    from_format: str | Importer | PathImporter | None = None,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> ConvertResult:
    """Convert ``source`` file to ``destination`` file via the ATIF v2.0 hub."""
    return _DEFAULT_REGISTRY.convert(
        source,
        destination,
        from_format=from_format,
        to_format=to_format,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
    )


def convert_stream(
    source: BinaryIO,
    destination: BinaryIO,
    *,
    from_format: str | Importer | None = None,
    to_format: str | Exporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> ConvertResult:
    """Convert binary stream ``source`` into ``destination`` via the ATIF v2.0 hub."""
    return _DEFAULT_REGISTRY.convert_stream(
        source,
        destination,
        from_format=from_format,
        to_format=to_format,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
    )


def load(
    source: StreamSource,
    *,
    from_format: str | Importer | PathImporter | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> AtifTrajectoriesDocument:
    """Load a native harness log path or stream into an ``AtifTrajectoriesDocument``."""
    return _DEFAULT_REGISTRY.load(
        source,
        from_format=from_format,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
        on_finding=on_finding,
    )


def load_bytes(
    data: BytesSource,
    *,
    from_format: str | Importer | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> AtifTrajectoriesDocument:
    """Load an in-memory native harness payload into an ``AtifTrajectoriesDocument``."""
    return _DEFAULT_REGISTRY.load_bytes(
        data,
        from_format=from_format,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
        on_finding=on_finding,
    )


def dump(
    document: AtifTrajectoriesDocument,
    destination: PathLike,
    *,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
) -> ConvertResult:
    """Export an ``AtifTrajectoriesDocument`` to ``destination`` in ``to_format``."""
    return _DEFAULT_REGISTRY.dump(document, destination, to_format=to_format, options=options)


def dump_bytes(
    document: AtifTrajectoriesDocument,
    *,
    to_format: str | Exporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> bytes:
    """Export an ``AtifTrajectoriesDocument`` to ``bytes`` in ``to_format``."""
    return _DEFAULT_REGISTRY.dump_bytes(
        document, to_format=to_format, options=options, on_finding=on_finding
    )


def iter_events(
    source: StreamSource,
    *,
    from_format: str | Importer | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF v2.0 ``EventRecord`` dicts from a file path or open stream (zero-dep)."""
    return _DEFAULT_REGISTRY.iter_events(source, from_format=from_format, options=options)


def iter_events_bytes(
    data: BytesSource,
    *,
    from_format: str | Importer | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF v2.0 ``EventRecord`` dicts from an in-memory payload (zero-dep)."""
    return _DEFAULT_REGISTRY.iter_events_bytes(data, from_format=from_format, options=options)


def open_store(
    format: str | SessionStore | SimpleSessionStore,
    *,
    location: PathLike | None = None,
) -> AbstractContextManager[OpenedStore]:
    """Open a high-level :class:`OpenedStore` context manager for a registered or local store."""
    return _DEFAULT_REGISTRY.open_store(format, location=location)


def discover_sessions(
    from_format: str | SessionStore | SimpleSessionStore | None = None,
    *,
    location: PathLike | None = None,
    roots: Sequence[PathLike] | None = None,
    limit: int | None = None,
) -> list[SessionRef]:
    """Discover sessions sorted newest-first across registered or provided session stores."""
    return _DEFAULT_REGISTRY.discover_sessions(
        from_format, location=location, roots=roots, limit=limit
    )


def load_session(
    from_format: str | SessionStore | SimpleSessionStore,
    session_id: str,
    *,
    location: PathLike | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> AtifTrajectoriesDocument:
    """Load a single session by ``session_id`` into an ``AtifTrajectoriesDocument``."""
    return _DEFAULT_REGISTRY.load_session(
        from_format,
        session_id,
        location=location,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
        on_finding=on_finding,
    )


def load_all(
    from_format: str | SessionStore | SimpleSessionStore,
    *,
    location: PathLike | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> list[tuple[SessionRef, AtifTrajectoriesDocument]]:
    """Load every discovered session from ``from_format``'s store."""
    return _DEFAULT_REGISTRY.load_all(
        from_format,
        location=location,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
    )


__all__ = [
    "AdapterRegistry",
    "adapter_meta_extensions",
    "convert",
    "convert_stream",
    "detect_adapter",
    "detect_adapter_bytes",
    "discover_sessions",
    "dump",
    "dump_bytes",
    "existing_log_roots",
    "find_session_store",
    "get_adapter",
    "get_exporter",
    "get_importer",
    "get_session_store",
    "iter_events",
    "iter_events_bytes",
    "list_adapters",
    "list_stores",
    "load",
    "load_all",
    "load_bytes",
    "load_session",
    "open_store",
    "open_store_session",
    "reset_registry_cache",
]

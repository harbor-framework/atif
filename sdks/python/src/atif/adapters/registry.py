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

"""Lazy, cached registry, detection, streaming conversion, and store orchestration."""

from __future__ import annotations

import importlib
import io
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, cast

from atif.adapters._common.events import consolidate_events, iter_apply_hints
from atif.adapters.discovery import existing_locations
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    ENTRY_POINT_GROUP,
    STORE_ENTRY_POINT_GROUP,
    AdapterInfo,
    BytesSource,
    ConvertOptions,
    PathLike,
    SessionRef,
    SessionStore,
    StreamAdapter,
    StreamSource,
    normalize_agent_name,
)
from atif.errors import AmbiguousAdapterError, UnsupportedFormatError

if TYPE_CHECKING:
    from atif.normalization import ActionNormalizer
    from atif.v2.documents import AtifTrajectoriesDocument

_DETECT_PREFIX_BYTES = 65_536
_DETECT_MAX_BYTES = 16 * 1024 * 1024
_BUILTIN_ADAPTERS: dict[str, tuple[str, str]] = {
    "antigravity": ("atif.adapters.antigravity", "AntigravityAdapter"),
    "claude-code": ("atif.adapters.claude_code", "ClaudeCodeAdapter"),
    "codex": ("atif.adapters.codex", "CodexAdapter"),
    "cursor": ("atif.adapters.cursor", "CursorAdapter"),
}
_BUILTIN_STORES: dict[str, tuple[str, str]] = {
    "antigravity": ("atif.adapters.antigravity", "AntigravityStore"),
    "claude-code": ("atif.adapters.claude_code", "ClaudeCodeStore"),
    "codex": ("atif.adapters.codex", "CodexStore"),
    "cursor": ("atif.adapters.cursor", "CursorStore"),
}

_entry_points_cache: dict[str, tuple[metadata.EntryPoint, ...]] = {}
_adapter_cache: dict[str, StreamAdapter] = {}
_store_cache: dict[str, SessionStore] = {}
_builtin_adapter_info_cache: dict[str, AdapterInfo] = {}
_builtin_store_info_cache: dict[str, AdapterInfo] = {}


def reset_registry_cache() -> None:
    """Clear cached entry-point scans, adapter instances, and session store instances."""
    _entry_points_cache.clear()
    _adapter_cache.clear()
    _store_cache.clear()
    _builtin_adapter_info_cache.clear()
    _builtin_store_info_cache.clear()


def _is_builtin_ep_value(ep_value: str) -> bool:
    return ep_value == "atif.adapters" or ep_value.startswith(("atif.adapters.", "atif.adapters:"))


def _ep_version(ep: metadata.EntryPoint) -> str:
    return str(getattr(getattr(ep, "dist", None), "version", None) or "0.0.0")


def _iter_entry_points(group: str) -> tuple[metadata.EntryPoint, ...]:
    cached = _entry_points_cache.get(group)
    if cached is not None:
        return cached
    loaded = tuple(metadata.entry_points(group=group))
    _entry_points_cache[group] = loaded
    return loaded


def _load_symbol(mod_name: str, attr_name: str) -> Any:
    return getattr(importlib.import_module(mod_name), attr_name)


def _builtin_adapter_info(key: str) -> AdapterInfo:
    cached = _builtin_adapter_info_cache.get(key)
    if cached is not None:
        return cached
    cls = _load_symbol(*_BUILTIN_ADAPTERS[key])
    info: AdapterInfo = cls.info
    _builtin_adapter_info_cache[key] = info
    return info


def _builtin_store_info(key: str) -> AdapterInfo:
    cached = _builtin_store_info_cache.get(key)
    if cached is not None:
        return cached
    cls = _load_symbol(*_BUILTIN_STORES[key])
    info: AdapterInfo = cls.info
    _builtin_store_info_cache[key] = info
    return info


def _make_function_adapter(
    adapter_info: AdapterInfo,
    fn: Callable[[BinaryIO, ConvertOptions], Iterable[dict[str, Any]]],
) -> StreamAdapter:
    """Wrap a bare ``(stream, options) -> Iterable[dict]`` callable as a :class:`StreamAdapter`."""

    class _FunctionStreamAdapter:
        info: ClassVar[AdapterInfo] = adapter_info

        def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
            del sample, filename
            return False

        def iter_events(
            self, stream: BinaryIO, *, options: ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            return iter(fn(stream, options or ConvertOptions()))

    return cast(StreamAdapter, _FunctionStreamAdapter())


def _coerce_adapter(
    name: str,
    loaded: Any,
    ep_value: str,
    *,
    version: str = "0.0.0",
) -> StreamAdapter:
    if isinstance(loaded, type):
        loaded = loaded()
    if isinstance(loaded, StreamAdapter):
        return loaded
    if callable(loaded):
        key = normalize_agent_name(name)
        info = AdapterInfo(
            name=key,
            label=name,
            version=version,
            description=f"Plugin adapter loaded from {ep_value}",
            source="plugin",
        )
        return _make_function_adapter(info, loaded)
    raise TypeError(
        f"Entry point {name!r} ({ep_value}) in group {ENTRY_POINT_GROUP!r} "
        f"must resolve to a StreamAdapter or callable, got {type(loaded).__name__}."
    )


def _coerce_store(name: str, loaded: Any, ep_value: str) -> SessionStore:
    if isinstance(loaded, type):
        loaded = loaded()
    if isinstance(loaded, SessionStore):
        return loaded
    raise TypeError(
        f"Entry point {name!r} ({ep_value}) in group {STORE_ENTRY_POINT_GROUP!r} "
        f"must resolve to a SessionStore, got {type(loaded).__name__}."
    )


def _find_entry_point(group: str, key: str, *, plugin_only: bool) -> metadata.EntryPoint | None:
    for ep in _iter_entry_points(group):
        if normalize_agent_name(ep.name) != key:
            continue
        is_builtin = _is_builtin_ep_value(ep.value)
        if plugin_only and is_builtin:
            continue
        if not plugin_only and not is_builtin:
            continue
        return ep
    return None


def list_adapters() -> list[AdapterInfo]:
    """Return metadata for all built-in and installed plugin stream adapters.

    Does not call ``ep.load()`` on third-party plugins so listing adapters never executes
    arbitrary plugin import code or masks broken plugins.
    """
    found: dict[str, AdapterInfo] = {k: _builtin_adapter_info(k) for k in _BUILTIN_ADAPTERS}
    for ep in _iter_entry_points(ENTRY_POINT_GROUP):
        if _is_builtin_ep_value(ep.value):
            continue
        key = normalize_agent_name(ep.name)
        found[key] = AdapterInfo(
            name=key,
            label=ep.name,
            version=_ep_version(ep),
            description=f"Plugin adapter ({ep.value})",
            source="plugin",
        )
    return [found[k] for k in sorted(found)]


def list_stores() -> list[AdapterInfo]:
    """Return metadata for all built-in and installed plugin session stores without loading them."""
    found: dict[str, AdapterInfo] = {k: _builtin_store_info(k) for k in _BUILTIN_STORES}
    for ep in _iter_entry_points(STORE_ENTRY_POINT_GROUP):
        if _is_builtin_ep_value(ep.value):
            continue
        key = normalize_agent_name(ep.name)
        found[key] = AdapterInfo(
            name=key,
            label=ep.name,
            version=_ep_version(ep),
            description=f"Plugin session store ({ep.value})",
            source="plugin",
        )
    return [found[k] for k in sorted(found)]


def get_adapter(name: str) -> StreamAdapter:
    """Resolve and cache a :class:`StreamAdapter` by harness name (plugins override built-ins)."""
    key = normalize_agent_name(name)
    cached = _adapter_cache.get(key)
    if cached is not None:
        return cached
    plugin_ep = _find_entry_point(ENTRY_POINT_GROUP, key, plugin_only=True)
    if plugin_ep is not None:
        adapter = _coerce_adapter(
            plugin_ep.name, plugin_ep.load(), plugin_ep.value, version=_ep_version(plugin_ep)
        )
        _adapter_cache[key] = adapter
        return adapter
    spec = _BUILTIN_ADAPTERS.get(key)
    if spec is not None:
        adapter = cast(StreamAdapter, _load_symbol(*spec)())
        _adapter_cache[key] = adapter
        return adapter
    if (
        key in _store_cache
        or key in _BUILTIN_STORES
        or _find_entry_point(STORE_ENTRY_POINT_GROUP, key, plugin_only=True) is not None
    ):
        raise UnsupportedFormatError(
            f"{name!r} is a SessionStore, not a StreamAdapter; use get_session_store({name!r})."
        )
    available = ", ".join(a.name for a in list_adapters())
    raise UnsupportedFormatError(f"Unknown adapter {name!r}. Available adapters: {available}")


def find_session_store(name: str) -> SessionStore | None:
    """Resolve and cache a :class:`SessionStore` by harness name, or return ``None``."""
    key = normalize_agent_name(name)
    cached = _store_cache.get(key)
    if cached is not None:
        return cached
    plugin_ep = _find_entry_point(STORE_ENTRY_POINT_GROUP, key, plugin_only=True)
    if plugin_ep is not None:
        store = _coerce_store(plugin_ep.name, plugin_ep.load(), plugin_ep.value)
        _store_cache[key] = store
        return store
    spec = _BUILTIN_STORES.get(key)
    if spec is not None:
        store = cast(SessionStore, _load_symbol(*spec)())
        _store_cache[key] = store
        return store
    return None


def get_session_store(name: str) -> SessionStore:
    """Resolve and cache a :class:`SessionStore` by harness name, raising if absent."""
    store = find_session_store(name)
    if store is None:
        available = ", ".join(s.name for s in list_stores())
        raise UnsupportedFormatError(
            f"Unknown session store {name!r}. Available stores: {available}"
        )
    return store


def existing_log_roots(agent: str) -> list[Path]:
    """Return expanded, existing non-symlink default log locations for ``agent``."""
    store = find_session_store(agent)
    if store is None:
        return []
    return existing_locations(store)


def adapter_meta_extensions(
    adapter_or_info: StreamAdapter | SessionStore | AdapterInfo | str,
) -> dict[str, dict[str, str]]:
    """Build ``meta.extensions`` provenance recording the adapter name and version."""
    if isinstance(adapter_or_info, str):
        try:
            info = get_adapter(adapter_or_info).info
        except UnsupportedFormatError:
            info = get_session_store(adapter_or_info).info
    elif isinstance(adapter_or_info, AdapterInfo):
        info = adapter_or_info
    else:
        info = adapter_or_info.info
    return {
        ADAPTER_EXTENSION_NAMESPACE: {
            "name": info.name,
            "version": info.version,
        }
    }


def _stream_filename(stream: Any) -> str | None:
    raw = getattr(stream, "name", None)
    return str(raw) if isinstance(raw, (str, os.PathLike)) else None


def _read_detect_sample_from_path(path: Path) -> bytes:
    """Read a full JSON file or newline-aligned JSONL prefix up to ``_DETECT_MAX_BYTES``."""
    with path.open("rb") as fh:
        return _read_detect_sample_from_binary(fh, filename=str(path), restore_pos=False)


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


def _coerce_bytes(data: BytesSource) -> bytes:
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise TypeError(f"Expected bytes, bytearray, or str; got {type(data).__name__}")


def detect_adapter_bytes(data: BytesSource, *, filename: str | None = None) -> str | None:
    """Return the unique registered adapter name matching ``data``, or ``None``.

    Raises :class:`~atif.errors.AmbiguousAdapterError` when multiple adapters match, and lets
    programming errors inside plugin ``detect()`` methods propagate.
    """
    sample = _coerce_bytes(data)
    matches: list[str] = []
    for info in list_adapters():
        adapter = get_adapter(info.name)
        if adapter.detect(sample, filename=filename):
            matches.append(info.name)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    raise AmbiguousAdapterError(
        f"Multiple adapters matched input ({', '.join(matches)}); pass agent=<name> explicitly.",
        matches=tuple(matches),
    )


def detect_adapter(source: StreamSource, *, filename: str | None = None) -> str | None:
    """Return the unique registered adapter matching a file path or seekable stream, or ``None``.

    ``str`` values are treated as filesystem paths; use :func:`detect_adapter_bytes` for
    in-memory raw payloads.
    """
    if isinstance(source, (bytes, bytearray)):
        raise TypeError("Expected a file path or stream; use detect_adapter_bytes() for raw bytes.")
    if isinstance(source, (str, os.PathLike)):
        path = Path(source).expanduser()
        sample = _read_detect_sample_from_path(path)
        return detect_adapter_bytes(sample, filename=filename or str(path))
    if isinstance(source, io.TextIOBase):
        if not source.seekable():
            raise UnsupportedFormatError(
                "Cannot auto-detect adapter from a non-seekable text stream; "
                "pass agent=<name> explicitly."
            )
        pos = source.tell()
        try:
            text_chunk = source.read(_DETECT_PREFIX_BYTES)
            if len(text_chunk) == _DETECT_PREFIX_BYTES and not text_chunk.endswith("\n"):
                text_chunk += source.readline()
        finally:
            source.seek(pos)
        return detect_adapter_bytes(
            text_chunk.encode("utf-8"), filename=filename or _stream_filename(source)
        )
    if hasattr(source, "read"):
        bin_stream = cast(BinaryIO, source)
        if not bin_stream.seekable():
            raise UnsupportedFormatError(
                "Cannot auto-detect adapter from a non-seekable binary stream; "
                "pass agent=<name> explicitly."
            )
        eff_name = filename or _stream_filename(bin_stream)
        sample = _read_detect_sample_from_binary(bin_stream, filename=eff_name, restore_pos=True)
        return detect_adapter_bytes(sample, filename=eff_name)
    raise TypeError(
        f"Expected a file path (str | os.PathLike) or open stream; got {type(source).__name__}."
    )


class _PrefixedBinaryIO:
    """Replays an already-read prefix before forwarding reads to a non-seekable binary stream."""

    def __init__(self, prefix: bytes, inner: BinaryIO) -> None:
        self._buf = io.BytesIO(prefix)
        self._inner = inner

    def read(self, size: int = -1) -> bytes:
        head = self._buf.read(size)
        if size is None or size < 0:
            return head + self._inner.read()
        remaining = size - len(head)
        if remaining <= 0:
            return head
        return head + self._inner.read(remaining)

    def read1(self, size: int = -1) -> bytes:
        head = self._buf.read(size)
        if head:
            return head
        return self._inner.read(size)

    def readline(self, size: int = -1) -> bytes:
        head = self._buf.readline(size)
        if head.endswith(b"\n") or (size is not None and size >= 0 and len(head) >= size):
            return head
        rem = -1 if (size is None or size < 0) else size - len(head)
        return head + self._inner.readline(rem)

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _TrackingBinaryIO:
    """Wraps a binary stream to record whether any non-whitespace byte was consumed."""

    def __init__(self, inner: Any, *, initial_nonempty: bool = False) -> None:
        self._inner = inner
        self.saw_nonwhitespace = initial_nonempty

    def _note(self, data: bytes) -> bytes:
        if not self.saw_nonwhitespace and data and data.strip():
            self.saw_nonwhitespace = True
        return data

    def read(self, size: int = -1) -> bytes:
        return self._note(self._inner.read(size))

    def read1(self, size: int = -1) -> bytes:
        fn = getattr(self._inner, "read1", self._inner.read)
        return self._note(fn(size))

    def readline(self, size: int = -1) -> bytes:
        return self._note(self._inner.readline(size))

    def readlines(self, hint: int = -1) -> list[bytes]:
        lines: list[bytes] = self._inner.readlines(hint)
        if not self.saw_nonwhitespace and any(line.strip() for line in lines):
            self.saw_nonwhitespace = True
        return lines

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _strip_canonical_from_event(rec: dict[str, Any]) -> dict[str, Any]:
    if rec.get("type") != "event":
        return rec
    ev = rec.get("event")
    if not isinstance(ev, Mapping):
        return rec
    action = ev.get("action")
    if isinstance(action, Mapping) and "canonical" in action:
        new_action = {k: v for k, v in action.items() if k != "canonical"}
        return {**rec, "event": {**ev, "action": new_action}}
    step = ev.get("step")
    if isinstance(step, Mapping):
        actions = step.get("actions")
        if isinstance(actions, list) and any(
            isinstance(a, Mapping) and "canonical" in a for a in actions
        ):
            new_actions = [
                {k: v for k, v in a.items() if k != "canonical"}
                if isinstance(a, Mapping) and "canonical" in a
                else a
                for a in actions
            ]
            return {**rec, "event": {**ev, "step": {**step, "actions": new_actions}}}
    return rec


def _wrap_event_stream(
    raw_events: Iterable[dict[str, Any]],
    *,
    adapter_name: str,
    options: ConvertOptions,
    is_nonempty: Callable[[], bool],
    on_close: Callable[[], None] | None = None,
) -> Iterator[dict[str, Any]]:
    saw_content = False
    try:
        stream = iter_apply_hints(
            raw_events, model=options.model, agent_version=options.agent_version
        )
        for rec in stream:
            out = rec if options.normalize else _strip_canonical_from_event(rec)
            if not saw_content and out.get("type") == "event":
                ev = out.get("event")
                if isinstance(ev, Mapping) and ("step" in ev or "action" in ev):
                    saw_content = True
            yield out
        if is_nonempty() and not saw_content:
            raise UnsupportedFormatError(
                f"Adapter {adapter_name!r} produced no step or action events from non-empty input."
            )
    finally:
        if on_close is not None:
            on_close()


def _prepare_stream(
    source: StreamSource, *, agent: str | None, options: ConvertOptions
) -> tuple[StreamAdapter, Iterator[dict[str, Any]]]:
    if isinstance(source, (bytes, bytearray)):
        raise TypeError(
            "Expected a file path or stream; "
            "use iter_events_bytes() / convert_bytes() for raw bytes."
        )

    opened: BinaryIO | None = None
    eff_name = options.filename
    initial_nonempty = False
    stream_obj: Any

    if isinstance(source, (str, os.PathLike)):
        path = Path(source).expanduser()
        eff_name = eff_name or str(path)
        opened = path.open("rb")
        stream_obj = opened
        seekable = True
    elif isinstance(source, io.TextIOBase):
        eff_name = eff_name or _stream_filename(source)
        raw_bytes = source.read().encode("utf-8")
        initial_nonempty = bool(raw_bytes.strip())
        stream_obj = io.BytesIO(raw_bytes)
        seekable = True
    elif hasattr(source, "read"):
        eff_name = eff_name or _stream_filename(source)
        stream_obj = cast(BinaryIO, source)
        seekable = bool(getattr(source, "seekable", lambda: False)())
    else:
        raise TypeError(
            f"Expected a file path (str | os.PathLike) or open stream; got {type(source).__name__}."
        )

    try:
        resolved_agent = agent
        if not resolved_agent:
            bin_obj = stream_obj
            if seekable:
                pos = bin_obj.tell()
                sample = _read_detect_sample_from_binary(
                    bin_obj, filename=eff_name, restore_pos=False
                )
                bin_obj.seek(pos)
            else:
                sample = _read_detect_sample_from_binary(
                    bin_obj, filename=eff_name, restore_pos=False
                )
                stream_obj = _PrefixedBinaryIO(sample, bin_obj)
            if sample.strip():
                initial_nonempty = True
            resolved_agent = detect_adapter_bytes(sample, filename=eff_name)
            if not resolved_agent:
                target = f" for {eff_name}" if eff_name else ""
                raise UnsupportedFormatError(
                    f"Could not auto-detect agent harness format{target}; "
                    "pass agent=<name> explicitly."
                )

        adapter = get_adapter(resolved_agent)
        eff_opts = options if options.filename == eff_name else replace(options, filename=eff_name)
        tracker = _TrackingBinaryIO(stream_obj, initial_nonempty=initial_nonempty)
        raw_iter = adapter.iter_events(cast(BinaryIO, tracker), options=eff_opts)
    except BaseException:
        if opened is not None:
            opened.close()
        raise

    events = _wrap_event_stream(
        raw_iter,
        adapter_name=adapter.info.name,
        options=eff_opts,
        is_nonempty=lambda: tracker.saw_nonwhitespace,
        on_close=opened.close if opened is not None else None,
    )
    return adapter, events


def iter_events(
    source: StreamSource,
    *,
    agent: str | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF v2.0 ``EventRecord`` dicts from a file path or open stream (zero-dep).

    ``str`` values are treated as filesystem paths (matching :func:`atif.load` and
    :func:`atif.validate`). Use :func:`iter_events_bytes` for in-memory raw payloads.
    """
    _, events = _prepare_stream(source, agent=agent, options=options or ConvertOptions())
    return events


def iter_events_bytes(
    data: BytesSource,
    *,
    agent: str | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF v2.0 ``EventRecord`` dicts from an in-memory payload (zero-dep)."""
    raw = _coerce_bytes(data)
    _, events = _prepare_stream(io.BytesIO(raw), agent=agent, options=options or ConvertOptions())
    return events


def _finalize_document(
    events: Iterable[dict[str, Any]],
    *,
    adapter_or_info: StreamAdapter | SessionStore | AdapterInfo,
    self_contained: bool,
    normalizer: ActionNormalizer | None,
) -> AtifTrajectoriesDocument:
    doc = consolidate_events(
        events,
        bundle=True,
        self_contained=self_contained,
        meta_extensions=adapter_meta_extensions(adapter_or_info),
    )
    if normalizer is not None:
        from atif.normalization import normalize_document_actions

        doc = normalize_document_actions(doc, normalizer, overwrite=True)
    return doc


def convert(
    source: StreamSource,
    *,
    agent: str | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> AtifTrajectoriesDocument:
    """Convert a file path or open stream into a consolidated ``AtifTrajectoriesDocument``.

    Requires ``atif[pydantic]``; raises :class:`~atif.errors.MissingExtraError` otherwise.
    When ``normalizer`` is supplied, built-in adapter canonicalization is disabled and
    ``normalizer`` is applied via :func:`atif.normalization.normalize_document_actions`.
    """
    opts = options or ConvertOptions()
    if normalizer is not None and opts.normalize:
        opts = replace(opts, normalize=False)
    adapter, events = _prepare_stream(source, agent=agent, options=opts)
    return _finalize_document(
        events, adapter_or_info=adapter, self_contained=self_contained, normalizer=normalizer
    )


def convert_bytes(
    data: BytesSource,
    *,
    agent: str | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> AtifTrajectoriesDocument:
    """Convert an in-memory raw payload into a consolidated ``AtifTrajectoriesDocument``.

    Requires ``atif[pydantic]``; raises :class:`~atif.errors.MissingExtraError` otherwise.
    """
    raw = _coerce_bytes(data)
    opts = options or ConvertOptions()
    if normalizer is not None and opts.normalize:
        opts = replace(opts, normalize=False)
    adapter, events = _prepare_stream(io.BytesIO(raw), agent=agent, options=opts)
    return _finalize_document(
        events, adapter_or_info=adapter, self_contained=self_contained, normalizer=normalizer
    )


def _discover_from_store(
    store: SessionStore,
    locations: Sequence[PathLike | None],
) -> list[SessionRef]:
    refs: list[SessionRef] = []
    seen: set[str] = set()
    for loc in locations:
        with store.open(loc) as sess:
            for ref in sess.discover():
                dedup_key = (
                    f"path:{os.path.realpath(ref.path)}"
                    if ref.path is not None
                    else f"id:{ref.agent or store.info.name}:{ref.session_id}"
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                refs.append(ref if ref.agent else replace(ref, agent=store.info.name))
    return refs


def discover_sessions(
    agent: str | None = None,
    *,
    location: PathLike | None = None,
    roots: Sequence[PathLike] | None = None,
    limit: int | None = None,
) -> list[SessionRef]:
    """Discover sessions sorted newest-first across registered :class:`SessionStore`s."""
    if location is not None and roots is not None:
        raise ValueError("Pass either location= or roots=, not both.")
    norm_agent = normalize_agent_name(agent) if agent else None
    explicit_locs: list[PathLike | None] = (
        [location] if location is not None else (list(roots) if roots is not None else [None])
    )
    has_explicit = location is not None or roots is not None

    results: list[SessionRef] = []
    if norm_agent is not None:
        store = get_session_store(norm_agent)
        results.extend(_discover_from_store(store, explicit_locs))
    elif not has_explicit:
        seen_paths: set[str] = set()
        for info in list_stores():
            store = get_session_store(info.name)
            for ref in _discover_from_store(store, [None]):
                if ref.path is not None:
                    rp = os.path.realpath(ref.path)
                    if rp in seen_paths:
                        continue
                    seen_paths.add(rp)
                results.append(ref)
    else:
        seen_paths = set()
        detected_cache: dict[str, str | None] = {}
        for info in list_stores():
            store = get_session_store(info.name)
            for ref in _discover_from_store(store, explicit_locs):
                if ref.path is None:
                    results.append(ref)
                    continue
                rp = os.path.realpath(ref.path)
                if rp in seen_paths:
                    continue
                if rp not in detected_cache:
                    try:
                        detected_cache[rp] = detect_adapter(ref.path)
                    except AmbiguousAdapterError:
                        detected_cache[rp] = None
                if detected_cache[rp] == store.info.name:
                    seen_paths.add(rp)
                    results.append(replace(ref, agent=store.info.name))

    results.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
    if limit is not None and limit >= 0:
        return results[:limit]
    return results


def convert_session(
    agent: str,
    session_id: str,
    *,
    location: PathLike | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> AtifTrajectoriesDocument:
    """Convert a single session identified by ``session_id`` from ``agent``'s store."""
    store = get_session_store(agent)
    opts = options or ConvertOptions()
    if normalizer is not None and opts.normalize:
        opts = replace(opts, normalize=False)
    with store.open(location) as sess:
        match = next((r for r in sess.discover() if r.session_id == session_id), None)
        if match is None:
            raise FileNotFoundError(
                f"Session {session_id!r} not found in {store.info.name!r} store."
            )
        events = _wrap_event_stream(
            sess.iter_events(match, options=opts),
            adapter_name=store.info.name,
            options=opts,
            is_nonempty=lambda: (match.size or 0) > 0,
        )
        return _finalize_document(
            events, adapter_or_info=store, self_contained=self_contained, normalizer=normalizer
        )


def convert_all(
    agent: str,
    *,
    location: PathLike | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> list[tuple[SessionRef, AtifTrajectoriesDocument]]:
    """Convert every discovered session in ``agent``'s store."""
    store = get_session_store(agent)
    opts = options or ConvertOptions()
    if normalizer is not None and opts.normalize:
        opts = replace(opts, normalize=False)
    out: list[tuple[SessionRef, AtifTrajectoriesDocument]] = []
    with store.open(location) as sess:
        for ref in sess.discover():
            events = _wrap_event_stream(
                sess.iter_events(ref, options=opts),
                adapter_name=store.info.name,
                options=opts,
                is_nonempty=lambda r=ref: (r.size or 0) > 0,
            )
            doc = _finalize_document(
                events,
                adapter_or_info=store,
                self_contained=self_contained,
                normalizer=normalizer,
            )
            out.append((ref, doc))
    return out


__all__ = [
    "adapter_meta_extensions",
    "consolidate_events",
    "convert",
    "convert_all",
    "convert_bytes",
    "convert_session",
    "detect_adapter",
    "detect_adapter_bytes",
    "discover_sessions",
    "existing_log_roots",
    "find_session_store",
    "get_adapter",
    "get_session_store",
    "iter_events",
    "iter_events_bytes",
    "list_adapters",
    "list_stores",
    "reset_registry_cache",
]

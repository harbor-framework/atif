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

"""Filesystem discovery helpers, :class:`FilesystemSessionMixin`, and :class:`OpenedStore`."""

from __future__ import annotations

import io
import os
import stat
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar

from atif.adapters.formats import ATIF_V2_FORMAT
from atif.adapters.protocol import (
    ConvertOptions,
    ConvertResult,
    EventIteratorAdapter,
    Exporter,
    Importer,
    PathExporter,
    PathImporter,
    PathLike,
    SessionRef,
    SessionStore,
    SimpleSessionStore,
    StoreSession,
    adapter_default_locations,
    get_adapter_info,
)
from atif.findings import Finding

if TYPE_CHECKING:
    from atif.normalization import ActionNormalizer
    from atif.v2.documents import AtifTrajectoriesDocument


def is_dir_no_symlink(path: Path) -> bool:
    """Return ``True`` if ``path`` exists and is a real directory (not a symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def dedup_roots(raw_roots: Iterable[Path]) -> list[Path]:
    """Return existing non-symlink directories from ``raw_roots``, deduplicated by real path."""
    found: list[Path] = []
    seen: set[str] = set()
    for p in raw_roots:
        if not is_dir_no_symlink(p):
            continue
        rp = os.path.realpath(p)
        if rp not in seen:
            seen.add(rp)
            found.append(p)
    return found


def make_file_session_ref(
    agent: str, path: Path, st: os.stat_result, *, session_id: str | None = None
) -> SessionRef:
    """Build a :class:`SessionRef` from a stat'd regular session log file."""
    return SessionRef(
        agent=agent,
        session_id=session_id if session_id is not None else path.stem,
        etag=f"{st.st_size}:{st.st_mtime_ns}",
        modified_at=st.st_mtime,
        size=st.st_size,
        path=path,
    )


def walk_session_files(
    root: Path,
    agent: str,
    *,
    suffixes: tuple[str, ...] = (".jsonl",),
    exclude_suffixes: tuple[str, ...] = (".atif.jsonl", ".atif-e.jsonl"),
    max_depth: int = 5,
    skip_dirs: frozenset[str] = frozenset(),
    seen_files: set[str] | None = None,
) -> list[SessionRef]:
    """Walk non-symlink regular session files under ``root`` matching ``suffixes``."""
    out: list[SessionRef] = []
    if not is_dir_no_symlink(root):
        return out
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        if len(cur.parts) - base_depth >= max_depth:
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not (cur / d).is_symlink()]
        for fn in filenames:
            if not fn.endswith(suffixes) or (exclude_suffixes and fn.endswith(exclude_suffixes)):
                continue
            fp = cur / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                continue
            if seen_files is not None:
                rp = os.path.realpath(fp)
                if rp in seen_files:
                    continue
                seen_files.add(rp)
            out.append(make_file_session_ref(agent, fp, st))
    return out


def existing_locations(locations: Sequence[str] | Any) -> list[Path]:
    """Return expanded, existing non-symlink directories for a store/adapter or location list."""
    raw = (
        locations
        if isinstance(locations, Sequence) and not isinstance(locations, (str, bytes))
        else adapter_default_locations(locations)
    )
    return dedup_roots(Path(item).expanduser() for item in raw)


def _iter_events_from_adapter_file(
    adapter: Any, path: Path, *, options: ConvertOptions
) -> Iterator[dict[str, Any]]:
    eff_opts = options if options.filename is not None else replace(options, filename=str(path))
    if isinstance(adapter, EventIteratorAdapter):
        with path.open("rb") as fh:
            yield from adapter.iter_events(fh, options=eff_opts)
        return
    if isinstance(adapter, Importer):
        import atif

        buf = io.BytesIO()
        with path.open("rb") as fh:
            adapter.import_stream(fh, buf, options=eff_opts)
        buf.seek(0)
        for rec in atif.iter_raw_records(buf):
            if rec.get("type") != "meta":
                yield rec
        return
    raise TypeError(
        f"Adapter {type(adapter).__name__} must implement Importer or EventIteratorAdapter "
        "to stream file sessions."
    )


class _FilesystemStoreSession:
    """Open :class:`StoreSession` scanning one or more filesystem root directories."""

    def __init__(
        self,
        *,
        adapter: Any,
        roots: list[Path],
        subdirs: tuple[str, ...],
        skip_dirs: frozenset[str],
        suffixes: tuple[str, ...],
        exclude_suffixes: tuple[str, ...],
        max_depth: int,
    ) -> None:
        self._adapter = adapter
        self._roots = roots
        self._subdirs = subdirs
        self._skip_dirs = skip_dirs
        self._suffixes = suffixes
        self._exclude_suffixes = exclude_suffixes
        self._max_depth = max_depth

    def discover(self) -> list[SessionRef]:
        out: list[SessionRef] = []
        seen: set[str] = set()
        agent = get_adapter_info(self._adapter).format
        for root in self._roots:
            targets = [root / sub for sub in self._subdirs if is_dir_no_symlink(root / sub)]
            if not targets:
                targets = [root]
            for target in targets:
                out.extend(
                    walk_session_files(
                        target,
                        agent,
                        suffixes=self._suffixes,
                        exclude_suffixes=self._exclude_suffixes,
                        max_depth=self._max_depth,
                        skip_dirs=self._skip_dirs,
                        seen_files=seen,
                    )
                )
        for index, ref in enumerate(out):
            if ref.path is not None and (
                parent := (self._adapter.session_parent(ref.path) or "").strip()
            ):
                out[index] = replace(ref, parent_session_id=parent)
        out.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
        return out

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        opts = options or ConvertOptions()
        return _iter_events_from_adapter_file(self._adapter, ref.path, options=opts)

    def import_session(
        self,
        ref: SessionRef,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        if not isinstance(self._adapter, Importer):
            raise TypeError(f"Adapter {type(self._adapter).__name__} does not implement Importer.")
        opts = options or ConvertOptions()
        eff_opts = opts if opts.filename is not None else replace(opts, filename=str(ref.path))
        with ref.path.open("rb") as fh:
            return self._adapter.import_stream(fh, destination, options=eff_opts)

    def close(self) -> None:
        return None


class _SimpleStoreSession:
    """Adapts a :class:`SimpleSessionStore` (defining ``discover(root=None)``) into a session."""

    def __init__(self, adapter: SimpleSessionStore, root: Path | None) -> None:
        self._adapter = adapter
        self._root = root

    def discover(self) -> list[SessionRef]:
        agent = get_adapter_info(self._adapter).format
        refs = [
            ref if ref.agent else replace(ref, agent=agent)
            for ref in self._adapter.discover(self._root)
        ]
        refs.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
        return refs

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        if ref.path is None:
            raise ValueError(
                f"SessionRef {ref.session_id!r} is missing a filesystem path; "
                "implement SessionStore.open() for non-filesystem stores."
            )
        return _iter_events_from_adapter_file(
            self._adapter, ref.path, options=options or ConvertOptions()
        )

    def import_session(
        self,
        ref: SessionRef,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        if not isinstance(self._adapter, Importer):
            raise TypeError(f"Adapter {type(self._adapter).__name__} does not implement Importer.")
        opts = options or ConvertOptions()
        eff_opts = opts if opts.filename is not None else replace(opts, filename=str(ref.path))
        with ref.path.open("rb") as fh:
            return self._adapter.import_stream(fh, destination, options=eff_opts)

    def close(self) -> None:
        return None


class FilesystemSessionMixin:
    """Colocated :class:`SessionStore` mixin for file-per-session harness adapters.

    Mix into a single adapter class (alongside ``Importer`` / ``Exporter``) and declare
    ``default_locations`` (plus optional ``subdirs``, ``skip_dirs``, ``suffixes``,
    ``exclude_suffixes``, ``max_depth``, and ``session_parent()``) so all capabilities
    live in one class and one ``atif.adapters`` entry point.
    """

    default_locations: ClassVar[tuple[str, ...]] = ()
    subdirs: ClassVar[tuple[str, ...]] = ()
    skip_dirs: ClassVar[frozenset[str]] = frozenset()
    suffixes: ClassVar[tuple[str, ...]] = (".jsonl",)
    exclude_suffixes: ClassVar[tuple[str, ...]] = (".atif.jsonl", ".atif-e.jsonl")
    max_depth: ClassVar[int] = 5

    def session_parent(self, path: Path) -> str | None:
        """Return the parent session ID for a child log, if the adapter records it."""
        return None

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` over ``location`` or :attr:`default_locations`."""
        cls = type(self)
        roots = (
            dedup_roots([Path(location).expanduser()])
            if location is not None
            else dedup_roots(Path(raw).expanduser() for raw in cls.default_locations)
        )
        session = _FilesystemStoreSession(
            adapter=self,
            roots=roots,
            subdirs=cls.subdirs,
            skip_dirs=cls.skip_dirs,
            suffixes=cls.suffixes,
            exclude_suffixes=cls.exclude_suffixes,
            max_depth=cls.max_depth,
        )

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            try:
                yield session
            finally:
                session.close()

        return _ctx()


def open_store_session(
    store: SessionStore | SimpleSessionStore,
    location: PathLike | None = None,
) -> AbstractContextManager[StoreSession]:
    """Open a :class:`StoreSession` for either a full :class:`SessionStore` or simple store."""
    if isinstance(store, SessionStore):
        return store.open(location)
    if isinstance(store, SimpleSessionStore):
        root = Path(location).expanduser() if location is not None else None
        session = _SimpleStoreSession(store, root)

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            try:
                yield session
            finally:
                session.close()

        return _ctx()
    raise TypeError(f"Expected a SessionStore or SimpleSessionStore, got {type(store).__name__}.")


class OpenedStore:
    """High-level ergonomic handle returned by :func:`~atif.adapters.open_store`.

    Provides :meth:`discover`, :meth:`load`, :meth:`convert`, and :meth:`iter_events`
    against an open :class:`StoreSession` backed by a registry.
    """

    def __init__(
        self,
        *,
        store: SessionStore | SimpleSessionStore,
        session: StoreSession,
        load_ref_fn: Callable[..., AtifTrajectoriesDocument],
        convert_ref_fn: Callable[..., ConvertResult],
        iter_ref_fn: Callable[..., Iterator[dict[str, Any]]],
    ) -> None:
        self._store = store
        self._session = session
        self._load_ref_fn = load_ref_fn
        self._convert_ref_fn = convert_ref_fn
        self._iter_ref_fn = iter_ref_fn

    def discover(self) -> list[SessionRef]:
        """Return discovered sessions (newest-first)."""
        agent = get_adapter_info(self._store).format
        return [ref if ref.agent else replace(ref, agent=agent) for ref in self._session.discover()]

    def _resolve_ref(self, ref_or_id: SessionRef | str) -> SessionRef:
        if isinstance(ref_or_id, SessionRef):
            return ref_or_id
        for ref in self.discover():
            if ref.session_id == ref_or_id:
                return ref
        fmt = get_adapter_info(self._store).format
        raise FileNotFoundError(f"Session {ref_or_id!r} not found in {fmt!r} store.")

    def iter_events(
        self,
        ref: SessionRef | str,
        *,
        options: ConvertOptions | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream ATIF-E event dicts for ``ref`` (zero-dependency)."""
        resolved = self._resolve_ref(ref)
        return self._iter_ref_fn(self._store, self._session, resolved, options=options)

    def load(
        self,
        ref: SessionRef | str,
        *,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> AtifTrajectoriesDocument:
        """Load ``ref`` into a consolidated :class:`~atif.v2.documents.AtifTrajectoriesDocument`."""
        resolved = self._resolve_ref(ref)
        return self._load_ref_fn(
            self._store,
            self._session,
            resolved,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
            on_finding=on_finding,
        )

    def convert(
        self,
        ref: SessionRef | str,
        destination: PathLike,
        *,
        from_format: str | Importer | PathImporter | None = None,
        to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
    ) -> ConvertResult:
        """Convert ``ref`` to ``destination`` in ``to_format`` (default ``atif@2.0``)."""
        resolved = self._resolve_ref(ref)
        return self._convert_ref_fn(
            self._store,
            self._session,
            resolved,
            destination,
            from_format=from_format,
            to_format=to_format,
            options=options,
            self_contained=self_contained,
            normalizer=normalizer,
        )

    def close(self) -> None:
        """Close the underlying store session."""
        self._session.close()


__all__ = [
    "FilesystemSessionMixin",
    "OpenedStore",
    "dedup_roots",
    "existing_locations",
    "is_dir_no_symlink",
    "make_file_session_ref",
    "open_store_session",
    "walk_session_files",
]

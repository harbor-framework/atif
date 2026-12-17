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

"""Shared filesystem discovery helpers and :class:`FilesystemSessionStore` bridge."""

from __future__ import annotations

import os
import stat
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

from atif.adapters.protocol import (
    AdapterInfo,
    ConvertOptions,
    PathLike,
    SessionRef,
    SessionStore,
    StoreSession,
    StreamAdapter,
)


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


def existing_locations(locations: Sequence[str] | SessionStore) -> list[Path]:
    """Return expanded, existing non-symlink directories for a store or location list."""
    raw = locations.default_locations if isinstance(locations, SessionStore) else locations
    return dedup_roots(Path(item).expanduser() for item in raw)


class _FilesystemStoreSession:
    """Open :class:`StoreSession` scanning one or more filesystem root directories."""

    def __init__(
        self,
        *,
        adapter: StreamAdapter,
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
        agent = self._adapter.info.name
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
        out.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
        return out

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        opts = options or ConvertOptions()
        eff_opts = opts if opts.filename is not None else replace(opts, filename=str(ref.path))

        def _gen() -> Iterator[dict[str, Any]]:
            assert ref.path is not None
            with ref.path.open("rb") as fh:
                yield from self._adapter.iter_events(fh, options=eff_opts)

        return _gen()

    def close(self) -> None:
        return None


class FilesystemSessionStore:
    """Reusable :class:`SessionStore` bridge for file-per-session harnesses.

    Subclass and set ``info``, ``default_locations``, ``adapter_cls`` (plus optional
    ``subdirs``, ``skip_dirs``, ``suffixes``, ``exclude_suffixes``, ``max_depth``), or call
    :meth:`for_adapter` to construct a configured subclass dynamically.
    """

    info: ClassVar[AdapterInfo]
    default_locations: ClassVar[tuple[str, ...]] = ()
    adapter_cls: ClassVar[type[StreamAdapter]]
    subdirs: ClassVar[tuple[str, ...]] = ()
    skip_dirs: ClassVar[frozenset[str]] = frozenset()
    suffixes: ClassVar[tuple[str, ...]] = (".jsonl",)
    exclude_suffixes: ClassVar[tuple[str, ...]] = (".atif.jsonl", ".atif-e.jsonl")
    max_depth: ClassVar[int] = 5

    def __init__(self, adapter: StreamAdapter | None = None) -> None:
        self._adapter = adapter

    def _get_adapter(self) -> StreamAdapter:
        if self._adapter is None:
            self._adapter = type(self).adapter_cls()
        return self._adapter

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` over ``location`` or :attr:`default_locations`."""
        cls = type(self)
        roots = (
            dedup_roots([Path(location).expanduser()])
            if location is not None
            else dedup_roots(Path(raw).expanduser() for raw in cls.default_locations)
        )
        session = _FilesystemStoreSession(
            adapter=self._get_adapter(),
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

    @classmethod
    def for_adapter(
        cls,
        adapter_cls: type[StreamAdapter],
        *,
        default_locations: tuple[str, ...] = (),
        subdirs: tuple[str, ...] = (),
        skip_dirs: frozenset[str] = frozenset(),
        suffixes: tuple[str, ...] = (".jsonl",),
        exclude_suffixes: tuple[str, ...] = (".atif.jsonl", ".atif-e.jsonl"),
        max_depth: int = 5,
    ) -> FilesystemSessionStore:
        """Build a :class:`FilesystemSessionStore` instance bound to ``adapter_cls``."""
        sub: type[FilesystemSessionStore] = type(
            f"{adapter_cls.__name__}Store",
            (cls,),
            {
                "info": adapter_cls.info,
                "default_locations": default_locations,
                "adapter_cls": adapter_cls,
                "subdirs": subdirs,
                "skip_dirs": skip_dirs,
                "suffixes": suffixes,
                "exclude_suffixes": exclude_suffixes,
                "max_depth": max_depth,
            },
        )
        return sub()


__all__ = [
    "FilesystemSessionStore",
    "dedup_roots",
    "existing_locations",
    "is_dir_no_symlink",
    "make_file_session_ref",
    "walk_session_files",
]

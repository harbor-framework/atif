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

"""Google Antigravity CLI harness adapter (Importer + SessionStore) for ATIF v2.0."""

from __future__ import annotations

import os
import stat
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters._common._helpers import UUID_FULL_RE
from atif.adapters.discovery import (
    _iter_events_from_adapter_file,
    dedup_roots,
    is_dir_no_symlink,
    make_file_session_ref,
    walk_session_files,
)
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
    PathLike,
    SessionRef,
    StoreSession,
)
from atif.adapters.streams import write_event_stream

from .parser import (
    derive_session_id,
    extract_legacy_session_id,
    looks_like_antigravity_cli,
)
from .translator import translate_antigravity_cli_to_atif_events

_EXCLUDE_SUFFIXES: tuple[str, ...] = (".atif.jsonl", ".atif-e.jsonl")
_TRANSCRIPT_NAMES: tuple[str, ...] = ("transcript_full.jsonl", "transcript.jsonl")


def _scan_brain_dir(
    brain_dir: Path,
    agent: str,
    out: list[SessionRef],
    *,
    seen_files: set[str],
    seen_sessions: set[str],
) -> None:
    """Discover `brain/<uuid>/.system_generated/logs/transcript_full.jsonl` (fallback compact)."""
    try:
        entries = list(os.scandir(brain_dir))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False) or not UUID_FULL_RE.match(entry.name):
                continue
        except OSError:
            continue
        if entry.name in seen_sessions:
            continue
        conv_dir = Path(entry.path)
        candidates: list[Path] = []
        sys_gen = conv_dir / ".system_generated"
        logs_dir = sys_gen / "logs"
        if is_dir_no_symlink(sys_gen) and is_dir_no_symlink(logs_dir):
            candidates.extend(logs_dir / name for name in _TRANSCRIPT_NAMES)
        candidates.extend(conv_dir / name for name in _TRANSCRIPT_NAMES)
        for fp in candidates:
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                rp = os.path.realpath(fp)
                if rp not in seen_files:
                    seen_files.add(rp)
                    seen_sessions.add(entry.name)
                    out.append(make_file_session_ref(agent, fp, st, session_id=entry.name))
                break


def _scan_legacy_tmp_dir(
    tmp_dir: Path,
    agent: str,
    out: list[SessionRef],
    *,
    seen_files: set[str],
    seen_sessions: set[str],
) -> None:
    """Discover legacy `tmp/**/session-*.jsonl` and `session-*.json` files."""
    for ref in walk_session_files(
        tmp_dir,
        agent,
        suffixes=(".jsonl", ".json"),
        exclude_suffixes=_EXCLUDE_SUFFIXES,
        seen_files=seen_files,
    ):
        if ref.path is None or not ref.path.name.startswith("session-"):
            continue
        sid = extract_legacy_session_id(ref.path) or ref.session_id
        if sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        out.append(replace(ref, session_id=sid))


def _scan_generic_dir(
    root: Path,
    agent: str,
    out: list[SessionRef],
    *,
    seen_files: set[str],
    seen_sessions: set[str],
) -> None:
    """Fallback walk for custom directories, preferring `transcript_full.jsonl` per directory."""
    refs = walk_session_files(
        root,
        agent,
        suffixes=(".jsonl", ".json"),
        exclude_suffixes=_EXCLUDE_SUFFIXES,
        seen_files=seen_files,
    )
    full_dirs = {
        ref.path.parent
        for ref in refs
        if ref.path is not None and ref.path.name == "transcript_full.jsonl"
    }
    for ref in refs:
        if ref.path is None:
            continue
        if ref.path.name == "transcript.jsonl" and ref.path.parent in full_dirs:
            continue
        if ref.path.name.startswith("session-"):
            sid = extract_legacy_session_id(ref.path) or derive_session_id(filename=str(ref.path))
        else:
            sid = derive_session_id(filename=str(ref.path))
        if sid in seen_sessions:
            if UUID_FULL_RE.match(sid):
                continue
            try:
                rel_parent = ref.path.parent.relative_to(root).as_posix()
            except ValueError:
                rel_parent = ""
            base = rel_parent if rel_parent and rel_parent != "." else sid
            candidate = base
            suffix = 2
            while candidate in seen_sessions:
                candidate = f"{base}-{suffix}"
                suffix += 1
            sid = candidate
        seen_sessions.add(sid)
        out.append(replace(ref, session_id=sid))


class _AntigravityCliStoreSession:
    """Open :class:`StoreSession` scanning Antigravity CLI ``brain/`` and legacy ``tmp/`` roots."""

    def __init__(self, adapter: AntigravityCliAdapter, roots: list[Path]) -> None:
        self._adapter = adapter
        self._roots = roots

    def discover(self) -> list[SessionRef]:
        out: list[SessionRef] = []
        seen_files: set[str] = set()
        seen_sessions: set[str] = set()
        agent = self._adapter.info.format
        for root in self._roots:
            matched_layout = False
            brain_dir = root / "brain"
            if is_dir_no_symlink(brain_dir):
                _scan_brain_dir(
                    brain_dir,
                    agent,
                    out,
                    seen_files=seen_files,
                    seen_sessions=seen_sessions,
                )
                matched_layout = True
            elif root.name == "brain":
                _scan_brain_dir(
                    root,
                    agent,
                    out,
                    seen_files=seen_files,
                    seen_sessions=seen_sessions,
                )
                matched_layout = True

            tmp_dir = root / "tmp"
            if is_dir_no_symlink(tmp_dir):
                _scan_legacy_tmp_dir(
                    tmp_dir,
                    agent,
                    out,
                    seen_files=seen_files,
                    seen_sessions=seen_sessions,
                )
                matched_layout = True
            elif root.name == "tmp":
                _scan_legacy_tmp_dir(
                    root,
                    agent,
                    out,
                    seen_files=seen_files,
                    seen_sessions=seen_sessions,
                )
                matched_layout = True

            if not matched_layout:
                _scan_generic_dir(
                    root,
                    agent,
                    out,
                    seen_files=seen_files,
                    seen_sessions=seen_sessions,
                )
        out.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
        return out

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        opts = options or ConvertOptions()
        eff_opts = opts if opts.session_id else replace(opts, session_id=ref.session_id)
        return _iter_events_from_adapter_file(self._adapter, ref.path, options=eff_opts)

    def import_session(
        self,
        ref: SessionRef,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        if ref.path is None:
            raise ValueError(f"SessionRef {ref.session_id!r} is missing a filesystem path.")
        opts = options or ConvertOptions()
        eff_opts = opts
        if eff_opts.filename is None:
            eff_opts = replace(eff_opts, filename=str(ref.path))
        if not eff_opts.session_id:
            eff_opts = replace(eff_opts, session_id=ref.session_id)
        with ref.path.open("rb") as fh:
            return self._adapter.import_stream(fh, destination, options=eff_opts)

    def close(self) -> None:
        return None


class AntigravityCliAdapter:
    """Built-in ATIF v2.0 adapter and session store for Google Antigravity CLI logs."""

    format: ClassVar[str] = "antigravity-cli"
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    default_locations: ClassVar[tuple[str, ...]] = (
        "~/.gemini/antigravity-cli",
        "~/.gemini/antigravity",
        "~/.gemini/antigravity-ide",
        "~/.agy/antigravity-cli",
    )
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="antigravity-cli",
        label="Antigravity CLI",
        version=__version__,
        description=(
            "Google Antigravity (CLI, App, and IDE) step-transcript and legacy session logs."
        ),
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        return looks_like_antigravity_cli(sample, filename=filename)

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        yield from translate_antigravity_cli_to_atif_events(
            raw,
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
            filename=opts.filename or "",
        )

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
                    "name": self.info.format,
                    "version": self.info.version,
                }
            },
        )

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        if location is not None:
            roots = dedup_roots([Path(location).expanduser()])
        else:
            roots = dedup_roots(Path(p).expanduser() for p in self.default_locations)
        session = _AntigravityCliStoreSession(self, roots)

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            try:
                yield session
            finally:
                session.close()

        return _ctx()


__all__ = ["AntigravityCliAdapter"]

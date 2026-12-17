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

"""Antigravity harness adapter and session store for ATIF v2.0."""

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
    dedup_roots,
    is_dir_no_symlink,
    make_file_session_ref,
    walk_session_files,
)
from atif.adapters.protocol import (
    AdapterInfo,
    ConvertOptions,
    PathLike,
    SessionRef,
    StoreSession,
)

from .parser import looks_like_antigravity
from .runner import translate_antigravity_to_atif_events


def _scan_antigravity_brain(
    brain_dir: Path,
    agent: str,
    out: list[SessionRef],
    *,
    seen_files: set[str] | None = None,
) -> None:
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
        conv_dir = Path(entry.path)
        candidates: list[Path] = []
        sys_gen = conv_dir / ".system_generated"
        logs_dir = sys_gen / "logs"
        if is_dir_no_symlink(sys_gen) and is_dir_no_symlink(logs_dir):
            candidates.extend([logs_dir / "transcript_full.jsonl", logs_dir / "transcript.jsonl"])
        candidates.extend([conv_dir / "transcript_full.jsonl", conv_dir / "transcript.jsonl"])
        for fp in candidates:
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                if seen_files is not None:
                    rp = os.path.realpath(fp)
                    if rp in seen_files:
                        break
                    seen_files.add(rp)
                out.append(make_file_session_ref(agent, fp, st, session_id=entry.name))
                break


class AntigravityAdapter:
    """Built-in ATIF v2.0 stream adapter for Antigravity agent transcript JSONL logs.

    Supported ``ConvertOptions.adapter_options`` keys:

    - ``lookup_companion_db`` (``bool``, default ``False``): read sibling
      ``conversations/<id>.db`` generator call metadata (requires ``options.filename``).
    - ``generator_calls`` (``Sequence[Mapping[str, Any]]``): pre-loaded companion calls.
    - ``agent_name`` (``str``): override emitted trajectory agent name.
    """

    info: ClassVar[AdapterInfo] = AdapterInfo(
        name="antigravity",
        label="Antigravity",
        version=__version__,
        description="Antigravity agent transcript JSONL logs.",
        source="builtin",
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return bool(looks_like_antigravity(sample))

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        extra = opts.adapter_options
        raw = stream.read()
        yield from translate_antigravity_to_atif_events(
            raw,
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
            filename=opts.filename or "",
            agent_name=str(extra.get("agent_name") or ""),
            generator_calls=extra.get("generator_calls"),
            lookup_companion_db=bool(extra.get("lookup_companion_db", False)),
        )


class _AntigravityStoreSession:
    """Open :class:`StoreSession` scanning Antigravity ``brain/<uuid>`` directories."""

    def __init__(self, adapter: AntigravityAdapter, roots: list[Path]) -> None:
        self._adapter = adapter
        self._roots = roots

    def discover(self) -> list[SessionRef]:
        out: list[SessionRef] = []
        seen: set[str] = set()
        agent = self._adapter.info.name
        for root in self._roots:
            brain = root / "brain"
            if is_dir_no_symlink(brain):
                _scan_antigravity_brain(brain, agent, out, seen_files=seen)
            elif root.name == "brain":
                _scan_antigravity_brain(root, agent, out, seen_files=seen)
            else:
                out.extend(walk_session_files(root, agent, seen_files=seen))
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


class AntigravityStore:
    """Built-in session store for Antigravity, preferring ``transcript_full.jsonl``."""

    info: ClassVar[AdapterInfo] = AntigravityAdapter.info
    default_locations: ClassVar[tuple[str, ...]] = (
        "~/.gemini/antigravity",
        "~/.gemini/antigravity-cli",
    )

    def __init__(self, adapter: AntigravityAdapter | None = None) -> None:
        self._adapter = adapter or AntigravityAdapter()

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` over ``location`` or :attr:`default_locations`."""
        roots = (
            dedup_roots([Path(location).expanduser()])
            if location is not None
            else dedup_roots(Path(raw).expanduser() for raw in type(self).default_locations)
        )
        session = _AntigravityStoreSession(self._adapter, roots)

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            try:
                yield session
            finally:
                session.close()

        return _ctx()


__all__ = ["AntigravityAdapter", "AntigravityStore"]

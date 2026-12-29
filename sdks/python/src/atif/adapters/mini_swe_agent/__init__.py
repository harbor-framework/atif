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

"""mini-swe-agent harness adapter (Importer + SessionStore) for ATIF v2.0."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.discovery import FilesystemSessionMixin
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
    decode_raw_text,
    derive_session_id,
    load_trajectory_document,
    looks_like_mini_swe_agent,
    session_stem,
)
from .translator import translate_mini_swe_agent_to_atif_events


def _file_session_id(path: Path) -> str:
    """Return the session ID that a conversion of ``path`` emits.

    A file name that names the run is the ID. A name shared by every run
    (``last_mini_run.traj.json``) takes its ID from the content, so only such a file is read.
    """
    if stem := session_stem(path.name):
        return stem
    try:
        document = load_trajectory_document(decode_raw_text(path.read_bytes()))
    except OSError:
        document = None
    return derive_session_id(document=document)


class _MiniSweAgentStoreSession:
    """File store session whose refs carry the session ID that their conversion emits.

    The default file session names a ref by ``Path.stem``, which keeps ``.traj`` from the
    two-part ``.traj.json`` suffix and never matches the ID of a file with a shared name.
    Everything but discovery passes through to that session.
    """

    def __init__(self, inner: StoreSession) -> None:
        self._inner = inner

    def discover(self) -> list[SessionRef]:
        return [
            replace(ref, session_id=_file_session_id(ref.path)) if ref.path is not None else ref
            for ref in self._inner.discover()
        ]

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        return self._inner.iter_events(ref, options=options)

    def close(self) -> None:
        self._inner.close()

    def __getattr__(self, name: str) -> Any:
        # ``import_session`` and any other method of the wrapped file session.
        if name == "_inner":
            raise AttributeError(name)
        return getattr(self._inner, name)


class MiniSweAgentAdapter(FilesystemSessionMixin):
    """Built-in ATIF v2.0 adapter and session store for mini-swe-agent trajectory files."""

    format: ClassVar[str] = "mini-swe-agent"
    supported_versions: ClassVar[str | None] = ">=2.0"
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    default_locations: ClassVar[tuple[str, ...]] = (
        "~/.config/mini-swe-agent",
        "~/Library/Application Support/mini-swe-agent",
    )
    suffixes: ClassVar[tuple[str, ...]] = (".traj.json",)
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="mini-swe-agent",
        label="mini-swe-agent",
        version=__version__,
        description="mini-swe-agent trajectory documents (tool-call, text and Responses API).",
        source="builtin",
        supported_versions=">=2.0",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        return looks_like_mini_swe_agent(sample)

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a :class:`StoreSession` whose refs carry the converted session ID."""
        files = super().open(location)

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            with files as session:
                yield _MiniSweAgentStoreSession(session)

        return _ctx()

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        yield from translate_mini_swe_agent_to_atif_events(
            stream.read(),
            filename=opts.filename or "",
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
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


__all__ = ["MiniSweAgentAdapter"]

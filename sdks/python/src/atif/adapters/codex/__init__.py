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

"""OpenAI Codex CLI harness adapter (Importer + SessionStore) for ATIF v2.0."""

from __future__ import annotations

import json
from collections.abc import Iterator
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
)
from atif.adapters.streams import write_event_stream

from .norm import looks_like_codex
from .translator import translate_codex_to_atif_events

_MAX_HEADER_BYTES = 16 * 1024 * 1024


class CodexAdapter(FilesystemSessionMixin):
    """Built-in ATIF v2.0 adapter and filesystem session store for OpenAI Codex CLI logs."""

    format: ClassVar[str] = "codex"
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    default_locations: ClassVar[tuple[str, ...]] = ("~/.codex",)
    subdirs: ClassVar[tuple[str, ...]] = ("sessions",)
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="codex",
        label="Codex CLI",
        version=__version__,
        description="OpenAI Codex CLI rollout and transcript logs.",
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return looks_like_codex(sample)

    def session_parent(self, path: Path) -> str | None:
        """Return the parent Codex thread ID for a spawned subagent rollout.

        Codex stores spawned threads beside the main rollout with lineage in the header.
        Note that :func:`~atif.adapters.discovery.walk_session_files` sets
        ``SessionRef.session_id`` to ``path.stem`` (for example,
        ``rollout-2026-12-18T12-00-00-<uuid>``), whereas this method returns the bare
        Codex ``parent_thread_id`` UUID (matching the translated ATIF ``session_id``
        from ``resolve_codex_ids``, not ``SessionRef.session_id``). Do not assume
        ``parent_session_id`` directly keys into ``{r.session_id: r}``.
        """
        try:
            with path.open("rb") as stream:
                header = json.loads(stream.readline(_MAX_HEADER_BYTES))
        except (OSError, ValueError, RecursionError):
            # The log may have disappeared or its first record may still be incomplete.
            return None
        if not isinstance(header, dict) or header.get("type") != "session_meta":
            return None
        value = header
        for key in ("payload", "source", "subagent", "thread_spawn", "parent_thread_id"):
            if not isinstance(value, dict):
                return None
            value = value.get(key)
        if isinstance(value, str):
            return value.strip() or None
        return None

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        yield from translate_codex_to_atif_events(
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


__all__ = ["CodexAdapter"]

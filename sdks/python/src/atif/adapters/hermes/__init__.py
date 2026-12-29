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

"""Hermes exported-session adapter for ATIF v2.0.

Reads the JSONL file that ``hermes sessions export`` writes, one session per line.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters._common.events import iter_apply_hints
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
)
from atif.adapters.streams import write_event_stream

from .translator import subagent_starts, translate_hermes_to_atif_events

# Session columns that no other supported log has together at the top level.
_SESSION_KEYS = {"id", "source", "started_at", "cost_status", "messages"}


def _sessions(source: BinaryIO) -> Iterator[dict[str, Any]]:
    """Decode the export's sessions one line at a time."""
    for line in source:
        if line.strip():
            yield json.loads(line)


class HermesAdapter:
    """Built-in ATIF v2.0 importer for Hermes session exports."""

    format: ClassVar[str] = "hermes"
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="hermes",
        label="Hermes",
        version=__version__,
        description="Hermes session exports (JSONL).",
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import",),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        """Return whether the first line is an exported Hermes session."""
        del filename
        try:
            session = json.loads(sample.lstrip().partition(b"\n")[0])
        except ValueError:
            return False
        return isinstance(session, dict) and session.keys() >= _SESSION_KEYS

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield the events of every session in the export.

        A file is read twice and holds one session in memory at a time. A stream that cannot
        go back to its start, such as a pipe, is held in memory as raw bytes.
        """
        opts = options or ConvertOptions()
        source = stream if stream.seekable() else io.BytesIO(stream.read())
        start = source.tell()
        # A subagent can come before its parent, so the calls that start them are found first.
        starts = {session["id"]: subagent_starts(session) for session in _sessions(source)}
        source.seek(start)
        for session in _sessions(source):
            # The shared stream applies these only once, which would skip later sessions.
            yield from iter_apply_hints(
                translate_hermes_to_atif_events(session, starts=starts),
                model=opts.model,
                agent_version=opts.agent_version,
            )

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Write the export's events to ``destination``."""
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


__all__ = ["HermesAdapter"]

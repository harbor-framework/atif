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

"""Cursor local coding-agent JSONL adapter and session store."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.discovery import FilesystemSessionStore
from atif.adapters.protocol import AdapterInfo, ConvertOptions, StreamAdapter

from .norm import looks_like_cursor
from .translator import translate_cursor_to_atif_events


class CursorAdapter:
    """Built-in ATIF v2.0 stream adapter for Cursor agent transcript JSONL logs."""

    info: ClassVar[AdapterInfo] = AdapterInfo(
        name="cursor",
        label="Cursor",
        version=__version__,
        description="Cursor agent transcript JSONL logs.",
        source="builtin",
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return bool(looks_like_cursor(sample))

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        yield from translate_cursor_to_atif_events(
            raw,
            filename=opts.filename or "",
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
        )


class CursorStore(FilesystemSessionStore):
    """Built-in filesystem session store for Cursor transcripts."""

    info: ClassVar[AdapterInfo] = CursorAdapter.info
    default_locations: ClassVar[tuple[str, ...]] = ("~/.cursor",)
    adapter_cls: ClassVar[type[StreamAdapter]] = CursorAdapter
    subdirs: ClassVar[tuple[str, ...]] = ("projects", "agent-transcripts")


__all__ = ["CursorAdapter", "CursorStore"]

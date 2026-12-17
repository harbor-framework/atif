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

"""OpenAI Codex CLI harness adapter and session store for ATIF v2.0."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.discovery import FilesystemSessionStore
from atif.adapters.protocol import AdapterInfo, ConvertOptions, StreamAdapter

from .norm import looks_like_codex
from .translator import translate_codex_to_atif_events


class CodexAdapter:
    """Built-in ATIF v2.0 stream adapter for OpenAI Codex CLI rollout and transcript logs."""

    info: ClassVar[AdapterInfo] = AdapterInfo(
        name="codex",
        label="Codex CLI",
        version=__version__,
        description="OpenAI Codex CLI rollout and transcript logs.",
        source="builtin",
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return looks_like_codex(sample)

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


class CodexStore(FilesystemSessionStore):
    """Built-in filesystem session store for OpenAI Codex CLI."""

    info: ClassVar[AdapterInfo] = CodexAdapter.info
    default_locations: ClassVar[tuple[str, ...]] = ("~/.codex",)
    adapter_cls: ClassVar[type[StreamAdapter]] = CodexAdapter
    subdirs: ClassVar[tuple[str, ...]] = ("sessions",)


__all__ = ["CodexAdapter", "CodexStore"]

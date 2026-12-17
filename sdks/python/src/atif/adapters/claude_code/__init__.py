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

"""Claude Code harness adapter and session store for ATIF v2.0."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.discovery import FilesystemSessionStore
from atif.adapters.protocol import AdapterInfo, ConvertOptions, StreamAdapter

from .norm import looks_like_claude_code
from .translator import translate_claude_code_to_atif_events


class ClaudeCodeAdapter:
    """Built-in ATIF v2.0 stream adapter for Claude Code JSONL session transcripts."""

    info: ClassVar[AdapterInfo] = AdapterInfo(
        name="claude-code",
        label="Claude Code",
        version=__version__,
        description="Claude Code JSONL session transcripts.",
        source="builtin",
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return looks_like_claude_code(sample)

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        yield from translate_claude_code_to_atif_events(
            raw,
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
            filename=opts.filename or "",
        )


class ClaudeCodeStore(FilesystemSessionStore):
    """Built-in filesystem session store for Claude Code, skipping ``subagents/``."""

    info: ClassVar[AdapterInfo] = ClaudeCodeAdapter.info
    default_locations: ClassVar[tuple[str, ...]] = ("~/.claude", "~/.config/claude")
    adapter_cls: ClassVar[type[StreamAdapter]] = ClaudeCodeAdapter
    subdirs: ClassVar[tuple[str, ...]] = ("projects",)
    skip_dirs: ClassVar[frozenset[str]] = frozenset({"subagents"})


__all__ = ["ClaudeCodeAdapter", "ClaudeCodeStore"]

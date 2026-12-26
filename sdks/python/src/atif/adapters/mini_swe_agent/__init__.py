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

from collections.abc import Iterator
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

from .parser import looks_like_mini_swe_agent
from .translator import translate_mini_swe_agent_to_atif_events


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

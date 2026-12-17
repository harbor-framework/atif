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

"""Cursor local coding-agent JSONL adapter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atif._version import __version__
from atif.adapters import AdapterInfo
from atif.adapters._common import apply_hints
from atif.adapters.discovery import DEFAULT_LOG_ROOTS, DiscoveredSession, discover_in_roots

from .norm import looks_like_cursor
from .translator import translate_cursor_to_atif_events


class CursorAdapter:
    """Built-in ATIF v2.0 adapter for Cursor agent transcript JSONL logs."""

    _applies_hints = True

    @property
    def info(self) -> AdapterInfo:
        return AdapterInfo(
            name="cursor",
            label="Cursor",
            version=__version__,
            log_roots=DEFAULT_LOG_ROOTS["cursor"],
            description="Cursor agent transcript JSONL logs.",
            source="builtin",
        )

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        del filename
        text = (
            raw_data.decode("utf-8", errors="replace")
            if isinstance(raw_data, (bytes, bytearray))
            else raw_data
        )
        return bool(looks_like_cursor(text))

    def convert(
        self,
        raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
        *,
        session_id: str = "",
        trajectory_id: str = "",
        filename: str = "",
        model: str = "",
        agent_version: str = "",
    ) -> list[dict[str, Any]]:
        events = translate_cursor_to_atif_events(
            raw_data,
            filename=filename,
            session_id=session_id,
            trajectory_id=trajectory_id,
        )
        return apply_hints(events, model=model, agent_version=agent_version)

    def discover(self, roots: Sequence[Path] | None = None) -> list[DiscoveredSession]:
        """Discover Cursor transcript logs under ``projects/`` and ``agent-transcripts/``."""
        return discover_in_roots(
            self.info.name,
            roots,
            self.info.log_roots,
            subdirs=("projects", "agent-transcripts"),
        )


__all__ = ["CursorAdapter"]

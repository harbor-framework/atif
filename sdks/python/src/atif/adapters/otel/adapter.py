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

"""Built-in ATIF v2.0 adapter wrapper for OpenTelemetry OTLP traces and logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atif._version import __version__
from atif.adapters import AdapterInfo
from atif.adapters._common import apply_hints
from atif.adapters.discovery import DiscoveredSession, discover_in_roots

from .buffer import looks_like_otel, translate_otel_to_atif_events


class OtelAdapter:
    """Built-in ATIF v2.0 adapter for OpenTelemetry OTLP traces and GenAI logs."""

    _applies_hints = True

    @property
    def info(self) -> AdapterInfo:
        return AdapterInfo(
            name="otel",
            label="OpenTelemetry",
            version=__version__,
            log_roots=(),
            description="OpenTelemetry OTLP traces and GenAI logs (JSON, JSONL, protobuf).",
            source="builtin",
        )

    def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
        return bool(looks_like_otel(raw_data, filename=filename))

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
        events = translate_otel_to_atif_events(
            raw_data,
            session_id=session_id,
            trajectory_id=trajectory_id,
            filename=filename,
            model=model,
            agent_version=agent_version,
        )
        return apply_hints(events, model=model, agent_version=agent_version)

    def discover(self, roots: Sequence[Path] | None = None) -> list[DiscoveredSession]:
        """Discover OTLP JSONL exports only when explicit ``roots`` are supplied."""
        if roots is None:
            return []
        return discover_in_roots(self.info.name, roots, self.info.log_roots)


__all__ = ["OtelAdapter"]

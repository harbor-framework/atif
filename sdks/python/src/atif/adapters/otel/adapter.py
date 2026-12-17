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

"""Built-in ATIF v2.0 stream adapter wrapper for OpenTelemetry OTLP traces and logs."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.protocol import AdapterInfo, ConvertOptions

from .buffer import looks_like_otel, translate_otel_to_atif_events


class OtelAdapter:
    """Built-in ATIF v2.0 stream adapter for OpenTelemetry OTLP traces and GenAI logs.

    OpenTelemetry exports have no default local session directory, so ``otel`` registers
    as a :class:`~atif.adapters.StreamAdapter` only (not a :class:`~atif.adapters.SessionStore`).

    Supported ``ConvertOptions.adapter_options`` keys:

    - ``limits`` (:class:`~atif.adapters.otel.OtlpLimits`): payload decode/output bounds.
    - ``logs`` (``bytes | bytearray | str | Mapping[str, Any]``): companion OTLP logs payload.
    - ``content_type`` (``str``): explicit MIME type for the primary payload.
    - ``logs_content_type`` (``str``): explicit MIME type for ``logs``.
    """

    info: ClassVar[AdapterInfo] = AdapterInfo(
        name="otel",
        label="OpenTelemetry",
        version=__version__,
        description="OpenTelemetry OTLP traces and GenAI logs (JSON, JSONL, protobuf).",
        source="builtin",
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        return bool(looks_like_otel(sample, filename=filename or ""))

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        extra = opts.adapter_options
        raw = stream.read()
        yield from translate_otel_to_atif_events(
            raw,
            session_id=opts.session_id or "",
            trajectory_id=opts.trajectory_id or "",
            filename=opts.filename or "",
            model=opts.model or "",
            agent_version=opts.agent_version or "",
            logs=extra.get("logs"),
            content_type=extra.get("content_type"),
            logs_content_type=extra.get("logs_content_type"),
            limits=extra.get("limits"),
        )


__all__ = ["OtelAdapter"]

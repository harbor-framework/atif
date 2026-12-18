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

from collections.abc import Iterator
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
)
from atif.adapters.streams import write_event_stream
from atif.errors import UnsupportedFormatError

from .buffer import looks_like_otel, translate_otel_to_atif_events


class OtelAdapter:
    """Built-in ATIF v2.0 adapter for OpenTelemetry OTLP traces and GenAI logs.

    OpenTelemetry exports have no default local session directory, so ``otel`` implements
    :class:`~atif.adapters.Importer` only (not :class:`~atif.adapters.SessionStore`).

    Supported ``ConvertOptions.adapter_options`` keys:

    - ``limits`` (:class:`~atif.adapters.otel.OtlpLimits`): payload decode/output bounds.
    - ``logs`` (``bytes | bytearray | str | Mapping[str, Any]``): companion OTLP logs payload.
    - ``content_type`` (``str``): explicit MIME type for the primary payload.
    - ``logs_content_type`` (``str``): explicit MIME type for ``logs``.
    """

    format: ClassVar[str] = "otel"
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    allow_empty_output: ClassVar[bool] = True
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="otel",
        label="OpenTelemetry",
        version=__version__,
        description="OpenTelemetry OTLP traces and GenAI logs (JSON, JSONL, protobuf).",
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import",),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        return bool(looks_like_otel(sample, filename=filename or ""))

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        extra = opts.adapter_options
        raw = stream.read()
        events = list(
            translate_otel_to_atif_events(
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
        )
        if raw.strip() and not events and not looks_like_otel(raw, filename=opts.filename or ""):
            raise UnsupportedFormatError(
                "Adapter 'otel' produced no step or action events from non-OTLP input."
            )
        yield from events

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


__all__ = ["OtelAdapter"]

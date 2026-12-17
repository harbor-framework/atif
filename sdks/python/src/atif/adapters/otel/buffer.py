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

"""In-memory multi-batch OTLP buffer, format detection, and Adapter entry point.

Because OpenTelemetry exporters routinely split a single trace across multiple
``BatchSpanProcessor`` requests, finish child spans before their parent, and
deliver ``/v1/logs`` separately from ``/v1/traces``, :class:`OtlpBuffer` stages
and deduplicates normalized :class:`~atif.adapters.otel.records.OtelSpanRecord`
and :class:`~atif.adapters.otel.records.OtelLogRecord` rows purely in memory
(zero external dependencies) before reconstructing and translating them into
ATIF v2.0 events. Callers needing durable cross-restart buffering can persist
the same dataclasses using :func:`extract_otel_span_records`,
:func:`extract_otel_log_records`, and :func:`reconstruct_otlp_requests_from_staged`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .reconstruct import reconstruct_otlp_requests_from_staged
from .records import OtelLogRecord, OtelSpanRecord
from .staging import extract_otel_log_records, extract_otel_span_records
from .translator import OtlpAtifTranslator
from .wire.limits import OtlpLimits
from .wire.protobuf import detect_pb_otlp_kind

_TRACE_KEYS = frozenset({"resourceSpans", "resource_spans"})
_LOG_KEYS = frozenset({"resourceLogs", "resource_logs"})
_OTLP_KEYS = _TRACE_KEYS | _LOG_KEYS
_EXCLUDED_KEYS = frozenset({"schema_version", "meta", "sessionId", "step_index"})
_MAX_DETECT_LINES = 50


def _is_otlp_mapping(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    if any(k in obj for k in _EXCLUDED_KEYS):
        return False
    return any(isinstance(obj.get(k), list) for k in _OTLP_KEYS)


def _iter_json_objects(text: str) -> Iterable[Mapping[str, Any]]:
    stripped = text.lstrip("\ufeff").strip()
    if not stripped:
        return
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, RecursionError):
            parsed = None
        if isinstance(parsed, Mapping):
            yield parsed
            return
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, Mapping):
                    yield item
            return
    for line in stripped.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(obj, Mapping):
            yield obj


def _looks_like_truncated_otlp_prefix(text: str) -> bool:
    """Inspect a truncated pretty-printed OTLP JSON prefix for top-level OTLP array keys."""
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith("["):
        stripped = stripped[1:].lstrip(" \t\r\n")
    if not stripped.startswith("{"):
        return False
    decoder = json.JSONDecoder()
    pos = 1
    n = len(stripped)
    saw_otlp = False
    for _ in range(32):
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n or stripped[pos] == "}":
            break
        try:
            key, end = decoder.raw_decode(stripped, pos)
        except (json.JSONDecodeError, RecursionError, ValueError):
            break
        if not isinstance(key, str):
            break
        if key in _EXCLUDED_KEYS:
            return False
        pos = end
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n or stripped[pos] != ":":
            break
        pos += 1
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if key in _OTLP_KEYS and stripped[pos] == "[":
            saw_otlp = True
        try:
            _, end = decoder.raw_decode(stripped, pos)
        except (json.JSONDecodeError, RecursionError, ValueError):
            break
        pos = end
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n or stripped[pos] != ",":
            break
        pos += 1
    return saw_otlp


def looks_like_otel(
    raw_data: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
    *,
    filename: str = "",
) -> bool:
    """Return ``True`` when ``raw_data`` holds OTLP JSON/JSONL/protobuf traces or logs."""
    del filename
    if isinstance(raw_data, Mapping):
        return _is_otlp_mapping(raw_data)
    if isinstance(raw_data, (bytes, bytearray)):
        raw_bytes = bytes(raw_data)
        head = raw_bytes.lstrip(b"\xef\xbb\xbf \t\r\n")
        if not head:
            return False
        if not head.startswith((b"{", b"[")):
            return detect_pb_otlp_kind(raw_bytes) is not None
        text = head.decode("utf-8", errors="replace")
    elif isinstance(raw_data, str):
        text = raw_data.lstrip("\ufeff \t\r\n")
        if not text.startswith(("{", "[")):
            return False
    elif isinstance(raw_data, Sequence):
        return any(_is_otlp_mapping(item) for item in raw_data[:_MAX_DETECT_LINES])
    else:
        return False

    for seen, obj in enumerate(_iter_json_objects(text), start=1):
        if _is_otlp_mapping(obj):
            return True
        if seen >= _MAX_DETECT_LINES:
            break
    return _looks_like_truncated_otlp_prefix(text)


class OtlpBuffer:
    """Zero-dependency in-memory buffer correlating split/out-of-order OTLP batches."""

    def __init__(self, *, limits: OtlpLimits | None = None) -> None:
        self._limits = limits
        self._spans: dict[tuple[str, str], OtelSpanRecord] = {}
        self._anonymous_spans: list[OtelSpanRecord] = []
        self._logs: dict[str, OtelLogRecord] = {}

    @property
    def span_count(self) -> int:
        """Number of deduplicated spans currently buffered."""
        return len(self._spans) + len(self._anonymous_spans)

    @property
    def log_count(self) -> int:
        """Number of deduplicated log records currently buffered."""
        return len(self._logs)

    def clear(self) -> None:
        """Discard all buffered spans and logs."""
        self._spans.clear()
        self._anonymous_spans.clear()
        self._logs.clear()

    def add_staged(
        self,
        *,
        spans: Iterable[OtelSpanRecord] = (),
        logs: Iterable[OtelLogRecord] = (),
    ) -> None:
        """Add already-extracted staged span and/or log records."""
        for sp in spans:
            if sp.trace_id and sp.span_id:
                self._spans[(sp.trace_id, sp.span_id)] = sp
            else:
                self._anonymous_spans.append(sp)
        for rec in logs:
            self._logs[rec.log_id] = rec

    def add_traces(
        self,
        payload: bytes | bytearray | str | Mapping[str, Any],
        *,
        content_type: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> int:
        """Decode and buffer an OTLP ``ExportTraceServiceRequest`` payload."""
        rows = extract_otel_span_records(
            payload, content_type=content_type, limits=limits or self._limits
        )
        self.add_staged(spans=rows)
        return len(rows)

    def add_logs(
        self,
        payload: bytes | bytearray | str | Mapping[str, Any],
        *,
        content_type: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> int:
        """Decode and buffer an OTLP ``ExportLogsServiceRequest`` payload."""
        rows = extract_otel_log_records(
            payload, content_type=content_type, limits=limits or self._limits
        )
        self.add_staged(logs=rows)
        return len(rows)

    def add(
        self,
        raw_data: bytes | bytearray | str | Mapping[str, Any] | Sequence[Any],
        *,
        content_type: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> tuple[int, int]:
        """Auto-route a JSON/JSONL/protobuf OTLP trace or log payload into the buffer."""
        eff_limits = limits or self._limits
        if isinstance(raw_data, Mapping):
            span_n = (
                self.add_traces(raw_data, limits=eff_limits)
                if any(k in raw_data for k in _TRACE_KEYS)
                else 0
            )
            log_n = (
                self.add_logs(raw_data, limits=eff_limits)
                if any(k in raw_data for k in _LOG_KEYS)
                else 0
            )
            return span_n, log_n
        if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes, bytearray)):
            total_s = total_l = 0
            for item in raw_data:
                if isinstance(item, Mapping):
                    s, l_cnt = self.add(item, limits=eff_limits)
                    total_s += s
                    total_l += l_cnt
            return total_s, total_l

        is_proto = bool(content_type and "protobuf" in content_type.lower())
        if isinstance(raw_data, (bytes, bytearray)) and not is_proto:
            head = bytes(raw_data).lstrip(b"\xef\xbb\xbf \t\r\n")
            is_proto = bool(head) and not head.startswith((b"{", b"["))
        if is_proto:
            pb_kind = (
                detect_pb_otlp_kind(raw_data) if isinstance(raw_data, (bytes, bytearray)) else None
            )
            if pb_kind == "logs":
                return 0, self.add_logs(raw_data, content_type=content_type, limits=eff_limits)
            return self.add_traces(raw_data, content_type=content_type, limits=eff_limits), 0

        text = (
            bytes(raw_data).decode("utf-8", errors="replace")
            if isinstance(raw_data, (bytes, bytearray))
            else raw_data
        )
        total_s = total_l = 0
        for obj in _iter_json_objects(text):
            s, l_cnt = self.add(obj, limits=eff_limits)
            total_s += s
            total_l += l_cnt
        return total_s, total_l

    def to_events(
        self,
        *,
        session_id_override: str | None = None,
        agent_name_override: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> list[dict[str, Any]]:
        """Reconstruct and translate all buffered spans and logs into ATIF-E event dicts."""
        spans = [*self._spans.values(), *self._anonymous_spans]
        logs = list(self._logs.values())
        if not spans and not logs:
            return []
        traces_req, logs_req = reconstruct_otlp_requests_from_staged(spans, logs)
        if traces_req is None and logs_req is None:
            return []
        return OtlpAtifTranslator().translate(
            traces=traces_req,
            logs=logs_req,
            session_id_override=session_id_override,
            agent_name_override=agent_name_override,
            limits=limits or self._limits,
        )

    def flush(
        self,
        *,
        session_id_override: str | None = None,
        agent_name_override: str | None = None,
        limits: OtlpLimits | None = None,
    ) -> list[dict[str, Any]]:
        """Translate all buffered records into ATIF-E events and clear the buffer."""
        try:
            return self.to_events(
                session_id_override=session_id_override,
                agent_name_override=agent_name_override,
                limits=limits,
            )
        finally:
            self.clear()


def translate_otel_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    model: str = "",
    agent_version: str = "",
    logs: bytes | bytearray | str | Mapping[str, Any] | None = None,
    content_type: str | None = None,
    logs_content_type: str | None = None,
    limits: OtlpLimits | None = None,
) -> list[dict[str, Any]]:
    """Adapter entry point converting OTLP traces/logs (single or JSONL) to ATIF-E events."""
    del trajectory_id, filename, model, agent_version
    buf = OtlpBuffer(limits=limits)
    buf.add(raw_data, content_type=content_type, limits=limits)
    if logs is not None:
        buf.add_logs(logs, content_type=logs_content_type, limits=limits)
    return buf.to_events(session_id_override=session_id.strip() or None, limits=limits)


__all__ = [
    "OtlpBuffer",
    "looks_like_otel",
    "translate_otel_to_atif_events",
]

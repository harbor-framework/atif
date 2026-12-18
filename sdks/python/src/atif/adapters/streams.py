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

"""Zero-dependency NDJSON stream helpers and ``write_event_stream`` for pure-Python adapters."""

from __future__ import annotations

import io
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, BinaryIO

from atif.adapters._common.events import iter_apply_hints
from atif.adapters.protocol import ConvertOptions, ConvertResult
from atif.findings import Finding

_ATIF_SCHEMA_VERSION = "ATIF-v2.0"


def build_events_meta(
    extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Construct the line-1 ``meta`` record for an ATIF v2.0 ``events`` stream."""
    meta_body: dict[str, Any] = {
        "schema_version": _ATIF_SCHEMA_VERSION,
        "document_type": "events",
    }
    if extensions:
        meta_body["extensions"] = {k: dict(v) for k, v in extensions.items()}
    return {"type": "meta", "meta": meta_body}


def strip_canonical_from_event(rec: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``rec`` with ``action.canonical`` omitted when ``normalize=False``."""
    if rec.get("type") != "event":
        return rec
    ev = rec.get("event")
    if not isinstance(ev, Mapping):
        return rec
    action = ev.get("action")
    if isinstance(action, Mapping) and "canonical" in action:
        new_action = {k: v for k, v in action.items() if k != "canonical"}
        return {**rec, "event": {**ev, "action": new_action}}
    step = ev.get("step")
    if isinstance(step, Mapping):
        actions = step.get("actions")
        if isinstance(actions, list) and any(
            isinstance(a, Mapping) and "canonical" in a for a in actions
        ):
            new_actions = [
                {k: v for k, v in a.items() if k != "canonical"}
                if isinstance(a, Mapping) and "canonical" in a
                else a
                for a in actions
            ]
            return {**rec, "event": {**ev, "step": {**step, "actions": new_actions}}}
    return rec


def _encode_ndjson_line(record: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
        + b"\n"
    )


def write_event_stream(
    destination: BinaryIO,
    events: Iterable[Mapping[str, Any]],
    *,
    findings: Sequence[Finding] = (),
    options: ConvertOptions | None = None,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> ConvertResult:
    """Serialize ATIF-E event dicts to ``destination`` as compact NDJSON (zero-dependency).

    Emits the line-1 ``meta`` header (only when at least one event is produced), applies
    ``options.model`` and ``options.agent_version`` fallback hints, strips ``canonical``
    payloads when ``options.normalize`` is ``False``, and returns a :class:`ConvertResult`.
    """
    opts = options or ConvertOptions()
    raw_stream = (dict(rec) if not isinstance(rec, dict) else rec for rec in events)
    hinted = iter_apply_hints(raw_stream, model=opts.model, agent_version=opts.agent_version)

    written = 0
    header_written = False
    for rec in hinted:
        out = rec if opts.normalize else strip_canonical_from_event(rec)
        if not header_written:
            destination.write(_encode_ndjson_line(build_events_meta(meta_extensions)))
            header_written = True
        destination.write(_encode_ndjson_line(out))
        written += 1

    return ConvertResult(records_written=written, findings=tuple(findings))


class PrefixedBinaryIO:
    """Replays an already-read prefix before forwarding reads to a non-seekable binary stream."""

    def __init__(self, prefix: bytes, inner: BinaryIO) -> None:
        self._buf = io.BytesIO(prefix)
        self._inner = inner

    def read(self, size: int = -1) -> bytes:
        head = self._buf.read(size)
        if size is None or size < 0:
            return head + self._inner.read()
        remaining = size - len(head)
        if remaining <= 0:
            return head
        return head + self._inner.read(remaining)

    def read1(self, size: int = -1) -> bytes:
        head = self._buf.read(size)
        if head:
            return head
        return self._inner.read(size)

    def readline(self, size: int = -1) -> bytes:
        head = self._buf.readline(size)
        if head.endswith(b"\n") or (size is not None and size >= 0 and len(head) >= size):
            return head
        rem = -1 if (size is None or size < 0) else size - len(head)
        return head + self._inner.readline(rem)

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class TrackingBinaryIO:
    """Wraps a binary stream to record whether any non-whitespace byte was consumed."""

    def __init__(self, inner: Any, *, initial_nonempty: bool = False) -> None:
        self._inner = inner
        self.saw_nonwhitespace = initial_nonempty

    def _note(self, data: bytes) -> bytes:
        if not self.saw_nonwhitespace and data and data.strip():
            self.saw_nonwhitespace = True
        return data

    def read(self, size: int = -1) -> bytes:
        return self._note(self._inner.read(size))

    def read1(self, size: int = -1) -> bytes:
        fn = getattr(self._inner, "read1", self._inner.read)
        return self._note(fn(size))

    def readline(self, size: int = -1) -> bytes:
        return self._note(self._inner.readline(size))

    def readlines(self, hint: int = -1) -> list[bytes]:
        lines: list[bytes] = self._inner.readlines(hint)
        if not self.saw_nonwhitespace and any(line.strip() for line in lines):
            self.saw_nonwhitespace = True
        return lines

    def __iter__(self) -> Iterator[bytes]:
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ContentSniffingBinaryIO:
    """Passthrough binary writer that sniffs for at least one content record without buffering.

    Forwards every ``write()`` immediately to ``destination``. Once a line containing a
    ``step``/``action`` event (for ``atif-e@2.0``) or ``step``/``trajectory`` record (for
    ``atif@2.0``) is observed, JSON inspection stops for the remainder of the stream.
    """

    _MAX_SNIFF_LINE_BYTES = 16 * 1024 * 1024

    def __init__(self, destination: BinaryIO, *, emits_format: str) -> None:
        self._destination = destination
        self._emits_events = emits_format == "atif-e@2.0"
        self._line_buf = bytearray()
        self._line_overflow = False
        self.saw_content = False
        self.bytes_written = 0

    def _inspect_line(self, raw_line: bytes) -> None:
        if self.saw_content:
            return
        text = raw_line.strip()
        if not text or not text.startswith(b"{"):
            return
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, Mapping):
            return
        rtype = obj.get("type")
        if self._emits_events:
            if rtype == "event":
                ev = obj.get("event")
                if isinstance(ev, Mapping) and ("step" in ev or "action" in ev):
                    self.saw_content = True
        elif rtype in ("step", "trajectory"):
            self.saw_content = True

    def write(self, data: bytes | bytearray | memoryview) -> int:
        chunk = bytes(data) if not isinstance(data, bytes) else data
        written = self._destination.write(chunk)
        self.bytes_written += len(chunk)
        if not self.saw_content and chunk:
            start = 0
            while not self.saw_content:
                nl = chunk.find(b"\n", start)
                if nl < 0:
                    rem = chunk[start:]
                    if not self._line_overflow:
                        if len(self._line_buf) + len(rem) <= self._MAX_SNIFF_LINE_BYTES:
                            self._line_buf.extend(rem)
                        else:
                            self._line_buf.clear()
                            self._line_overflow = True
                    break
                segment = chunk[start:nl]
                if not self._line_overflow:
                    if self._line_buf:
                        self._line_buf.extend(segment)
                        self._inspect_line(bytes(self._line_buf))
                        self._line_buf.clear()
                    else:
                        self._inspect_line(segment)
                else:
                    self._line_overflow = False
                start = nl + 1
            if self.saw_content:
                self._line_buf.clear()
        return written

    def finalize(self) -> None:
        """Inspect any trailing unterminated NDJSON line."""
        if not self.saw_content and self._line_buf and not self._line_overflow:
            self._inspect_line(bytes(self._line_buf))
        self._line_buf.clear()

    def flush(self) -> None:
        self._destination.flush()

    def writable(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._destination, name)


__all__ = [
    "ContentSniffingBinaryIO",
    "PrefixedBinaryIO",
    "TrackingBinaryIO",
    "build_events_meta",
    "strip_canonical_from_event",
    "write_event_stream",
]

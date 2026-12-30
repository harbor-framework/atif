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

"""Parse OpenCode exports and ``run --format json`` logs into session payloads."""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from atif.errors import UnsupportedFormatError

from .norm import (
    as_mapping,
    as_str,
    decode_opencode_text,
    is_future_run_json,
    is_opencode_export,
    is_opencode_session_info,
    is_run_json,
    load_json,
)

SchemaVersion = Literal["v1", "v2", "unknown"]
SessionSource = Literal["sqlite_store", "json_store", "session_export", "run_log"]

SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_STREAM_MSG = (
    "OpenCode SQLite database detected; use 'atif sync --from opencode --in <db> --out <dir>' "
    "instead of converting the .db file directly."
)
_SESSION_INFO_MSG = (
    "OpenCode pre-1.2 session JSON needs its storage/session, storage/message, "
    "and storage/part files; use 'atif sync --from opencode --in <storage-dir>' "
    "or convert the session file from that tree."
)
_CORRUPT_JSONL = "OpenCode JSONL contains a corrupt record."
_FOREIGN_JSONL = "OpenCode JSONL contains a non-OpenCode record."


@dataclass
class OpenCodeSessionPayload:
    """Normalized OpenCode session shared by exports, run logs, and local stores."""

    schema_version: SchemaVersion
    info: dict[str, Any]
    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    source: SessionSource = "session_export"
    vcs: dict[str, Any] | None = None
    root_id: str = ""
    parent_action_id: str = ""


def _json_object_line(text: str) -> dict[str, Any] | None:
    """Decode one JSONL line. Empty lines are skipped; anything else must be an object."""
    line = text.strip()
    if not line:
        return None
    obj = load_json(line)
    if not isinstance(obj, dict):
        raise UnsupportedFormatError(_CORRUPT_JSONL)
    return obj


def _items(text: str) -> list[dict[str, Any]]:
    if not text.startswith(("{", "[")):
        return []
    first, sep, rest = text.partition("\n")
    if sep and isinstance(first_obj := load_json(first.strip()), dict):
        return [
            first_obj,
            *(obj for ln in rest.split("\n") if (obj := _json_object_line(ln)) is not None),
        ]
    whole = load_json(text)
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list):
        if not all(isinstance(x, dict) for x in whole):
            raise UnsupportedFormatError(_CORRUPT_JSONL)
        return whole
    raise UnsupportedFormatError(_CORRUPT_JSONL)


def infer_run_schema_version(events: Sequence[Mapping[str, Any]]) -> SchemaVersion:
    """Infer V1 vs. V2 wire schema from ``opencode run --format json`` events.

    Returns ``"unknown"`` when only schema-neutral events (pure text/reasoning turns
    without tool calls, retries, or errors) are present.
    """
    saw_v1 = False
    for ev in events:
        if ev.get("type") in ("retry", "background_wait"):
            return "v2"
        if part := as_mapping(ev.get("part")):
            if as_str(part.get("partID")):
                return "v2"
            if as_str(part.get("callID")) and as_str(part.get("id")).startswith("prt_"):
                saw_v1 = True
        if err := as_mapping(ev.get("error")):
            if as_str(err.get("type")):
                return "v2"
            if as_str(err.get("name")):
                saw_v1 = True
    return "v1" if saw_v1 else "unknown"


def _export_payload(item: Mapping[str, Any]) -> OpenCodeSessionPayload:
    info = dict(item["info"])
    messages = [dict(m) for m in item["messages"] if isinstance(m, Mapping)]
    is_v1 = any(isinstance(m.get("parts"), list) for m in messages) or (
        not messages and "location" not in info
    )
    return OpenCodeSessionPayload("v1" if is_v1 else "v2", info, messages, source="session_export")


def _iter_classified(items: Iterable[Any]) -> Iterator[OpenCodeSessionPayload]:
    """Classify JSON objects into export payloads and grouped run-log sessions."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    saw_opencode = False
    saw_foreign = False
    for item in items:
        if not isinstance(item, Mapping):
            raise UnsupportedFormatError(_CORRUPT_JSONL)
        if is_opencode_export(item):
            saw_opencode = True
            if saw_foreign:
                raise UnsupportedFormatError(_FOREIGN_JSONL)
            yield _export_payload(item)
        elif is_run_json(item):
            saw_opencode = True
            if saw_foreign:
                raise UnsupportedFormatError(_FOREIGN_JSONL)
            grouped.setdefault(item["sessionID"].strip(), []).append(dict(item))
        elif is_future_run_json(item):
            continue
        elif is_opencode_session_info(item):
            raise UnsupportedFormatError(_SESSION_INFO_MSG)
        else:
            saw_foreign = True
            if saw_opencode:
                raise UnsupportedFormatError(_FOREIGN_JSONL)
    for sid in list(grouped):
        evs = grouped.pop(sid)
        yield OpenCodeSessionPayload(
            infer_run_schema_version(evs), {"id": sid}, events=evs, source="run_log"
        )


def parse_opencode_stream(
    raw: str | bytes | bytearray | Mapping[str, Any] | Iterable[Any],
) -> list[OpenCodeSessionPayload]:
    """Parse OpenCode export JSON/JSONL or ``run --format json`` NDJSON into sessions."""
    if isinstance(raw, (bytes, bytearray)) and bytes(raw[:16]) == SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    if isinstance(raw, (str, bytes, bytearray)):
        items: Iterable[Any] = _items(decode_opencode_text(raw))
    elif isinstance(raw, Mapping):
        items = (raw,)
    else:
        items = raw
    return list(_iter_classified(items))


def _iter_json_lines(stream: Any) -> Iterator[dict[str, Any]]:
    for line in stream:
        if (obj := _json_object_line(line.decode("utf-8", errors="replace"))) is not None:
            yield obj


def iter_opencode_stream_payloads(stream: Any) -> Any:
    """Yield JSONL session payloads as lines arrive, or return raw bytes for a buffered parse.

    Export payloads are yielded as soon as their line arrives. Run-log events are grouped
    by session and yielded when the stream ends, because one run session is incomplete until
    then. Pretty-printed JSON and arrays fall back to the buffered parser.
    """
    first_line = b""
    head = stream.readline(len(SQLITE_MAGIC))
    if head == SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    while head:
        chunk = head if head.endswith(b"\n") else head + stream.readline()
        if chunk.strip():
            first_line = chunk
            break
        head = stream.readline()
    if not first_line:
        return iter(())

    first_text = decode_opencode_text(first_line)
    if not first_text.startswith("{") or not isinstance(first_obj := load_json(first_text), dict):
        return first_line + stream.read()
    return _iter_classified(itertools.chain((first_obj,), _iter_json_lines(stream)))


__all__ = [
    "SQLITE_MAGIC",
    "OpenCodeSessionPayload",
    "SchemaVersion",
    "SessionSource",
    "infer_run_schema_version",
    "iter_opencode_stream_payloads",
    "parse_opencode_stream",
]

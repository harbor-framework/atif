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

"""Format detection, session ID derivation, and JSON/JSONL coercion for Cursor transcripts."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import extract_last_uuid, fallback_id

from .blocks import (
    build_cursor_assistant_block,
    build_cursor_tool_result_action,
    collect_cursor_parts,
    extract_cursor_media_part,
    extract_tool_result_text,
    map_cursor_stop_reason,
    non_empty_str,
    parse_cursor_args,
)
from .meta import is_cursor_meta_line, is_cursor_sts_line

logger = logging.getLogger(__name__)

__all_reexports__ = (
    build_cursor_assistant_block,
    build_cursor_tool_result_action,
    collect_cursor_parts,
    extract_cursor_media_part,
    extract_tool_result_text,
    map_cursor_stop_reason,
    parse_cursor_args,
)

DEFAULT_MAX_LINE_BYTES = 16 * 1024 * 1024
_GENERIC_CURSOR_STEMS = frozenset(
    {
        "transcript",
        "transcripts",
        "session",
        "chat",
        "history",
        "conversation",
        "log",
        "logs",
        "messages",
        "agent-transcript",
        "index",
    }
)
_GENERIC_CURSOR_DIRS = frozenset({"agent-transcripts", "logs", ".system_generated", "tmp"})


def is_excluded_cursor_line(obj: Mapping[str, Any]) -> bool:
    """Reject ATIF, OTLP, Claude Code, Codex, and indexed-step lines so detection never collides."""
    if "schema_version" in obj or isinstance(obj.get("steps"), list):
        return True
    if obj.get("type") in ("meta", "event", "header", "footer") and (
        "event" in obj or "meta" in obj or "trajectory" in obj
    ):
        return True
    if any(k in obj for k in ("resourceSpans", "resource_spans", "resourceLogs", "resource_logs")):
        return True
    if non_empty_str(obj, "sessionId") is not None and isinstance(obj.get("type"), str):
        return True
    if isinstance(obj.get("payload"), Mapping) or obj.get("record_type") == "state":
        return True
    step_idx = obj.get("step_index")
    return isinstance(step_idx, int) and not isinstance(step_idx, bool)


def is_cursor_line(obj: Mapping[str, Any]) -> bool:
    """Returns True if `obj` matches Cursor JSONL role/message, meta, or STS-v3 framing."""
    if is_cursor_meta_line(obj) or is_cursor_sts_line(obj):
        return True
    role = non_empty_str(obj, "role")
    if role is None or role.lower() not in ("user", "assistant"):
        return False
    msg = obj.get("message")
    if not isinstance(msg, Mapping):
        return False
    return isinstance(msg.get("content"), (list, str))


def _parse_cursor_json_doc(
    text: str,
    *,
    max_bytes: int = DEFAULT_MAX_LINE_BYTES,
    filename: str = "",
    warn_oversized: bool = False,
) -> Any | None:
    """Parses a bounded JSON array or multi-line JSON object; returns `None` for JSONL/invalid."""
    trimmed = text.lstrip("\ufeff").strip()
    is_array = trimmed.startswith("[") and trimmed.endswith("]")
    is_multiline_obj = trimmed.startswith("{") and trimmed.endswith("}") and "\n" in trimmed
    if not (is_array or is_multiline_obj):
        return None
    if is_multiline_obj:
        first_line = trimmed.split("\n", 1)[0].strip()
        if first_line.endswith("}"):
            try:
                json.loads(first_line)
                return None
            except (json.JSONDecodeError, RecursionError):
                pass
    size_bytes = len(trimmed.encode("utf-8", errors="ignore"))
    if size_bytes > max_bytes:
        if warn_oversized:
            logger.warning(
                "Skipping oversized Cursor JSON document (%d bytes > %d) in %s",
                size_bytes,
                max_bytes,
                filename or "<memory>",
            )
        return None
    try:
        parsed = json.loads(trimmed)
    except (json.JSONDecodeError, RecursionError):
        return None
    return parsed if isinstance(parsed, (list, Mapping)) else None


def _matches_cursor_items(items: Sequence[Any]) -> bool:
    saw = False
    for item in items:
        if not isinstance(item, Mapping) or is_excluded_cursor_line(item):
            return False
        if is_cursor_line(item):
            saw = True
    return saw


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos


def _decode_array_prefix(trimmed: str, limit: int = 10) -> list[Any]:
    decoder = json.JSONDecoder()
    items: list[Any] = []
    pos = _skip_ws(trimmed, 1)
    n = len(trimmed)
    while pos < n and len(items) < limit:
        if trimmed[pos] == "]":
            break
        try:
            obj, end = decoder.raw_decode(trimmed, pos)
        except (json.JSONDecodeError, RecursionError, ValueError):
            break
        items.append(obj)
        pos = _skip_ws(trimmed, end)
        if pos < n and trimmed[pos] == ",":
            pos = _skip_ws(trimmed, pos + 1)
        else:
            break
    return items


def _decode_key_colon(
    trimmed: str, pos: int, n: int, decoder: json.JSONDecoder
) -> tuple[str, int] | None:
    if pos >= n or trimmed[pos] == "}":
        return None
    try:
        key, end = decoder.raw_decode(trimmed, pos)
    except (json.JSONDecodeError, RecursionError, ValueError):
        return None
    if not isinstance(key, str):
        return None
    pos = _skip_ws(trimmed, end)
    if pos >= n or trimmed[pos] != ":":
        return None
    val_pos = _skip_ws(trimmed, pos + 1)
    return (key, val_pos) if val_pos < n else None


def _scan_message_content_start(trimmed: str, pos: int, decoder: json.JSONDecoder) -> bool:
    n = len(trimmed)
    pos = _skip_ws(trimmed, pos + 1)
    for _ in range(64):
        pair = _decode_key_colon(trimmed, pos, n, decoder)
        if pair is None:
            break
        key, val_pos = pair
        if key == "content" and trimmed[val_pos] in ('"', "["):
            return True
        try:
            _, end = decoder.raw_decode(trimmed, val_pos)
        except (json.JSONDecodeError, RecursionError, ValueError):
            break
        pos = _skip_ws(trimmed, end)
        if pos >= n or trimmed[pos] != ",":
            break
        pos = _skip_ws(trimmed, pos + 1)
    return False


def _decode_truncated_obj_prefix(trimmed: str) -> dict[str, Any] | None:
    trimmed = trimmed[:DEFAULT_MAX_LINE_BYTES]
    if not (trimmed.startswith("{") and "\n" in trimmed):
        return None
    first_line = trimmed.split("\n", 1)[0].strip()
    if first_line.endswith("}"):
        try:
            json.loads(first_line)
            return None
        except (json.JSONDecodeError, RecursionError):
            pass
    decoder = json.JSONDecoder()
    fields: dict[str, Any] = {}
    pos = _skip_ws(trimmed, 1)
    n = len(trimmed)
    for _ in range(128):
        pair = _decode_key_colon(trimmed, pos, n, decoder)
        if pair is None:
            break
        key, val_pos = pair
        try:
            val, end = decoder.raw_decode(trimmed, val_pos)
        except (json.JSONDecodeError, RecursionError, ValueError):
            if (
                key == "message"
                and trimmed[val_pos] == "{"
                and _scan_message_content_start(trimmed, val_pos, decoder)
            ):
                fields["message"] = {"content": ""}
            break
        fields[key] = val
        pos = _skip_ws(trimmed, end)
        if pos >= n or trimmed[pos] != ",":
            break
        pos = _skip_ws(trimmed, pos + 1)
    return fields or None


def looks_like_cursor(
    sample_text: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
) -> bool:
    """Detects whether `sample_text` is a Cursor JSONL or JSON transcript."""
    if isinstance(sample_text, Mapping):
        return _matches_cursor_items([sample_text])
    if isinstance(sample_text, (bytes, bytearray)):
        text = bytes(sample_text).decode("utf-8", errors="replace")
    elif isinstance(sample_text, str):
        text = sample_text
    elif isinstance(sample_text, Sequence):
        return _matches_cursor_items(sample_text[:10])
    else:
        return False

    doc = _parse_cursor_json_doc(text)
    if doc is not None:
        return _matches_cursor_items(doc[:10] if isinstance(doc, list) else [doc])

    trimmed_doc = text.lstrip("\ufeff").strip()
    if trimmed_doc.startswith("["):
        prefix_items = _decode_array_prefix(trimmed_doc)
        if prefix_items:
            return _matches_cursor_items(prefix_items)
    if trimmed_doc.startswith("{") and "\n" in trimmed_doc:
        prefix_obj = _decode_truncated_obj_prefix(trimmed_doc)
        if prefix_obj is not None:
            if is_excluded_cursor_line(prefix_obj):
                return False
            if _matches_cursor_items([prefix_obj]):
                return True

    non_empty = 0
    total = 0
    saw_cursor = False
    for raw_line in text.splitlines():
        if non_empty >= 10 or total >= 64:
            break
        total += 1
        line = raw_line.lstrip("\ufeff") if total == 1 else raw_line
        trimmed = line.strip()
        if not trimmed:
            continue
        non_empty += 1
        try:
            obj = json.loads(trimmed)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(obj, Mapping) or is_excluded_cursor_line(obj):
            return False
        if is_cursor_line(obj):
            saw_cursor = True
    return saw_cursor


def derive_cursor_session_id(filename: str, content: str = "") -> str:
    """Derives a session ID from filename UUID, stem (disambiguated when generic), or content."""
    if filename:
        norm_path = filename.replace("\\", "/")
        path_obj = Path(norm_path)
        stem = path_obj.stem.strip()
        if stem:
            if stem_uid := extract_last_uuid(stem):
                return stem_uid
            if stem.lower() in _GENERIC_CURSOR_STEMS:
                if path_uid := extract_last_uuid(filename):
                    return path_uid
                parents = [p for p in path_obj.parent.parts if p not in ("", "/", ".", "..")]
                if parents:
                    label = next(
                        (p for p in reversed(parents) if p.lower() not in _GENERIC_CURSOR_DIRS),
                        parents[-1],
                    )
                    digest = hashlib.sha256(
                        norm_path.encode("utf-8", errors="replace")
                    ).hexdigest()[:8]
                    return f"{label}-{stem}-{digest}"
                if content:
                    return fallback_id("cursor", content)
            return stem
        if path_uid := extract_last_uuid(filename):
            return path_uid
    if content:
        return fallback_id("cursor", content)
    return f"cursor-{uuid.uuid4().hex[:16]}"


def coerce_cursor_text(
    raw_data: Any, *, max_doc_bytes: int = DEFAULT_MAX_LINE_BYTES, filename: str = ""
) -> str:
    """Coerces str/bytes (JSONL, JSON array, pretty JSON), Mapping, or Sequence into JSONL text."""
    if isinstance(raw_data, (bytes, bytearray)):
        text = bytes(raw_data).decode("utf-8", errors="replace")
    elif isinstance(raw_data, str):
        text = raw_data
    elif isinstance(raw_data, Mapping):
        return json.dumps(dict(raw_data), ensure_ascii=False)
    else:
        return "\n".join(
            json.dumps(dict(x), ensure_ascii=False) for x in raw_data if isinstance(x, Mapping)
        )
    doc = _parse_cursor_json_doc(
        text, max_bytes=max_doc_bytes, filename=filename, warn_oversized=True
    )
    if isinstance(doc, Mapping):
        return json.dumps(dict(doc), ensure_ascii=False)
    if isinstance(doc, list):
        return "\n".join(
            json.dumps(dict(x), ensure_ascii=False) for x in doc if isinstance(x, Mapping)
        )
    return text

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

"""Format detection, step-transcript loading, and legacy session parsing for Antigravity CLI."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import (
    UUID_FULL_RE,
    extract_last_uuid,
    fallback_id,
    normalize_timestamp,
)

# Public agy 1.1.x+ step-transcript record types.
CORE_STEP_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE"})
INTERNAL_STEP_TYPES = frozenset({"CHECKPOINT", "CONVERSATION_HISTORY", "EPHEMERAL_MESSAGE"})
KNOWN_STEP_TYPES = frozenset(
    {
        *CORE_STEP_TYPES,
        *INTERNAL_STEP_TYPES,
        "SYSTEM_MESSAGE",
        "ERROR_MESSAGE",
        "RUN_COMMAND",
        "CODE_ACTION",
        "READ_FILE",
        "VIEW_FILE",
        "WRITE_FILE",
        "EDIT_FILE",
        "MCP_TOOL",
        "GREP_SEARCH",
        "CODE_SEARCH",
        "LIST_DIRECTORY",
        "FIND",
        "SEARCH_WEB",
        "READ_URL_CONTENT",
        "COMMAND_STATUS",
        "TOOL_RESULT",
        "TOOL_RESPONSE",
        "GENERIC",
    }
)
TERMINAL_STEP_STATUSES = frozenset({"DONE", "ERROR", "FAILED", "CANCELED", "CANCELLED", "INVALID"})
STEP_SOURCES = frozenset({"USER_EXPLICIT", "MODEL", "SYSTEM_SDK"})

_GENERIC_FILENAMES = frozenset({"transcript", "transcript_full", "session", "trajectory", "events"})
_GENERIC_DIRS = frozenset({"logs", ".system_generated", "brain", "tmp"})
_CREATED_AT_RE = re.compile(r"^Created At:\s*(.+)$")
_COMPLETED_AT_RE = re.compile(r"^Completed At:\s*(.+)$")
_LEGACY_PATH_HINT_RE = re.compile(r"(?:^|[/\\])(?:\.agy|antigravity[-_]cli)(?:[/\\.]|$)", re.I)


def is_valid_step_index(val: Any) -> bool:
    """Return True if ``val`` is a non-bool integer step index."""
    return isinstance(val, int) and not isinstance(val, bool)


def decode_raw_text(raw: str | bytes) -> str:
    """Decode bytes/str input and strip any leading UTF-8 BOM."""
    text = (
        raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    )
    return text.lstrip("\ufeff")


def normalize_agy_timestamp(value: Any) -> str:
    """Normalize ISO-8601 strings or Unix second/millisecond timestamps to RFC 3339 UTC."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        secs = float(value) / 1000.0 if abs(float(value)) >= 100_000_000_000 else float(value)
        try:
            parsed = dt.datetime.fromtimestamp(secs, tz=dt.UTC)
            return parsed.isoformat().replace("+00:00", "Z")
        except (OSError, OverflowError, ValueError):
            return ""
    if isinstance(value, str):
        return normalize_timestamp(value.strip(), fallback="")
    return ""


def _is_excluded_line(obj: Mapping[str, Any]) -> bool:
    """Reject ATIF, OTLP, Claude Code, Codex, and Cursor objects so detection never collides."""
    if "schema_version" in obj or isinstance(obj.get("steps"), list):
        return True
    if obj.get("type") in ("meta", "event", "header", "footer") and (
        "event" in obj or "meta" in obj or "trajectory" in obj
    ):
        return True
    if any(k in obj for k in ("resourceSpans", "resource_spans", "resourceLogs", "resource_logs")):
        return True
    if isinstance(obj.get("payload"), Mapping) or obj.get("record_type") == "state":
        return True
    if isinstance(obj.get("session"), Mapping) and isinstance(obj.get("items"), list):
        return True
    if isinstance(obj.get("role"), str) and isinstance(obj.get("message"), Mapping):
        return True
    tp = obj.get("type")
    if (
        isinstance(tp, str)
        and tp in ("user", "assistant", "system", "summary", "progress", "file-history-snapshot")
        and isinstance(obj.get("message"), Mapping)
    ):
        return True
    return tp == "session" and str(obj.get("agent") or "").lower() == "cursor"


def _has_antigravity_cli_path_hint(filename: str | None) -> bool:
    if not filename:
        return False
    return bool(_LEGACY_PATH_HINT_RE.search(filename))


def _looks_like_legacy_session(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    try:
        whole = json.loads(stripped)
        if (
            isinstance(whole, dict)
            and not _is_excluded_line(whole)
            and isinstance(whole.get("messages"), list)
            and (
                "sessionId" in whole
                or any(
                    isinstance(m, dict) and m.get("type") in ("user", "gemini")
                    for m in whole["messages"][:5]
                )
            )
        ):
            return True
    except json.JSONDecodeError:
        pass

    checked = 0
    saw_legacy = False
    for line in text.splitlines():
        item = line.strip()
        if not item:
            continue
        checked += 1
        if checked > 10:
            break
        try:
            obj = json.loads(item)
        except json.JSONDecodeError:
            return False
        if not isinstance(obj, dict) or _is_excluded_line(obj):
            return False
        tp = obj.get("type")
        if (
            tp in ("gemini", "message_update", "session_metadata")
            or "$rewindTo" in obj
            or "$set" in obj
        ):
            saw_legacy = True
    return saw_legacy


def looks_like_antigravity_cli(raw: str | bytes, *, filename: str | None = None) -> bool:
    """Return True if ``raw`` matches an Antigravity CLI step transcript or legacy session."""
    text = decode_raw_text(raw)
    if not text.strip():
        return False

    checked = 0
    saw_step_transcript = False
    for line in text.splitlines():
        item = line.strip()
        if not item:
            continue
        checked += 1
        if checked > 10:
            break
        try:
            obj = json.loads(item)
        except json.JSONDecodeError:
            saw_step_transcript = False
            break
        if not isinstance(obj, dict) or _is_excluded_line(obj):
            return False
        if is_valid_step_index(obj.get("step_index")):
            tp = str(obj.get("type") or "").upper()
            src = str(obj.get("source") or "").upper()
            if tp in KNOWN_STEP_TYPES or src in STEP_SOURCES:
                saw_step_transcript = True

    if saw_step_transcript:
        return True

    # Legacy pre-1.1 Gemini-style sessions are auto-claimed only when the path indicates
    # Antigravity CLI so generic Gemini CLI logs are not misclassified.
    return _has_antigravity_cli_path_hint(filename) and _looks_like_legacy_session(text)


def load_step_transcript(text: str) -> list[dict[str, Any]] | None:
    """Load and deduplicate agy 1.1.x+ step-transcript records.

    Replaces an earlier non-terminal (or identical) snapshot sharing
    ``(step_index, type, source)`` while preserving distinct terminal records
    that share a step index, then sorts stably by ``(rewinds, step_index, line_number)``.
    """
    entries: list[tuple[int, int, int, dict[str, Any]] | None] = []
    last_by_key: dict[tuple[int, str, str], int] = {}
    rewinds = 0
    for line_num, raw_line in enumerate(text.splitlines()):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        step_index = record.get("step_index")
        if not is_valid_step_index(step_index):
            continue

        rec_type = str(record.get("type") or "").upper()
        source = str(record.get("source") or "").upper()
        key = (step_index, rec_type, source)
        prev_pos = last_by_key.get(key)
        if prev_pos is not None:
            prev_entry = entries[prev_pos]
            if prev_entry is not None:
                prev_rec = prev_entry[3]
                prev_status = str(prev_rec.get("status") or "").upper()
                if prev_rec == record or prev_status not in TERMINAL_STEP_STATUSES:
                    entries[prev_pos] = None
                elif rec_type == "USER_INPUT":
                    # NOTE: agy doesn't log a rewind: it reuses the old one's step_index directly.
                    # If a previous key exists but not a duplicate or pending status, we treat it
                    # as a rewind
                    rewinds += 1
                    for old_key in list(last_by_key):
                        if old_key[0] >= step_index:
                            del last_by_key[old_key]
        entries.append((rewinds, step_index, line_num, record))
        last_by_key[key] = len(entries) - 1

    records = [entry for entry in entries if entry is not None]
    if not any(str(rec.get("type") or "").upper() in CORE_STEP_TYPES for *_, rec in records):
        return None
    records.sort(key=lambda item: item[:3])
    return [rec for *_, rec in records]


def _merge_message_update(message: dict[str, Any], update: Mapping[str, Any]) -> None:
    for key, value in update.items():
        if key in ("type", "id"):
            continue
        current = message.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            current.update(value)
        else:
            message[key] = value


def load_legacy_session(text: str) -> dict[str, Any] | None:
    """Load a legacy pre-1.1 JSON or event-sourced JSONL Antigravity CLI session."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        whole = json.loads(stripped)
        if isinstance(whole, dict) and isinstance(whole.get("messages"), list):
            return whole
    except json.JSONDecodeError:
        pass

    metadata: dict[str, Any] = {}
    message_ids: list[str] = []
    messages_by_id: dict[str, dict[str, Any]] = {}
    pending_updates: dict[str, list[dict[str, Any]]] = {}
    anon_seq = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue

        if "$rewindTo" in record:
            rewind_id = record["$rewindTo"]
            if isinstance(rewind_id, str) and rewind_id in message_ids:
                idx = message_ids.index(rewind_id)
                for removed in message_ids[idx:]:
                    messages_by_id.pop(removed, None)
                    pending_updates.pop(removed, None)
                del message_ids[idx:]
            else:
                message_ids.clear()
                messages_by_id.clear()
                pending_updates.clear()
        elif isinstance(record.get("$set"), dict):
            metadata.update(record["$set"])
        elif record.get("type") in ("user", "gemini"):
            mid = record.get("id")
            if not isinstance(mid, str) or not mid:
                anon_seq += 1
                mid = f"anon-{anon_seq}"
            if mid in messages_by_id:
                message = messages_by_id[mid]
                message.update(record)
            else:
                message = dict(record)
                message_ids.append(mid)
                messages_by_id[mid] = message
            for upd in pending_updates.pop(mid, ()):
                _merge_message_update(message, upd)
        elif record.get("type") == "message_update":
            mid = record.get("id")
            if isinstance(mid, str) and mid in messages_by_id:
                _merge_message_update(messages_by_id[mid], record)
            elif isinstance(mid, str):
                pending_updates.setdefault(mid, []).append(record)
        elif "sessionId" in record:
            for k, v in record.items():
                if k != "messages":
                    metadata[k] = v

    if not message_ids and not metadata:
        return None
    result: dict[str, Any] = {
        "sessionId": str(metadata.get("sessionId") or "").strip(),
        "messages": [messages_by_id[mid] for mid in message_ids],
    }
    for k, v in metadata.items():
        if k not in ("sessionId", "messages"):
            result[k] = v
    return result


_MAX_LEGACY_PEEK_BYTES = 16 * 1024 * 1024
_LEGACY_SESSION_ID_RE = re.compile(r'"sessionId"\s*:\s*"((?:[^"\\]|\\.)+)"')


def _session_id_from_mapping(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    sid = str(obj.get("sessionId") or "").strip()
    if sid:
        return sid
    if isinstance(obj.get("$set"), dict):
        return str(obj["$set"].get("sessionId") or "").strip()
    return ""


def extract_legacy_session_id(path: Path) -> str:
    """Peek at a legacy JSON or JSONL session file for its ``sessionId``."""
    try:
        with path.open("rb") as fh:
            raw_prefix = fh.read(65_536)
    except OSError:
        return ""
    prefix = decode_raw_text(raw_prefix)
    stripped_prefix = prefix.strip()
    if stripped_prefix.startswith("{"):
        try:
            whole = json.loads(stripped_prefix)
        except json.JSONDecodeError:
            whole = None
        if isinstance(whole, dict):
            sid = _session_id_from_mapping(whole)
            return sid or path.stem.removeprefix("session-").strip()

    first_non_empty = ""
    first_line_parsed = False
    checked = 0
    for line in prefix.splitlines():
        item = line.strip()
        if not item:
            continue
        if not first_non_empty:
            first_non_empty = item
        checked += 1
        if checked > 10:
            break
        try:
            obj = json.loads(item)
        except json.JSONDecodeError:
            break
        if checked == 1:
            first_line_parsed = True
        sid = _session_id_from_mapping(obj)
        if sid:
            return sid

    # Handle multiline legacy JSON files larger than the 64 KiB prefix.
    if not first_line_parsed and first_non_empty.startswith("{") and len(raw_prefix) == 65_536:
        try:
            if path.stat().st_size <= _MAX_LEGACY_PEEK_BYTES:
                whole_full = json.loads(decode_raw_text(path.read_bytes()))
                sid = _session_id_from_mapping(whole_full)
                if sid:
                    return sid
            else:
                head = prefix.split('"messages"', 1)[0]
                match = _LEGACY_SESSION_ID_RE.search(head)
                if match:
                    sid = str(json.loads(f'"{match.group(1)}"') or "").strip()
                    if sid:
                        return sid
        except (OSError, json.JSONDecodeError):
            pass

    return path.stem.removeprefix("session-").strip()


def derive_session_id(
    *,
    explicit_id: str = "",
    filename: str = "",
    raw_text: str = "",
) -> str:
    """Resolve a deterministic session/trajectory ID from hints, path, or content hash."""
    if explicit_id.strip():
        return explicit_id.strip()
    if filename:
        p = Path(filename)
        for anc in p.parents:
            if anc.name == ".system_generated" and anc.parent.name:
                return anc.parent.name
            if UUID_FULL_RE.match(anc.name):
                return anc.name
        stem = p.stem
        if stem.startswith("session-"):
            candidate = stem.removeprefix("session-").strip()
            if candidate:
                return candidate
        if stem and stem.lower() not in _GENERIC_FILENAMES:
            return stem
        uuid_hit = extract_last_uuid(filename)
        if uuid_hit:
            return uuid_hit
        for part in reversed(p.parent.parts):
            if part and part not in _GENERIC_DIRS and part != "/":
                return part
    return fallback_id("antigravity-cli", raw_text)


def unwrap_user_request(text: str) -> str:
    """Unwrap `<USER_REQUEST>...</USER_REQUEST>` scaffolding from Antigravity CLI user steps."""
    stripped = text.strip()
    if stripped.startswith("<USER_REQUEST>"):
        end = stripped.find("</USER_REQUEST>")
        if end > len("<USER_REQUEST>"):
            return stripped[len("<USER_REQUEST>") : end].strip()
    meta_idx = stripped.find("<ADDITIONAL_METADATA>")
    if meta_idx > 0 and "</ADDITIONAL_METADATA>" in stripped[meta_idx:]:
        return stripped[:meta_idx].strip()
    return text


def parse_tool_header_timestamps(text: str) -> tuple[str, str, str]:
    """Parse optional leading `Created At:` / `Completed At:` lines from tool output text.

    Returns ``(created_at_iso, completed_at_iso, body)``.
    """
    if not text:
        return "", "", ""
    lines = text.splitlines()
    created_at = ""
    completed_at = ""
    consumed = 0
    for line in lines[:3]:
        s = line.strip()
        if not created_at:
            m = _CREATED_AT_RE.match(s)
            if m:
                created_at = normalize_agy_timestamp(m.group(1))
                consumed += 1
                continue
        if not completed_at:
            m = _COMPLETED_AT_RE.match(s)
            if m:
                completed_at = normalize_agy_timestamp(m.group(1))
                consumed += 1
                continue
        break
    if consumed == 0:
        return "", "", text
    body = "\n".join(lines[consumed:]).lstrip("\n")
    return created_at, completed_at, body

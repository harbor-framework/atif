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

"""Format detection, envelope parsing, and normalization for Antigravity logs."""

from __future__ import annotations

import re
import string
from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import parse_json_or_jsonl, parse_json_safe

from .tool_output import LITERAL_ARG_KEYS, TOOL_OUTPUT_TYPES, parse_tool_output

__all_reexports__ = (TOOL_OUTPUT_TYPES,)

# Length-preserving ASCII casefold table (avoids index drift on chars like 'İ' -> 'i\u0307').
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

_NON_TOOL_OUTPUT_TYPES = frozenset(
    {"PLANNER_RESPONSE", "MODEL_RESPONSE", "ASSISTANT", "USER_INPUT", "USER"}
)
_ANTIGRAVITY_STEP_TYPES = frozenset(
    {
        "USER_INPUT",
        "PLANNER_RESPONSE",
        "CHECKPOINT",
        "SYSTEM_MESSAGE",
        "ERROR_MESSAGE",
        "EPHEMERAL_MESSAGE",
        "CONVERSATION_HISTORY",
        "RUN_COMMAND",
        "VIEW_FILE",
        "TOOL_RESPONSE",
        *TOOL_OUTPUT_TYPES,
    }
)
_ANTIGRAVITY_SOURCES = frozenset({"USER_EXPLICIT", "MODEL", "SYSTEM_SDK"})

_SESSION_HEADER_LINE_RE = re.compile(
    r"^\[(Current session|Memory for current session|From):\s*([^\]\s][^\]]*)\]\s*$"
)
_SESSION_TAG_INLINE_RE = re.compile(
    r"(?m)^[ \t]*\[Current session:[ \t]*([^\]\s][^\]\r\n]{0,255})\][ \t]*\r?$"
)
_MESSAGE_MARKER = "[Message]"
_MESSAGE_SENDER_RE = re.compile(r"\bsender=([^\s\]]+)")
_MESSAGE_CONTENT_RE = re.compile(r"\bcontent=")
# Only the start of a system message is scanned for the `[Message]` envelope.
SUBAGENT_MESSAGE_SCAN_MAX_CHARS = 64 * 1024
_SUBAGENT_BRAIN_DIR_RE = re.compile(
    r"/brain/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/"
)
_VALID_FRONTMATTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")
_YAML_TOP_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*[ \t]*:(?:[ \t]+.*|[ \t]*)$")


def coerce_records(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> list[dict[str, Any]]:
    """Normalizes raw Antigravity JSON, JSONL, or sequence inputs into record dicts."""
    if isinstance(raw_data, (str, bytes, Mapping)):
        doc, lines, _ = parse_json_or_jsonl(raw_data)
        return [doc] if doc is not None else lines
    return [dict(x) for x in raw_data if isinstance(x, Mapping)]


def _is_excluded_antigravity_line(obj: Mapping[str, Any]) -> bool:
    """Reject ATIF, OTLP, Claude Code, Codex, and Cursor lines so detection never collides."""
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
    tp = obj.get("type")
    if isinstance(tp, str) and tp not in _ANTIGRAVITY_STEP_TYPES:
        if str(obj.get("sessionId") or "").strip():
            return True
        if tp == "session" and str(obj.get("agent") or "").lower() == "cursor":
            return True
        if tp == "message" and isinstance(obj.get("message"), Mapping):
            return True
    return isinstance(obj.get("role"), str) and isinstance(obj.get("message"), Mapping)


def looks_like_antigravity(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> bool:
    """Returns True if `raw_data` matches Antigravity transcript JSONL."""
    records = coerce_records(raw_data)
    saw_ag = False
    for obj in records[:10]:
        if _is_excluded_antigravity_line(obj):
            return False
        step_idx = obj.get("step_index")
        has_valid_step_idx = isinstance(step_idx, int) and not isinstance(step_idx, bool)
        thinking = obj.get("thinking")
        has_thinking_record = isinstance(thinking, str) and bool(thinking.strip())
        if (
            obj.get("type") in _ANTIGRAVITY_STEP_TYPES
            or obj.get("source") in _ANTIGRAVITY_SOURCES
            or has_valid_step_idx
            or has_thinking_record
        ):
            saw_ag = True
    return saw_ag


def _strip_closed_blocks(
    text: str, open_tag: str, close_tag: str, *, ignore_case: bool = False
) -> tuple[str, list[str]]:
    haystack = text.translate(_ASCII_LOWER) if ignore_case else text
    needle_open = open_tag.translate(_ASCII_LOWER) if ignore_case else open_tag
    needle_close = close_tag.translate(_ASCII_LOWER) if ignore_case else close_tag
    out: list[str] = []
    removed: list[str] = []
    pos = 0
    while True:
        start = haystack.find(needle_open, pos)
        if start < 0:
            out.append(text[pos:])
            break
        end = haystack.find(needle_close, start + len(needle_open))
        if end < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        removed.append(text[start + len(needle_open) : end])
        pos = end + len(needle_close)
    return "".join(out), removed


def extract_tag_block(text: str, open_tag: str, close_tag: str) -> str | None:
    """Extracts the substring enclosed by the first `open_tag`/`close_tag` pair."""
    start = text.find(open_tag)
    if start < 0:
        return None
    content_start = start + len(open_tag)
    end = text.find(close_tag, content_start)
    return text[content_start:end] if end >= 0 else None


def _strip_leading_session_headers(text: str) -> tuple[str, str, str]:
    lines = (text or "").lstrip().splitlines()
    session_tag = ""
    sender_tag = ""
    headers_matched = 0
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped and headers_matched:
            idx += 1
            continue
        match = _SESSION_HEADER_LINE_RE.match(stripped)
        if not match:
            break
        headers_matched += 1
        key, raw_val = match.group(1), match.group(2).strip()
        if key == "Current session" and not session_tag:
            session_tag = raw_val
        elif key == "From" and not sender_tag:
            sender_tag = raw_val
        idx += 1
    if not headers_matched:
        return (text or "").strip(), "", ""
    return "\n".join(lines[idx:]).strip(), session_tag, sender_tag


def extract_leading_frontmatter_name(text: str) -> str:
    """Extracts a validated agent `name:` from leading YAML frontmatter, if present."""
    header_window = text.lstrip()[:4000]
    m = re.match(r"^---[ \t]*\r?\n", header_window)
    if not m:
        return ""
    open_len = m.end()
    end_m = re.search(r"\r?\n---[ \t]*(?:\r?\n|$)", header_window[open_len - 1 :])
    if not end_m:
        return ""
    fm_block = header_window[open_len : open_len - 1 + end_m.start()]
    for ln in fm_block.splitlines():
        if (
            ln.strip()
            and not ln.strip().startswith("#")
            and not _YAML_TOP_KEY_RE.match(ln)
            and not re.match(r"^(?:[ \t]+\S|-[ \t]+\S)", ln)
        ):
            return ""
    for ln in fm_block.splitlines():
        nm = re.match(r"^name[ \t]*:[ \t]*(.+?)[ \t]*$", ln)
        if nm:
            val = nm.group(1).strip().strip("'\"")
            if _VALID_FRONTMATTER_NAME_RE.fullmatch(val):
                return val
    return ""


def parse_user_turn(content_text: str) -> tuple[str, str, list[str]]:
    """Parses user envelope into `(clean_prompt, session_tag, context_summaries)`."""
    raw = content_text or ""
    raw_no_summary, summaries = _strip_closed_blocks(
        raw, "<CONTEXT_SUMMARY>", "</CONTEXT_SUMMARY>", ignore_case=True
    )
    req_body = extract_tag_block(raw_no_summary, "<USER_REQUEST>", "</USER_REQUEST>")
    if req_body is not None:
        without_summary = req_body
    else:
        without_summary, _ = _strip_closed_blocks(
            raw_no_summary, "<ADDITIONAL_METADATA>", "</ADDITIONAL_METADATA>"
        )
    fallback_tag = ""
    for sb in summaries:
        m = _SESSION_TAG_INLINE_RE.search(sb)
        if m:
            fallback_tag = m.group(1).strip()
            break
    clean_body, session_tag, _ = _strip_leading_session_headers(without_summary)
    return clean_body, (session_tag or fallback_tag), [s.strip() for s in summaries if s.strip()]


def is_tool_output_entry(
    step_type: str,
    tool_calls_raw: Any,
    thinking_text: str,
    content_text: str,
    has_pending_actions: bool,
) -> bool:
    """Returns True when an Antigravity entry carries tool execution output."""
    if step_type in TOOL_OUTPUT_TYPES:
        return True
    if tool_calls_raw or thinking_text:
        return False
    if content_text.startswith("Created At:"):
        return True
    return step_type not in _NON_TOOL_OUTPUT_TYPES and has_pending_actions


def normalize_tool_args(raw_args: Any) -> dict[str, Any]:
    """Parses JSON-encoded tool argument payloads and nested JSON string values."""
    parsed = parse_json_safe(raw_args) if isinstance(raw_args, str) else raw_args
    if not isinstance(parsed, Mapping):
        return {"input": str(parsed)} if parsed is not None else {}
    out: dict[str, Any] = {}
    for k, v in parsed.items():
        key_str = str(k)
        val = v
        if isinstance(val, str) and key_str.lower() not in LITERAL_ARG_KEYS:
            s = val.strip()
            if len(s) >= 2 and (
                (s[0] == '"' and s[-1] == '"')
                or (s[0] == "[" and s[-1] == "]")
                or (s[0] == "{" and s[-1] == "}")
            ):
                val = parse_json_safe(s)
        out[key_str] = val
    return out


def extract_subagent_cids(text: str) -> list[str]:
    """Extracts deduplicated child conversation IDs from subagent output text."""
    raw_text = text or ""
    parsed_out = parse_tool_output(raw_text)
    sub_out = parse_json_safe(parsed_out.get("output"))
    if isinstance(sub_out, Mapping):
        if isinstance(sub_out.get("subagents"), list):
            found = [
                str(item["conversationId"]).strip()
                for item in sub_out["subagents"]
                if isinstance(item, Mapping) and str(item.get("conversationId") or "").strip()
            ]
            if found:
                return list(dict.fromkeys(found))
        if sub_out.get("conversationId"):
            cid_s = str(sub_out["conversationId"]).strip()
            if cid_s:
                return [cid_s]
    cids = list(
        dict.fromkeys(
            m.strip()
            for m in re.findall(r'"conversationId"\s*:\s*"([^"]+)"', raw_text)
            if m.strip()
        )
    )
    if not cids:
        cids = list(dict.fromkeys(_SUBAGENT_BRAIN_DIR_RE.findall(raw_text)))
    return cids


def find_subagent_parent_sender(
    text: str, *, max_scan_chars: int = SUBAGENT_MESSAGE_SCAN_MAX_CHARS
) -> str:
    """Returns the `sender=` of the first `[Message] ... sender=... content=` line, or ''.

    Linear-time replacement for a backtracking regex: only the first
    `max_scan_chars` characters are scanned, and each line is visited once.
    """
    window_end = min(len(text or ""), max(0, max_scan_chars))
    pos = 0
    while pos < window_end:
        start = text.find(_MESSAGE_MARKER, pos, window_end)
        if start < 0:
            return ""
        line_end = text.find("\n", start, window_end)
        if line_end < 0:
            line_end = window_end
        m_sender = _MESSAGE_SENDER_RE.search(text, start + len(_MESSAGE_MARKER), line_end)
        if m_sender and _MESSAGE_CONTENT_RE.search(text, m_sender.end(), line_end):
            return m_sender.group(1)
        pos = line_end + 1
    return ""


def media_parts(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extracts ATIF media `ContentPart` entries from an Antigravity step record."""
    parts: list[dict[str, Any]] = []
    raw_media = entry.get("media")
    if not isinstance(raw_media, list):
        return parts
    for item in raw_media:
        if not isinstance(item, Mapping):
            continue
        mtype = str(item.get("mime_type") or item.get("media_type") or "application/octet-stream")
        uri = str(item.get("uri") or "")
        if uri:
            parts.append({"source": {"media_type": mtype, "uri": uri}})
    return parts

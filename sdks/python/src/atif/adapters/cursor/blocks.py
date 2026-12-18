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

"""Content block, media, stop-reason, and tool-result builders for Cursor transcripts."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from atif.adapters._common._helpers import safe_optional_int
from atif.adapters._common.normalize import (
    convert_media_block,
    data_uri_mime,
    exit_code_canonical,
    parse_optional_bool,
    parse_tool_args,
)

MEDIA_BLOCK_TYPES = frozenset({"image", "document", "input_image", "image_url"})
_CURSOR_STOP_MAP: dict[str, str] = {
    "end_turn": "completed",
    "stop": "completed",
    "stop_sequence": "completed",
    "completed": "completed",
    "tool_use": "tools",
    "tool_calls": "tools",
    "tools": "tools",
    "max_tokens": "max_tokens",
    "length": "max_tokens",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "error": "errored",
    "errored": "errored",
    "refusal": "refused",
    "refused": "refused",
}


def non_empty_str(obj: Mapping[str, Any], key: str) -> str | None:
    """Returns a stripped non-empty string value for `key`, or `None`."""
    raw = obj.get(key)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return None


def extract_tool_result_text(val: Any) -> str:
    """Flattens Cursor `tool_result.content` (string, list of strings/blocks, or JSON) to text."""
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        pieces: list[str] = []
        for item in val:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str):
                    pieces.append(txt)
                else:
                    try:
                        pieces.append(json.dumps(dict(item), ensure_ascii=False, sort_keys=True))
                    except TypeError:
                        pieces.append(str(item))
        return "\n".join(pieces)
    try:
        return json.dumps(val, ensure_ascii=False, sort_keys=True)
    except TypeError:
        return str(val)


def extract_tool_result_output_parts(val: Any) -> list[dict[str, Any]]:
    """Converts Cursor `tool_result.content` into structured ATIF `ContentPart` dicts."""
    if val is None:
        return []
    if isinstance(val, str):
        return [{"text": val}] if val else []
    if isinstance(val, list):
        parts: list[dict[str, Any]] = []
        text_buf: list[str] = []

        def _flush_text() -> None:
            if text_buf:
                joined = "\n".join(text_buf)
                if joined:
                    parts.append({"text": joined})
                text_buf.clear()

        for item in val:
            if isinstance(item, str):
                text_buf.append(item)
            elif isinstance(item, Mapping):
                btype = str(item.get("type") or "").strip().lower()
                if btype in MEDIA_BLOCK_TYPES:
                    media = extract_cursor_media_part(item)
                    if media is not None:
                        _flush_text()
                        parts.append(media)
                        continue
                txt = item.get("text")
                if isinstance(txt, str):
                    text_buf.append(txt)
                else:
                    try:
                        text_buf.append(json.dumps(dict(item), ensure_ascii=False, sort_keys=True))
                    except TypeError:
                        text_buf.append(str(item))
        _flush_text()
        return parts
    text = extract_tool_result_text(val)
    return [{"text": text}] if text else []


def extract_cursor_media_part(block: Mapping[str, Any]) -> dict[str, Any] | None:
    """Converts a Cursor `image`/`document` block into an ATIF media `ContentPart`."""
    part = convert_media_block(block)
    if part is not None:
        return part
    btype = str(block.get("type") or "").strip().lower()
    if btype in ("image", "input_image", "image_url"):
        url = block.get("image_url") or block.get("url")
        if isinstance(url, Mapping):
            url = url.get("url")
        if url is not None:
            url_str = str(url).strip()
            if url_str:
                mtype = str(
                    block.get("media_type")
                    or block.get("mime_type")
                    or data_uri_mime(url_str, default="image/png")
                )
                return {"source": {"media_type": mtype, "uri": url_str}}
    return None


def map_cursor_stop_reason(obj: Mapping[str, Any], msg: Mapping[str, Any]) -> str | None:
    """Maps an explicit Cursor `stop_reason`/`finish_reason` to ATIF v2.0, if present."""
    raw = (
        non_empty_str(msg, "stop_reason")
        or non_empty_str(msg, "finish_reason")
        or non_empty_str(obj, "stop_reason")
        or non_empty_str(obj, "finish_reason")
    )
    if raw is None:
        return None
    low = raw.lower()
    return _CURSOR_STOP_MAP.get(low, low)


def parse_cursor_args(val: Any) -> dict[str, Any]:
    """Coerces Cursor tool call `input`/`arguments` into a JSON object dict."""
    return parse_tool_args(val, non_mapping_key="raw", non_str_key="value")


def build_cursor_tool_result_action(
    block: Mapping[str, Any],
    action_canonical_types: Mapping[str, str],
    *,
    fallback_obj: Mapping[str, Any] | None = None,
    unpaired_call_ids: deque[str] | None = None,
    active_call_ids: Mapping[str, deque[str]] | None = None,
    resolved_call_ids: dict[str, str] | None = None,
    seen_call_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Builds an ATIF action completion dict from a Cursor `tool_result` block or tool message."""
    fb = fallback_obj or {}
    fb_id = (
        None if str(fb.get("type") or "").strip().lower() == "message" else non_empty_str(fb, "id")
    )
    tool_id = (
        non_empty_str(block, "tool_use_id")
        or non_empty_str(block, "tool_call_id")
        or non_empty_str(fb, "tool_use_id")
        or non_empty_str(fb, "tool_call_id")
        or non_empty_str(block, "id")
        or fb_id
    )
    if tool_id is not None:
        queue = active_call_ids.get(tool_id) if active_call_ids is not None else None
        if queue:
            resolved = queue.popleft()
            if resolved_call_ids is not None:
                resolved_call_ids[tool_id] = resolved
            tool_id = resolved
        elif resolved_call_ids is not None:
            tool_id = resolved_call_ids.get(tool_id, tool_id)
    elif tool_id is None:
        tool_id = unpaired_call_ids.popleft() if unpaired_call_ids else None
    if tool_id is None:
        return None
    raw_err = block.get("is_error") if block.get("is_error") is not None else fb.get("is_error")
    parsed_err = parse_optional_bool(raw_err)
    errored = bool(parsed_err)
    raw_out = block.get("content") if "content" in block else block.get("output")
    output_parts = extract_tool_result_output_parts(raw_out)
    output_text = "\n".join(p["text"] for p in output_parts if isinstance(p.get("text"), str))
    raw_ec = next(
        (
            src.get(k)
            for src in (block, fb)
            for k in ("exit_code", "exitCode")
            if src.get(k) is not None
        ),
        None,
    )
    exit_code = safe_optional_int(raw_ec)
    if parsed_err is None and exit_code is not None and exit_code != 0:
        errored = True
    act: dict[str, Any] = {"action_id": tool_id, "errored": errored}
    if seen_call_ids is not None and tool_id not in seen_call_ids:
        act["type"] = "tool"
        act["name"] = (
            non_empty_str(block, "name")
            or non_empty_str(block, "tool_name")
            or non_empty_str(fb, "name")
            or non_empty_str(fb, "tool_name")
            or "tool_output"
        )
    if output_parts:
        act["output"] = output_parts
    exit_canon = exit_code_canonical(action_canonical_types.get(tool_id), exit_code)
    if exit_canon is not None:
        act["canonical"] = exit_canon
    if errored:
        act["error"] = {
            "message": (output_text.strip() or "Tool execution failed")[:500],
            "code": "tool_error",
        }
    return act


def collect_cursor_parts(
    raw_content: Any,
    *,
    on_tool_result: Callable[[Mapping[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Extracts text/media parts from a user or system message and dispatches `tool_result`s."""
    parts: list[dict[str, Any]] = []
    if isinstance(raw_content, str):
        return [{"text": raw_content}] if raw_content.strip() else parts
    if not isinstance(raw_content, list):
        return parts
    for block in raw_content:
        if not isinstance(block, Mapping):
            if isinstance(block, str) and block.strip():
                parts.append({"text": block})
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype == "text":
            txt = block.get("text")
            if isinstance(txt, str) and txt.strip():
                parts.append({"text": txt})
        elif btype in MEDIA_BLOCK_TYPES:
            media = extract_cursor_media_part(block)
            if media is not None:
                parts.append(media)
        elif on_tool_result is not None and btype == "tool_result":
            on_tool_result(block)
    return parts


def _assign_cursor_call_id(
    block: Mapping[str, Any],
    next_call_id: Callable[[str], str],
    unpaired_call_ids: deque[str] | None,
    seen_call_ids: set[str] | None,
    active_call_ids: dict[str, deque[str]] | None,
    resolved_call_ids: dict[str, str] | None = None,
) -> str:
    explicit_id = non_empty_str(block, "id") or non_empty_str(block, "call_id")
    if explicit_id is not None:
        call_id = explicit_id
        if seen_call_ids is not None:
            if call_id in seen_call_ids:
                suffix = 2
                while f"{explicit_id}#{suffix}" in seen_call_ids:
                    suffix += 1
                call_id = f"{explicit_id}#{suffix}"
            seen_call_ids.add(call_id)
        if active_call_ids is not None:
            active_call_ids.setdefault(explicit_id, deque()).append(call_id)
        if resolved_call_ids is not None:
            resolved_call_ids[explicit_id] = call_id
        return call_id
    call_id = next_call_id("cur-call")
    while seen_call_ids is not None and call_id in seen_call_ids:
        call_id = next_call_id("cur-call")
    if seen_call_ids is not None:
        seen_call_ids.add(call_id)
    if unpaired_call_ids is not None:
        unpaired_call_ids.append(call_id)
    return call_id


def build_cursor_assistant_block(
    block: Any,
    *,
    next_call_id: Callable[[str], str],
    canonicalize_fn: Any,
    action_canonical_types: dict[str, str],
    cwd: str = "",
    timestamp: str = "",
    unpaired_call_ids: deque[str] | None = None,
    seen_call_ids: set[str] | None = None,
    active_call_ids: dict[str, deque[str]] | None = None,
    resolved_call_ids: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Converts one Cursor assistant content block into `(content_part, action_obj)`."""
    if not isinstance(block, Mapping):
        return ({"text": block}, None) if isinstance(block, str) and block.strip() else (None, None)
    btype = str(block.get("type") or "").strip().lower()
    if btype in ("thinking", "reasoning"):
        txt = block.get("thinking") if isinstance(block.get("thinking"), str) else block.get("text")
        if isinstance(txt, str) and txt:
            r_body: dict[str, Any] = {"text": txt}
            if sig := non_empty_str(block, "signature"):
                r_body["signature"] = sig
            return {"type": "reasoning", "reasoning": r_body}, None
        return None, None
    if btype == "redacted_thinking":
        sig = non_empty_str(block, "data") or non_empty_str(block, "signature")
        return {"type": "reasoning", "reasoning": {"signature": sig} if sig else {}}, None
    if btype == "text":
        txt = block.get("text")
        return ({"text": txt}, None) if isinstance(txt, str) and txt else (None, None)
    if btype in MEDIA_BLOCK_TYPES:
        return extract_cursor_media_part(block), None
    if btype not in ("tool_use", "tool_call"):
        return None, None
    func_raw = block.get("function")
    func_map = func_raw if isinstance(func_raw, Mapping) else None
    call_id = _assign_cursor_call_id(
        block, next_call_id, unpaired_call_ids, seen_call_ids, active_call_ids, resolved_call_ids
    )
    name = (
        non_empty_str(block, "name")
        or (non_empty_str(func_map, "name") if func_map is not None else None)
        or "tool"
    )
    args_val = block.get("input") if block.get("input") is not None else block.get("arguments")
    if args_val is None and func_map is not None:
        args_val = func_map.get("arguments")
    args = parse_cursor_args(args_val)
    canon = canonicalize_fn(name, args, cwd=cwd) if cwd else canonicalize_fn(name, args)
    act_obj: dict[str, Any] = {
        "action_id": call_id,
        "type": "tool",
        "name": name,
        "arguments": args,
    }
    if timestamp:
        act_obj["start_time"] = timestamp
    if canon is not None:
        act_obj["canonical"] = canon
        for vkey in canon:
            if vkey not in ("type", "mcp", "reason", "extensions"):
                action_canonical_types[call_id] = vkey
                break
    return {"type": "action", "action_id": call_id}, act_obj

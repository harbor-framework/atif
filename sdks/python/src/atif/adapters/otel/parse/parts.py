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

"""OTel GenAI content-part normalization to ATIF parts, media, and tool calls."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common.normalize import parse_optional_bool

from .reasoning import (
    build_media_content_part,
    data_uri_mime,
    looks_like_base64_media,
    sniff_base64_mime,
)
from .salvage import decode_payload, parse_json_strict_safe, sanitize_json_value

_ROLE_MAP: dict[str, str] = {
    "system": "system",
    "developer": "system",
    "user": "user",
    "human": "user",
    "assistant": "assistant",
    "model": "assistant",
    "ai": "assistant",
    "agent": "assistant",
    "bot": "assistant",
    "tool": "tool",
    "function": "tool",
    "ipython": "tool",
}

_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_REASONING_PART_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
_TOOL_CALL_PART_TYPES = frozenset({"tool_call", "function_call", "tool_use"})
_TOOL_RESP_PART_TYPES = frozenset({"tool_call_response", "tool_result", "function_response"})
_MEDIA_PART_TYPES = frozenset(
    {
        "blob",
        "uri",
        "file",
        "image",
        "image_url",
        "input_image",
        "audio",
        "input_audio",
        "video",
        "document",
    }
)
_DEFAULT_MEDIA_MIME_BY_TYPE: Mapping[str, str] = {
    "image": "image/png",
    "image_url": "image/png",
    "input_image": "image/png",
    "audio": "audio/mpeg",
    "input_audio": "audio/mpeg",
    "video": "video/mp4",
}
RECOGNIZED_PART_TYPES = (
    _TEXT_PART_TYPES
    | _REASONING_PART_TYPES
    | _TOOL_CALL_PART_TYPES
    | _TOOL_RESP_PART_TYPES
    | _MEDIA_PART_TYPES
)
RECOGNIZED_UNTYPED_PART_KEYS = frozenset(
    {
        "text",
        "content",
        "thought",
        "thought_signature",
        "inline_data",
        "file_data",
        "function_call",
        "function_response",
        "function",
    }
)


def is_content_part_list(items: list[Any]) -> bool:
    """Returns True when `items` is a non-empty list of recognized OTel/ADK content-part dicts."""
    if not items:
        return False
    for x in items:
        if not isinstance(x, Mapping) or not x or not all(isinstance(k, str) for k in x):
            return False
        ptype = x.get("type")
        if isinstance(ptype, str):
            if ptype.lower().replace("-", "_") not in RECOGNIZED_PART_TYPES:
                return False
        elif "type" in x or not set(x).issubset(RECOGNIZED_UNTYPED_PART_KEYS):
            return False
    return True


def normalize_role(raw: Any, default: str = "user") -> str:
    """Normalizes OTel/ADK/OpenAI/LangChain role strings to canonical roles."""
    s = str(raw or "").strip().lower()
    return _ROLE_MAP.get(s, s or default)


def parse_tool_args(raw_args: Any) -> dict[str, Any]:
    """Parses raw string or mapping tool arguments into a `dict`."""
    if isinstance(raw_args, Mapping):
        return sanitize_json_value(dict(raw_args))
    if isinstance(raw_args, str):
        parsed = parse_json_strict_safe(raw_args)
        if isinstance(parsed, Mapping):
            return sanitize_json_value(dict(parsed))
        dec = decode_payload(raw_args)
        if dec is not None and isinstance(dec.value, Mapping):
            return sanitize_json_value(dict(dec.value))
        return {"raw": sanitize_json_value(raw_args)} if raw_args else {}
    return {}


def append_text_or_b64(content_parts: list[dict[str, Any]], text: str) -> None:
    """Appends `text` as a text part or sniffed base64 media part."""
    if not text:
        return
    clean_text = sanitize_json_value(text)
    if looks_like_base64_media(clean_text):
        content_parts.append(
            build_media_content_part(sniff_base64_mime(clean_text), data=clean_text)
        )
    else:
        content_parts.append({"text": clean_text})


def _extract_media_part(part: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_inner = part.get("inline_data") or part.get("file_data")
    inner: Mapping[str, Any] = raw_inner if isinstance(raw_inner, Mapping) else part
    data_raw = inner.get("content") if inner.get("content") is not None else inner.get("data")
    data_str = str(data_raw).strip() if isinstance(data_raw, str) and data_raw.strip() else None

    uri_raw = inner.get("uri") or inner.get("file_uri") or inner.get("url")
    if not uri_raw and "image_url" in inner:
        iu = inner["image_url"]
        uri_raw = iu.get("url") if isinstance(iu, Mapping) else iu
    uri_str = str(uri_raw).strip() if isinstance(uri_raw, str) and uri_raw.strip() else None
    if data_str and data_str.lower().startswith("data:"):
        if not uri_str:
            uri_str = data_str
        data_str = None
    digest_raw = inner.get("digest") or part.get("digest")
    digest_str = (
        str(digest_raw).strip() if isinstance(digest_raw, str) and digest_raw.strip() else None
    )

    if not data_str and not uri_str and not digest_str:
        return None
    mime_raw = inner.get("mime_type") or inner.get("mimeType") or inner.get("media_type")
    mime_str = str(mime_raw).strip() if isinstance(mime_raw, str) and mime_raw.strip() else ""
    if not mime_str:
        inferred_uri_mime = data_uri_mime(uri_str) if uri_str else None
        inferred_b64_mime = (
            sniff_base64_mime(data_str)
            if data_str and sniff_base64_mime(data_str) != "application/octet-stream"
            else None
        )
        if not inferred_uri_mime and not inferred_b64_mime:
            ptype = str(part.get("type") or "").lower().replace("-", "_")
            if not ptype and "image_url" in part:
                ptype = "image_url"
            mime_str = _DEFAULT_MEDIA_MIME_BY_TYPE.get(ptype, "")
    return build_media_content_part(mime_str, data=data_str, uri=uri_str, digest=digest_str)


def _is_err_flag(obj: Mapping[str, Any]) -> bool:
    for key in ("is_error", "errored"):
        if key in obj and obj[key] is not None:
            parsed = parse_optional_bool(obj[key])
            return parsed if parsed is not None else bool(obj[key])
    return False


def _reasoning_part(
    text: str, part: Mapping[str, Any], nested: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    r_obj: dict[str, Any] = {"text": text}
    sig = (
        part.get("signature")
        or part.get("thought_signature")
        or (nested.get("signature") if nested is not None else None)
    )
    if sig:
        r_obj["signature"] = str(sig)
    return {"type": "reasoning", "reasoning": r_obj}


def append_tool_call(tool_calls: list[dict[str, Any]], obj: Mapping[str, Any]) -> None:
    """Appends one normalized tool call dict extracted from an OTel/ADK/OpenAI call part."""
    raw_fn = obj.get("function")
    fn: Mapping[str, Any] = raw_fn if isinstance(raw_fn, Mapping) else obj
    name = str(obj.get("name") or obj.get("toolName") or fn.get("name") or "").strip()
    if not name:
        return
    raw_args = obj.get("arguments")
    if raw_args is None and "args" in obj:
        raw_args = obj.get("args")
    if raw_args is None and "input" in obj:
        raw_args = obj.get("input")
    if raw_args is None and fn is not obj:
        raw_args = fn.get("arguments")
    tool_calls.append(
        {
            "id": str(
                obj.get("id")
                or obj.get("call_id")
                or obj.get("tool_call_id")
                or obj.get("toolCallId")
                or ""
            ).strip(),
            "name": name,
            "arguments": parse_tool_args(raw_args),
        }
    )


def _handle_typed_part(
    ptype: str,
    part: Mapping[str, Any],
    content_parts: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    tool_responses: list[dict[str, Any]],
) -> bool:
    if ptype in _TEXT_PART_TYPES:
        txt = part.get("content") if part.get("content") is not None else part.get("text")
        if txt is not None and str(txt) != "":
            if part.get("thought") is True:
                content_parts.append(_reasoning_part(str(txt), part))
            else:
                append_text_or_b64(content_parts, str(txt))
        return True
    if ptype in _REASONING_PART_TYPES:
        raw_nested = part.get("reasoning")
        nested: Mapping[str, Any] | None = raw_nested if isinstance(raw_nested, Mapping) else None
        rtxt = (
            part.get("content")
            or part.get("thinking")
            or part.get("text")
            or (nested.get("text") if nested is not None else None)
            or (raw_nested if isinstance(raw_nested, str) else "")
            or ""
        )
        content_parts.append(_reasoning_part(str(rtxt), part, nested))
        return True
    if ptype in _TOOL_CALL_PART_TYPES:
        append_tool_call(tool_calls, part)
        return True
    if ptype in _TOOL_RESP_PART_TYPES:
        resp_val: Any = ""
        for rkey in ("response", "content", "result", "output"):
            if part.get(rkey) is not None:
                resp_val = part[rkey]
                break
        tool_responses.append(
            {
                "id": str(
                    part.get("id")
                    or part.get("tool_call_id")
                    or part.get("tool_use_id")
                    or part.get("toolCallId")
                    or ""
                ).strip(),
                "name": str(part.get("name") or part.get("toolName") or "").strip(),
                "response": sanitize_json_value(resp_val),
                "errored": _is_err_flag(part),
            }
        )
        return True
    if ptype in _MEDIA_PART_TYPES:
        media = _extract_media_part(part)
        content_parts.append(
            media if media is not None else {"data": sanitize_json_value(dict(part))}
        )
        return True
    return False


def _handle_part_dict(
    part: Mapping[str, Any],
    content_parts: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    tool_responses: list[dict[str, Any]],
) -> None:
    ptype = str(part.get("type") or "").lower().replace("-", "_")
    if _handle_typed_part(ptype, part, content_parts, tool_calls, tool_responses):
        return
    if isinstance(part.get("function_call"), Mapping):
        append_tool_call(tool_calls, part["function_call"])
        return
    if isinstance(part.get("function_response"), Mapping):
        fr = part["function_response"]
        tool_responses.append(
            {
                "id": str(fr.get("id") or fr.get("toolCallId") or "").strip(),
                "name": str(fr.get("name") or fr.get("toolName") or "").strip(),
                "response": fr.get("response") if fr.get("response") is not None else "",
                "errored": _is_err_flag(fr),
            }
        )
        return
    if isinstance(part.get("function"), Mapping):
        append_tool_call(tool_calls, part)
        return
    if isinstance(part.get("inline_data"), Mapping) or isinstance(part.get("file_data"), Mapping):
        media = _extract_media_part(part)
        if media is not None:
            content_parts.append(media)
            return
    if "content" in part or "text" in part:
        txt = part.get("content") if part.get("content") is not None else part.get("text")
        if txt is not None and str(txt) != "":
            if part.get("thought") is True:
                content_parts.append(_reasoning_part(str(txt), part))
            else:
                append_text_or_b64(content_parts, str(txt))
        return
    meaningful = {k: v for k, v in part.items() if v is not None and k != "thought_signature"}
    if any(k != "type" for k in meaningful):
        content_parts.append({"data": sanitize_json_value(meaningful)})


def _coerce_parts_sequence(raw_parts: Any, content_parts: list[dict[str, Any]]) -> list[Any] | None:
    if isinstance(raw_parts, str):
        parsed = parse_json_strict_safe(raw_parts)
        if isinstance(parsed, list):
            return parsed
        if raw_parts:
            append_text_or_b64(content_parts, raw_parts)
        return None
    if isinstance(raw_parts, list):
        return raw_parts
    if isinstance(raw_parts, Mapping):
        return [raw_parts]
    return None


def parse_parts_with_thought_flag(
    raw_parts: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Parses OTel parts and reports whether part 0 explicitly carried `thought: false`."""
    content_parts: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_responses: list[dict[str, Any]] = []
    part0_explicit_non_thought = False

    parts_seq = _coerce_parts_sequence(raw_parts, content_parts)
    if parts_seq is None:
        return content_parts, tool_calls, tool_responses, part0_explicit_non_thought

    for part in parts_seq:
        was_empty = not content_parts and not tool_calls and not tool_responses
        if isinstance(part, str):
            if part:
                append_text_or_b64(content_parts, part)
        elif isinstance(part, Mapping):
            _handle_part_dict(part, content_parts, tool_calls, tool_responses)
            if (
                was_empty
                and (content_parts or tool_calls or tool_responses)
                and part.get("thought") is False
            ):
                part0_explicit_non_thought = True
    return content_parts, tool_calls, tool_responses, part0_explicit_non_thought

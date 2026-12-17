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

"""Message-level normalization (role mapping, ADK LlmRequest, and implicit reasoning)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common.normalize import parse_optional_bool

from .parts import (
    append_text_or_b64,
    append_tool_call,
    normalize_role,
    parse_parts_with_thought_flag,
)
from .reasoning import promote_implicit_reasoning
from .salvage import decode_payload, is_empty_json_literal, sanitize_json_value


def parts_to_tool_response(
    parts: Sequence[Mapping[str, Any]],
    raw_fallback: Any = "",
) -> Any:
    """Converts parsed content parts of a `role='tool'` message into a response payload."""
    if not parts:
        return raw_fallback
    if all(len(p) == 1 and isinstance(p.get("text"), str) for p in parts):
        return "\n".join(str(p["text"]) for p in parts)
    return list(parts)


def _append_tool_response_from_msg(
    msg: Mapping[str, Any],
    resp: Any,
    tool_responses: list[dict[str, Any]],
) -> None:
    raw_err = msg.get("is_error") if msg.get("is_error") is not None else msg.get("errored")
    parsed_err = parse_optional_bool(raw_err)
    tool_responses.append(
        {
            "id": str(msg.get("tool_call_id") or msg.get("id") or "").strip(),
            "name": str(msg.get("name") or "").strip(),
            "response": sanitize_json_value(resp),
            "errored": parsed_err if parsed_err is not None else bool(raw_err),
        }
    )


def _has_tool_meta(msg: Mapping[str, Any]) -> bool:
    return bool(msg.get("tool_call_id") or msg.get("id") or msg.get("name"))


def _extract_msg_content(
    msg: Mapping[str, Any],
    role: str,
    parts: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    tool_responses: list[dict[str, Any]],
) -> bool:
    if "parts" in msg and msg["parts"] is not None:
        p, tc, tr_list, non_thought = parse_parts_with_thought_flag(msg["parts"])
        if role == "tool" and not tr_list and (p or _has_tool_meta(msg)):
            _append_tool_response_from_msg(msg, parts_to_tool_response(p, ""), tool_responses)
        else:
            parts.extend(p)
        tool_calls.extend(tc)
        tool_responses.extend(tr_list)
        return non_thought
    if "content" not in msg or msg["content"] is None:
        if any(k in msg for k in ("type", "text", "function_call", "function_response")):
            p, tc, tr_list, non_thought = parse_parts_with_thought_flag([msg])
            if role == "tool" and not tr_list and (p or _has_tool_meta(msg)):
                _append_tool_response_from_msg(msg, parts_to_tool_response(p, ""), tool_responses)
            else:
                parts.extend(p)
            tool_calls.extend(tc)
            tool_responses.extend(tr_list)
            return non_thought
        return False
    raw_c = msg["content"]
    if isinstance(raw_c, list):
        p, tc, tr_list, non_thought = parse_parts_with_thought_flag(raw_c)
        if role == "tool" and not tr_list and (p or _has_tool_meta(msg)):
            _append_tool_response_from_msg(msg, parts_to_tool_response(p, ""), tool_responses)
        else:
            parts.extend(p)
        tool_calls.extend(tc)
        tool_responses.extend(tr_list)
        return non_thought
    if role == "tool":
        resp: Any = dict(raw_c) if isinstance(raw_c, Mapping) else str(raw_c)
        _append_tool_response_from_msg(msg, resp, tool_responses)
        return False
    if isinstance(raw_c, Mapping):
        if isinstance(raw_c.get("parts"), list):
            p, tc, tr_list, non_thought = parse_parts_with_thought_flag(raw_c["parts"])
            parts.extend(p)
            tool_calls.extend(tc)
            tool_responses.extend(tr_list)
            return non_thought
        parts.append({"data": sanitize_json_value(dict(raw_c))})
    elif str(raw_c):
        append_text_or_b64(parts, str(raw_c))
    return False


def normalize_genai_message(
    msg: Any,
    *,
    default_role: str = "user",
    implicit_reasoning: bool = True,
) -> dict[str, Any] | None:
    """Normalizes a single GenAI / OpenInference / ADK / OpenAI message dict.

    Returns:
        A normalized message dictionary, or None when `msg` is neither a string nor a mapping.
    """
    if isinstance(msg, str):
        dec = decode_payload(msg)
        if dec is not None and isinstance(dec.value, Mapping):
            msg = dec.value
        else:
            out_s: dict[str, Any] = {
                "role": normalize_role(default_role),
                "parts": [],
                "tool_calls": [],
                "tool_responses": [],
                "tool_response": None,
                "finish_reason": None,
            }
            append_text_or_b64(out_s["parts"], msg)
            if not out_s["parts"]:
                return None
            if implicit_reasoning:
                promote_implicit_reasoning(out_s)
            return out_s
    if not isinstance(msg, Mapping):
        return None
    raw_nested_msg = msg.get("message")
    if isinstance(raw_nested_msg, str):
        dec_nested = decode_payload(raw_nested_msg)
        if dec_nested is not None and isinstance(dec_nested.value, Mapping):
            raw_nested_msg = dec_nested.value
    if isinstance(raw_nested_msg, Mapping) and "content" not in msg and "parts" not in msg:
        nested = normalize_genai_message(
            raw_nested_msg, default_role=default_role, implicit_reasoning=implicit_reasoning
        )
        if nested is not None and msg.get("finish_reason") and not nested.get("finish_reason"):
            nested["finish_reason"] = msg["finish_reason"]
        return nested

    raw_content = msg.get("content")
    inferred_role = msg.get("role") or (
        raw_content.get("role") if isinstance(raw_content, Mapping) else None
    )
    role = normalize_role(inferred_role, default=default_role)
    parts: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_responses: list[dict[str, Any]] = []
    part0_non_thought = _extract_msg_content(msg, role, parts, tool_calls, tool_responses)

    raw_tool_calls = msg.get("tool_calls")
    for tc in raw_tool_calls if isinstance(raw_tool_calls, list) else ():
        if isinstance(tc, Mapping):
            append_tool_call(tool_calls, tc)

    finish_reason = msg.get("finish_reason")
    if (
        not parts
        and not tool_calls
        and not tool_responses
        and not finish_reason
        and inferred_role is None
    ):
        return None
    result: dict[str, Any] = {
        "role": role,
        "parts": parts,
        "tool_calls": tool_calls,
        "tool_responses": tool_responses,
        "tool_response": tool_responses[0] if tool_responses else None,
        "finish_reason": finish_reason,
    }
    if implicit_reasoning:
        promote_implicit_reasoning(result, part0_explicit_non_thought=part0_non_thought)
    return result


def extract_system_text(val: Any) -> str | None:
    """Extracts plain text from any system-instructions encoding."""
    result: str | None = None
    if isinstance(val, str):
        stripped = val.strip()
        if not is_empty_json_literal(stripped):
            dec = decode_payload(stripped)
            if dec is None:
                result = stripped or None
            elif isinstance(dec.value, str):
                ds = dec.value.strip()
                result = None if is_empty_json_literal(ds) else ds
            else:
                result = extract_system_text(dec.value)
    elif isinstance(val, list):
        chunks = [t for item in val if (t := extract_system_text(item))]
        result = "\n\n".join(chunks).strip() or None
    elif isinstance(val, Mapping):
        inner = (
            val["parts"]
            if "parts" in val
            else (val.get("content") if val.get("content") is not None else val.get("text"))
        )
        result = extract_system_text(inner)
    return result


def normalize_message_list(
    raw_msgs: Any,
    *,
    default_role: str = "user",
    implicit_reasoning: bool = True,
) -> list[dict[str, Any]]:
    """Normalizes a list, ADK LlmRequest, `{messages}` wrapper, or JSON string into messages."""
    if isinstance(raw_msgs, str):
        dec = decode_payload(raw_msgs)
        if dec is None:
            return []
        raw_msgs = dec.value
    if isinstance(raw_msgs, Mapping):
        if "contents" in raw_msgs:
            out: list[dict[str, Any]] = []
            cfg = raw_msgs.get("config")
            if isinstance(cfg, Mapping):
                si = extract_system_text(cfg.get("system_instruction"))
                if si:
                    out.append(
                        {
                            "role": "system",
                            "parts": [{"text": si}],
                            "tool_calls": [],
                            "tool_responses": [],
                            "tool_response": None,
                            "finish_reason": None,
                        }
                    )
            out.extend(
                normalize_message_list(
                    raw_msgs["contents"], default_role="user", implicit_reasoning=implicit_reasoning
                )
            )
            return out
        if isinstance(raw_msgs.get("messages"), list):
            return normalize_message_list(
                raw_msgs["messages"],
                default_role=default_role,
                implicit_reasoning=implicit_reasoning,
            )
        if isinstance(raw_msgs.get("choices"), list):
            out = []
            for ch in raw_msgs["choices"]:
                norm = normalize_genai_message(
                    ch, default_role=default_role, implicit_reasoning=implicit_reasoning
                )
                if norm is not None and (
                    norm["parts"] or norm["tool_calls"] or norm["tool_responses"]
                ):
                    out.append(norm)
            return out
        single = normalize_genai_message(
            raw_msgs, default_role=default_role, implicit_reasoning=implicit_reasoning
        )
        return (
            [single]
            if single is not None
            and (single["parts"] or single["tool_calls"] or single["tool_responses"])
            else []
        )
    if isinstance(raw_msgs, str):
        single = normalize_genai_message(
            raw_msgs, default_role=default_role, implicit_reasoning=implicit_reasoning
        )
        return (
            [single]
            if single is not None
            and (single["parts"] or single["tool_calls"] or single["tool_responses"])
            else []
        )
    if not isinstance(raw_msgs, list):
        return []
    out = []
    for item in raw_msgs:
        norm = normalize_genai_message(
            item, default_role=default_role, implicit_reasoning=implicit_reasoning
        )
        if norm is not None and (norm["parts"] or norm["tool_calls"] or norm["tool_responses"]):
            out.append(norm)
    return out

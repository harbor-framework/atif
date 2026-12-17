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

"""LLM message extraction, flavor/indexed parsing, content refs, and span/log merging."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .flavors import (
    extract_indexed_messages,
    extract_vercel_ai_input,
    extract_vercel_ai_output,
)
from .msg_norm import extract_system_text, normalize_genai_message, normalize_message_list
from .pydantic_ai import extract_pydantic_ai_messages
from .reasoning import allows_implicit_adk_reasoning
from .salvage import (
    attr_get,
    attr_str,
    decode_payload,
    is_empty_json_literal,
    parse_json_strict_safe,
    sanitize_json_value,
)
from .span_model import OtelSpan, ParsedOtelLogRecord

REF_ATTR_PAIRS: tuple[tuple[str, str], ...] = (
    ("gen_ai.input.messages_ref", "gen_ai.input.messages"),
    ("gen_ai.output.messages_ref", "gen_ai.output.messages"),
    ("gen_ai.system_instructions_ref", "gen_ai.system_instructions"),
    ("gen_ai.tool.definitions_ref", "gen_ai.tool.definitions"),
)
DETAILS_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    "gen_ai.tool.definitions",
    "gen_ai.input.messages_ref",
    "gen_ai.output.messages_ref",
    "gen_ai.system_instructions_ref",
    "gen_ai.tool.definitions_ref",
)
SYSTEM_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.system_instructions",
    "gen_ai.system.instructions",
    "system_instruction",
    "system.instructions",
    "ai.prompt.system",
)
INPUT_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.input.messages",
    "gen_ai.prompt",
    "gen_ai.content.prompt",
    "gcp.vertex.agent.user_prompt",
    "user.prompt",
)
FALLBACK_INPUT_KEYS: tuple[str, ...] = ("input.value", "traceloop.entity.input")
OUTPUT_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.output.messages",
    "gen_ai.completion",
    "gen_ai.content.completion",
)
FALLBACK_OUTPUT_KEYS: tuple[str, ...] = ("output.value", "traceloop.entity.output")


def extract_details_payload(obj: Any) -> dict[str, Any]:
    """Extracts GenAI fields from `gen_ai.client.inference.operation.details` payloads."""
    if isinstance(obj, str):
        parsed = parse_json_strict_safe(obj)
        if isinstance(parsed, Mapping):
            return sanitize_json_value(dict(parsed))
        dec = decode_payload(obj)
        return (
            sanitize_json_value(dict(dec.value))
            if (dec is not None and isinstance(dec.value, Mapping))
            else {}
        )
    if not isinstance(obj, Mapping):
        return {}
    return sanitize_json_value(dict(obj))


def _absorb_attrs(merged: dict[str, Any], src: Mapping[str, Any], *, prefer: bool) -> None:
    for k, v in src.items():
        if v is None:
            continue
        if prefer or k not in merged or merged[k] in (None, "", []):
            merged[k] = v


def _merge_event_into(merged: dict[str, Any], ev: Mapping[str, Any]) -> None:
    ev_name = str(ev.get("name") or "")
    raw_ev_attrs = ev.get("attributes")
    ev_attrs: Mapping[str, Any] = raw_ev_attrs if isinstance(raw_ev_attrs, Mapping) else {}
    if ev_name == "gen_ai.client.inference.operation.details":
        _absorb_attrs(merged, ev_attrs, prefer=True)
        body_raw = ev_attrs.get("gen_ai.event.content")
        if body_raw is not None:
            _absorb_attrs(merged, extract_details_payload(body_raw), prefer=True)
    elif ev_name in ("gen_ai.user.message", "gen_ai.system.message"):
        role = "system" if "system" in ev_name else "user"
        raw_c = (
            ev_attrs.get("content")
            if "content" in ev_attrs
            else ev_attrs.get("gen_ai.event.content")
        )
        merged.setdefault("_event_inputs", []).append(
            {"role": role, "content": raw_c if raw_c is not None else ev_attrs}
        )
    elif ev_name in ("gen_ai.assistant.message", "gen_ai.choice"):
        raw_msg = ev_attrs.get("message")
        if isinstance(raw_msg, str):
            dec_msg = decode_payload(raw_msg)
            if dec_msg is not None and isinstance(dec_msg.value, Mapping):
                raw_msg = dec_msg.value
        msg_payload: dict[str, Any] = (
            dict(raw_msg) if isinstance(raw_msg, Mapping) else dict(ev_attrs)
        )
        msg_payload.setdefault("role", "assistant")
        if "finish_reason" in ev_attrs and "finish_reason" not in msg_payload:
            msg_payload["finish_reason"] = ev_attrs["finish_reason"]
        merged.setdefault("_event_outputs", []).append(msg_payload)
    elif ev_name == "gen_ai.tool.message":
        merged.setdefault("_event_inputs", []).append(
            {
                "role": "tool",
                "id": ev_attrs.get("id") or ev_attrs.get("tool_call_id") or "",
                "name": ev_attrs.get("name") or "",
                "content": ev_attrs["content"] if ev_attrs.get("content") is not None else "",
            }
        )


def _merge_log_into(merged: dict[str, Any], rec: ParsedOtelLogRecord) -> None:
    body_map = extract_details_payload(rec.body)
    ev_name = (
        rec.event_name
        or attr_str(rec.attrs, ("event.name", "gcp.label.event.name", "gen_ai.event.name"))
        or ""
    )
    if ev_name == "gen_ai.client.inference.operation.details" or any(
        attr_get(body_map, k) is not None or attr_get(rec.attrs, k) is not None
        for k in DETAILS_ATTR_KEYS
    ):
        _absorb_attrs(merged, rec.attrs, prefer=True)
        _absorb_attrs(merged, body_map, prefer=True)
    elif ev_name in ("gen_ai.user.message", "gen_ai.system.message"):
        role = "system" if "system" in ev_name else "user"
        body_nonempty = (
            rec.body
            if rec.body is not None
            and rec.body != {}
            and not (isinstance(rec.body, str) and is_empty_json_literal(rec.body))
            else None
        )
        content_val = (
            body_map.get("content")
            if "content" in body_map
            else (body_nonempty if body_nonempty is not None else rec.attrs.get("content"))
        )
        merged.setdefault("_event_inputs", []).append({"role": role, "content": content_val})
    elif ev_name in ("gen_ai.assistant.message", "gen_ai.choice"):
        raw_msg = body_map or rec.attrs
        nested_msg = raw_msg.get("message")
        if isinstance(nested_msg, str):
            dec_nested = decode_payload(nested_msg)
            if dec_nested is not None and isinstance(dec_nested.value, Mapping):
                nested_msg = dec_nested.value
        src_msg: dict[str, Any] = (
            dict(nested_msg) if isinstance(nested_msg, Mapping) else dict(raw_msg)
        )
        src_msg.setdefault("role", "assistant")
        if "finish_reason" in raw_msg and "finish_reason" not in src_msg:
            src_msg["finish_reason"] = raw_msg["finish_reason"]
        elif "finish_reason" in rec.attrs and "finish_reason" not in src_msg:
            src_msg["finish_reason"] = rec.attrs["finish_reason"]
        merged.setdefault("_event_outputs", []).append(src_msg)
    elif ev_name == "gen_ai.tool.message":
        src_tool = body_map or rec.attrs
        merged.setdefault("_event_inputs", []).append(
            {
                "role": "tool",
                "tool_call_id": src_tool.get("id") or src_tool.get("tool_call_id") or "",
                "name": src_tool.get("name") or "",
                "content": src_tool["content"] if src_tool.get("content") is not None else "",
            }
        )


def merge_span_details(sp: OtelSpan) -> dict[str, Any]:
    """Merges span attributes, span events, and correlated log records for one span."""
    merged: dict[str, Any] = dict(sp.attrs)
    for ev in sp.events:
        _merge_event_into(merged, ev)
    for rec in sp.logs:
        _merge_log_into(merged, rec)
    return merged


def extract_content_refs(eff_attrs: Mapping[str, Any]) -> dict[str, str]:
    """Extracts external completion-upload refs whose inline payload is absent or truncated."""
    refs: dict[str, str] = {}
    for ref_key, base_key in REF_ATTR_PAIRS:
        uri = attr_str(eff_attrs, (ref_key,))
        if not uri:
            continue
        dec = decode_payload(attr_get(eff_attrs, base_key))
        if dec is None or dec.truncated:
            refs[base_key] = uri
    return refs


def _extract_system_parts(eff_attrs: Mapping[str, Any]) -> list[dict[str, Any]]:
    for key in SYSTEM_ATTR_KEYS:
        val = attr_get(eff_attrs, key)
        if val is None:
            continue
        txt = extract_system_text(val)
        if txt:
            return [{"text": txt}]
    return []


def _decode_msgs(val: Any, role: str, imp: bool) -> list[dict[str, Any]]:
    dec = decode_payload(val)
    return (
        normalize_message_list(dec.value, default_role=role, implicit_reasoning=imp) if dec else []
    )


def _extract_fallback_input(eff_attrs: Mapping[str, Any], imp: bool) -> list[dict[str, Any]]:
    if (
        pyd_in := extract_pydantic_ai_messages(
            (eff_attrs,), direction="input", implicit_reasoning=imp
        )
    ) is not None:
        return pyd_in[0]
    for key in FALLBACK_INPUT_KEYS:
        val = attr_get(eff_attrs, key)
        if val is None:
            continue
        if (dec := decode_payload(val)) is not None:
            if msgs := normalize_message_list(
                dec.value, default_role="user", implicit_reasoning=imp
            ):
                return msgs
        elif str(val).strip() and not is_empty_json_literal(str(val)):
            return [
                {
                    "role": "user",
                    "parts": [{"text": str(val)}],
                    "tool_calls": [],
                    "tool_responses": [],
                    "tool_response": None,
                    "finish_reason": None,
                }
            ]
    return []


def _extract_input_messages(eff_attrs: Mapping[str, Any], imp: bool) -> list[dict[str, Any]]:
    for key in INPUT_ATTR_KEYS:
        if msgs := _decode_msgs(attr_get(eff_attrs, key), "user", imp):
            return msgs
    indexed = extract_indexed_messages(
        (eff_attrs,),
        openinference_prefix="llm.input_messages",
        openllmetry_prefix="gen_ai.prompt",
        default_role="user",
        implicit_reasoning=imp,
    )
    if indexed is not None:
        return indexed[0]
    if (vercel := extract_vercel_ai_input((eff_attrs,), implicit_reasoning=imp)) is not None:
        return vercel[0]
    if msgs := _decode_msgs(attr_get(eff_attrs, "gcp.vertex.agent.llm_request"), "user", imp):
        return msgs
    if (ev_in := eff_attrs.get("_event_inputs")) and (
        msgs := normalize_message_list(ev_in, default_role="user", implicit_reasoning=imp)
    ):
        return msgs
    return _extract_fallback_input(eff_attrs, imp)


def _extract_fallback_output(eff_attrs: Mapping[str, Any], imp: bool) -> list[dict[str, Any]]:
    if (
        pyd_out := extract_pydantic_ai_messages(
            (eff_attrs,), direction="output", implicit_reasoning=imp
        )
    ) is not None:
        return pyd_out[0]
    for key in FALLBACK_OUTPUT_KEYS:
        val = attr_get(eff_attrs, key)
        if val is None:
            continue
        if (dec := decode_payload(val)) is not None:
            if msgs := normalize_message_list(
                dec.value, default_role="assistant", implicit_reasoning=imp
            ):
                return msgs
        elif str(val).strip() and not is_empty_json_literal(str(val)):
            norm = normalize_genai_message(
                {"role": "assistant", "content": str(val)}, implicit_reasoning=imp
            )
            if norm is not None:
                return [norm]
    return []


def _extract_output_messages(eff_attrs: Mapping[str, Any], imp: bool) -> list[dict[str, Any]]:
    for key in OUTPUT_ATTR_KEYS:
        if msgs := _decode_msgs(attr_get(eff_attrs, key), "assistant", imp):
            return msgs
    if (vercel := extract_vercel_ai_output((eff_attrs,))) is not None:
        return vercel[0]
    indexed = extract_indexed_messages(
        (eff_attrs,),
        openinference_prefix="llm.output_messages",
        openllmetry_prefix="gen_ai.completion",
        default_role="assistant",
        implicit_reasoning=imp,
    )
    if indexed is not None:
        return indexed[0]
    if msgs := _decode_msgs(attr_get(eff_attrs, "gcp.vertex.agent.llm_response"), "assistant", imp):
        return msgs
    if (ev_out := eff_attrs.get("_event_outputs")) and (
        msgs := normalize_message_list(ev_out, default_role="assistant", implicit_reasoning=imp)
    ):
        return msgs
    return _extract_fallback_output(eff_attrs, imp)


def extract_llm_messages(
    eff_attrs: Mapping[str, Any],
    scope_name: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Returns `(system_parts, input_messages, output_messages)` for an LLM span."""
    imp = allows_implicit_adk_reasoning(eff_attrs, scope_name=scope_name)
    return (
        _extract_system_parts(eff_attrs),
        _extract_input_messages(eff_attrs, imp),
        _extract_output_messages(eff_attrs, imp),
    )


def message_fingerprint(msg: Mapping[str, Any]) -> str:
    """Computes a stable content fingerprint for cumulative conversation deduplication."""
    stable = {
        "role": msg.get("role"),
        "parts": msg.get("parts"),
        "tool_calls": msg.get("tool_calls"),
        "tool_responses": msg.get("tool_responses")
        or ([msg["tool_response"]] if msg.get("tool_response") else []),
    }
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, ensure_ascii=False, default=str).encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()

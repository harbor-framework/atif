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

"""Tool argument/result extraction and synthetic delegation action helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import ns_to_rfc3339

from ..parse.messages import merge_span_details
from ..parse.metadata import extract_span_error_info
from ..parse.parts import parse_tool_args
from ..parse.reasoning import (
    MAX_INLINE_MEDIA_CHARS,
    OTEL_EXT_NS,
    build_media_content_part,
    data_uri_mime,
    looks_like_base64_media,
    sniff_base64_mime,
)
from ..parse.salvage import (
    attr_get,
    decode_payload,
    is_empty_json_literal,
    sanitize_json_value,
    unwrap_tool_envelope,
    value_to_plain_text,
)
from ..parse.span_model import OtelSpan

TOOL_ARG_KEYS: tuple[str, ...] = (
    "gen_ai.tool.call.arguments",
    "gcp.vertex.agent.tool_call_args",
    "tool.parameters",
    "tool.arguments",
    "ai.toolCall.args",
    "traceloop.entity.input",
    "gen_ai.input.messages",
    "input.value",
)
TOOL_RESULT_KEYS: tuple[str, ...] = (
    "gen_ai.tool.call.result",
    "gcp.vertex.agent.tool_response",
    "tool.output",
    "ai.toolCall.result",
    "traceloop.entity.output",
    "gen_ai.output.messages",
    "output.value",
)


def tool_span_arguments(sp: OtelSpan, eff_attrs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Extracts parsed tool arguments from `eff_attrs` or `sp.attrs` across all OTel flavors."""
    attrs = eff_attrs if eff_attrs is not None else sp.attrs
    for key in TOOL_ARG_KEYS:
        raw = attr_get(attrs, key)
        if raw is not None:
            parsed = parse_tool_args(raw)
            if parsed:
                return parsed
    return {}


def tool_span_result(
    sp: OtelSpan,
    nested: Sequence[OtelSpan] = (),
    eff_attrs: Mapping[str, Any] | None = None,
) -> Any:
    """Extracts the first non-empty tool result across `sp` and any nested wrapper tool spans."""
    maps: list[Mapping[str, Any]] = [eff_attrs if eff_attrs is not None else sp.attrs]
    maps.extend(merge_span_details(n) if (n.events or n.logs) else n.attrs for n in nested)
    empty_fallback: Any = None
    for amap in maps:
        for key in TOOL_RESULT_KEYS:
            raw = attr_get(amap, key)
            if raw is None:
                continue
            if isinstance(raw, (Mapping, list)):
                if raw:
                    return raw
                if empty_fallback is None:
                    empty_fallback = raw
                continue
            dec = decode_payload(raw)
            if dec is not None:
                return dec.value
            if isinstance(raw, str) and raw != "":
                if is_empty_json_literal(raw):
                    if empty_fallback is None:
                        empty_fallback = raw
                    continue
                return raw
    return empty_fallback


def _strip_inline_media_value(val: Any, depth: int = 0) -> Any:
    if depth > 16:
        return sanitize_json_value(val)
    if isinstance(val, str):
        clean_val = sanitize_json_value(val)
        if clean_val.lower().startswith("data:") and len(clean_val) > MAX_INLINE_MEDIA_CHARS:
            return build_media_content_part(data_uri_mime(clean_val) or "", uri=clean_val).get(
                "source", clean_val
            )
        if len(clean_val) > MAX_INLINE_MEDIA_CHARS and looks_like_base64_media(clean_val):
            return build_media_content_part(sniff_base64_mime(clean_val), data=clean_val).get(
                "source", clean_val
            )
        return clean_val
    if isinstance(val, Mapping):
        return sanitize_json_value(
            {k: _strip_inline_media_value(v, depth + 1) for k, v in val.items()}
        )
    if isinstance(val, list):
        return sanitize_json_value([_strip_inline_media_value(item, depth + 1) for item in val])
    return sanitize_json_value(val)


def _coerce_str_result_part(val: str) -> dict[str, Any]:
    clean_val = sanitize_json_value(val)
    if clean_val.lower().startswith("data:") and len(clean_val) > MAX_INLINE_MEDIA_CHARS:
        return build_media_content_part(data_uri_mime(clean_val) or "", uri=clean_val)
    if len(clean_val) > MAX_INLINE_MEDIA_CHARS and looks_like_base64_media(clean_val):
        return build_media_content_part(sniff_base64_mime(clean_val), data=clean_val)
    dec = decode_payload(clean_val)
    if dec is not None and isinstance(dec.value, Mapping):
        return {"data": _strip_inline_media_value(dec.value)}
    return {"text": clean_val}


def _coerce_tool_result_part(val: Any) -> dict[str, Any]:
    if isinstance(val, Mapping):
        if len(val) == 1 and ("result" in val or "output" in val):
            inner = val.get("result") if "result" in val else val.get("output")
            if isinstance(inner, Mapping):
                return {"data": _strip_inline_media_value(inner)}
            if isinstance(inner, str):
                return _coerce_str_result_part(inner)
            return {"text": value_to_plain_text(_strip_inline_media_value(inner))}
        return {"data": _strip_inline_media_value(val)}
    if isinstance(val, list):
        return {"data": {"items": _strip_inline_media_value(val)}}
    if isinstance(val, str):
        return _coerce_str_result_part(val)
    return {"text": str(val)}


def build_tool_output_parts(
    raw_result: Any,
    *,
    error_message: str | None = None,
) -> list[dict[str, Any]] | None:
    """Converts a raw tool result value into valid ATIF v2.0 `OutputContentPart` dicts."""
    if raw_result is not None:
        unwrapped = unwrap_tool_envelope(raw_result)
        val = unwrapped if unwrapped is not None else raw_result
        return [_coerce_tool_result_part(val)]
    if error_message:
        return [{"text": error_message}]
    return None


def subagent_delegation_action(
    *,
    action_id: str,
    child_trajectory_id: str,
    agent_name: str,
    child_span: OtelSpan,
) -> dict[str, Any]:
    """Builds a synthetic parent delegation action for an unwrapped child agent boundary."""
    act: dict[str, Any] = {
        "action_id": action_id,
        "type": "tool",
        "name": agent_name,
        "start_time": ns_to_rfc3339(child_span.start_ns),
        "end_time": ns_to_rfc3339(child_span.end_ns),
        "canonical": {
            "type": "subagent",
            "subagent": {"trajectory_id": child_trajectory_id, "agent_name": agent_name},
        },
        "extensions": {
            OTEL_EXT_NS: {"trace_id": child_span.trace_id, "span_id": child_span.span_id}
        },
    }
    err_info = extract_span_error_info(
        child_span, default_message="Subagent execution failed", default_category="subagent_error"
    )
    if err_info is not None:
        act["errored"] = True
        act["error"] = err_info
    return act

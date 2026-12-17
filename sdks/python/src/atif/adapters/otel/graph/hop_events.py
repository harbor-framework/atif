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

"""Event/log message extraction and finish-reason helpers for OTel LLM hops."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..parse.classify import EVENT_NAME_KEYS, log_event_name
from ..parse.flavors import extract_openllmetry_finish_reason
from ..parse.msg_norm import extract_system_text, normalize_message_list
from ..parse.salvage import attr_get, decode_payload, is_empty_json_literal
from ..parse.span_model import OtelSpan, ParsedOtelLogRecord

_EVENT_META_KEYS = frozenset(EVENT_NAME_KEYS)

_FINISH_REASON_KEYS = (
    "gen_ai.response.finish_reasons",
    "gen_ai.response.finish_reason",
    "ai.response.finishReason",
)


def _extract_span_event_messages(
    ev: Mapping[str, Any],
    legacy_in: list[dict[str, Any]],
    legacy_out: list[dict[str, Any]],
    ev_sys: str | None,
    *,
    asst_to_in: bool,
    implicit_reasoning: bool = True,
) -> str | None:
    ev_name = str(ev.get("name") or "")
    raw_a = ev.get("attributes")
    ev_attrs: Mapping[str, Any] = raw_a if isinstance(raw_a, Mapping) else {}
    if ev_name == "gen_ai.system.message":
        raw_c = (
            ev_attrs.get("content")
            if "content" in ev_attrs
            else ev_attrs.get("gen_ai.event.content")
        )
        txt = extract_system_text(raw_c)
        if txt and ev_sys is None:
            ev_sys = txt
        legacy_in.extend(
            normalize_message_list({"role": "system", "content": raw_c}, default_role="system")
        )
    elif ev_name == "gen_ai.user.message":
        raw_c = (
            ev_attrs.get("content")
            if "content" in ev_attrs
            else ev_attrs.get("gen_ai.event.content")
        )
        legacy_in.extend(
            normalize_message_list(
                {"role": "user", "content": raw_c if raw_c is not None else ev_attrs},
                default_role="user",
            )
        )
    elif ev_name in ("gen_ai.assistant.message", "gen_ai.choice"):
        raw_msg = ev_attrs.get("message")
        if isinstance(raw_msg, str):
            dec_msg = decode_payload(raw_msg)
            if dec_msg is not None and isinstance(dec_msg.value, Mapping):
                raw_msg = dec_msg.value
        payload = dict(raw_msg) if isinstance(raw_msg, Mapping) else dict(ev_attrs)
        payload.setdefault("role", "assistant")
        if "finish_reason" in ev_attrs and "finish_reason" not in payload:
            payload["finish_reason"] = ev_attrs["finish_reason"]
        target = legacy_in if (ev_name == "gen_ai.assistant.message" and asst_to_in) else legacy_out
        target.extend(
            normalize_message_list(
                payload, default_role="assistant", implicit_reasoning=implicit_reasoning
            )
        )
    elif ev_name == "gen_ai.tool.message":
        legacy_in.extend(
            normalize_message_list(
                {
                    "role": "tool",
                    "tool_call_id": ev_attrs.get("id") or ev_attrs.get("tool_call_id") or "",
                    "name": ev_attrs.get("name") or "",
                    "content": ev_attrs["content"] if ev_attrs.get("content") is not None else "",
                },
                default_role="tool",
            )
        )
    return ev_sys


def _log_attr_payload(attrs: Mapping[str, Any]) -> dict[str, Any] | None:
    filtered = {k: v for k, v in attrs.items() if k not in _EVENT_META_KEYS and v is not None}
    return filtered or None


def collect_event_and_log_messages(
    spans: Sequence[OtelSpan],
    logs: Sequence[ParsedOtelLogRecord],
    *,
    implicit_reasoning: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Collects legacy OTel GenAI span-event and correlated log messages without double-counting."""
    legacy_in: list[dict[str, Any]] = []
    legacy_out: list[dict[str, Any]] = []
    ev_sys: str | None = None
    has_ev_choice = any(ev.get("name") == "gen_ai.choice" for sp in spans for ev in sp.events)
    for sp in spans:
        for ev in sp.events:
            ev_sys = _extract_span_event_messages(
                ev,
                legacy_in,
                legacy_out,
                ev_sys,
                asst_to_in=has_ev_choice,
                implicit_reasoning=implicit_reasoning,
            )
    has_log_choice = any(log_event_name(rec) == "gen_ai.choice" for rec in logs)
    for rec in logs:
        ev_name = log_event_name(rec)
        dec_body = decode_payload(rec.body) if rec.body is not None else None
        if dec_body is not None:
            body_val: Any = dec_body.value
        elif (
            rec.body is None
            or rec.body == {}
            or (isinstance(rec.body, str) and is_empty_json_literal(rec.body))
        ):
            body_val = None
        else:
            body_val = rec.body
        payload = body_val if body_val is not None else _log_attr_payload(rec.attrs)
        if ev_name == "gen_ai.system.message":
            txt = extract_system_text(
                body_val if body_val is not None else rec.attrs.get("content")
            )
            if txt and ev_sys is None:
                ev_sys = txt
            if payload is not None:
                legacy_in.extend(normalize_message_list(payload, default_role="system"))
        elif ev_name == "gen_ai.user.message" and payload is not None:
            legacy_in.extend(normalize_message_list(payload, default_role="user"))
        elif ev_name == "gen_ai.assistant.message" and payload is not None:
            target = legacy_in if has_log_choice else legacy_out
            target.extend(
                normalize_message_list(
                    payload, default_role="assistant", implicit_reasoning=implicit_reasoning
                )
            )
        elif ev_name == "gen_ai.tool.message" and payload is not None:
            legacy_in.extend(normalize_message_list(payload, default_role="tool"))
        elif ev_name == "gen_ai.choice" and payload is not None:
            if (
                isinstance(payload, Mapping)
                and "finish_reason" in rec.attrs
                and "finish_reason" not in payload
            ):
                payload = {**payload, "finish_reason": rec.attrs["finish_reason"]}
            legacy_out.extend(
                normalize_message_list(
                    payload, default_role="assistant", implicit_reasoning=implicit_reasoning
                )
            )
    return legacy_in, legacy_out, ev_sys


def _first_finish_reason_from_maps(maps: Sequence[Mapping[str, Any]]) -> str | None:
    for amap in maps:
        for key in _FINISH_REASON_KEYS:
            val = attr_get(amap, key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip() and not is_empty_json_literal(item):
                        return item.strip()
            elif isinstance(val, str):
                stripped = val.strip()
                if not stripped or is_empty_json_literal(stripped):
                    continue
                dec = decode_payload(stripped)
                if dec is not None and isinstance(dec.value, list):
                    for item in dec.value:
                        if (
                            isinstance(item, str)
                            and item.strip()
                            and not is_empty_json_literal(item)
                        ):
                            return item.strip()
                    continue
                return stripped
    return None


def extract_finish_reason(
    span_maps: Sequence[Mapping[str, Any]],
    log_maps: Sequence[Mapping[str, Any]],
    logs: Sequence[ParsedOtelLogRecord],
    spans: Sequence[OtelSpan] = (),
) -> str | None:
    """Extracts the first finish reason across span attrs, log attrs, ADK response, and choices."""
    all_maps = (*span_maps, *log_maps)
    direct = _first_finish_reason_from_maps(all_maps)
    if direct:
        return direct
    ol_fr = extract_openllmetry_finish_reason(all_maps)
    if ol_fr:
        return ol_fr
    for amap in all_maps:
        dec = decode_payload(attr_get(amap, "gcp.vertex.agent.llm_response"))
        if dec is not None and isinstance(dec.value, Mapping):
            fr = dec.value.get("finish_reason")
            if isinstance(fr, str) and fr.strip() and not is_empty_json_literal(fr):
                return fr.strip()
    for sp in spans:
        for ev in sp.events:
            if str(ev.get("name") or "") != "gen_ai.choice":
                continue
            raw_a = ev.get("attributes")
            if isinstance(raw_a, Mapping):
                fr = raw_a.get("finish_reason")
                if isinstance(fr, str) and fr.strip() and not is_empty_json_literal(fr):
                    return fr.strip()
    for rec in logs:
        if log_event_name(rec) == "gen_ai.choice":
            dec_b = decode_payload(rec.body) if rec.body is not None else None
            bval: Any = (
                dec_b.value
                if dec_b is not None
                else (rec.body if isinstance(rec.body, Mapping) and rec.body else rec.attrs)
            )
            if isinstance(bval, Mapping):
                fr = bval.get("finish_reason")
                if isinstance(fr, str) and fr.strip() and not is_empty_json_literal(fr):
                    return fr.strip()
            fr_attr = rec.attrs.get("finish_reason")
            if isinstance(fr_attr, str) and fr_attr.strip() and not is_empty_json_literal(fr_attr):
                return fr_attr.strip()
    return None

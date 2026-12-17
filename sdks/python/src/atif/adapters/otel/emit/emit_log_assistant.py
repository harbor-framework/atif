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

"""Standalone OTLP assistant/choice log record emitter and content-part helper."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event

from ..graph.tool_binding import allocate_action_id
from ..parse.classify import clean_call_id
from ..parse.errors import is_error_finish_reason
from ..parse.metadata import build_error_info
from ..parse.metrics import extract_step_metrics
from ..parse.msg_norm import normalize_genai_message
from ..parse.parts import is_content_part_list, parse_parts_with_thought_flag
from ..parse.reasoning import allows_implicit_adk_reasoning
from ..parse.salvage import attr_str, decode_payload, parse_json_strict_safe, sanitize_json_value
from ..parse.semconv import extract_model_meta_from_attrs, map_otel_stop_reason
from ..parse.span_model import ParsedOtelLogRecord, TrajectoryState


def log_content_parts(raw_c: Any, *, allow_empty_text: bool = False) -> list[dict[str, Any]]:
    """Normalizes scalar, mapping, or list OTLP log content into ATIF content parts."""
    if isinstance(raw_c, str):
        parsed = parse_json_strict_safe(raw_c)
        if isinstance(parsed, list) and is_content_part_list(parsed):
            raw_c = parsed
    if isinstance(raw_c, list):
        parts, _, _, _ = parse_parts_with_thought_flag(raw_c)
        return parts or [{"data": {"items": sanitize_json_value(raw_c)}}]
    if isinstance(raw_c, Mapping):
        return [{"data": sanitize_json_value(dict(raw_c))}]
    if raw_c is None:
        return [{"text": ""}] if allow_empty_text else []
    return [{"text": sanitize_json_value(str(raw_c))}]


def emit_log_assistant(
    *,
    rec: ParsedOtelLogRecord,
    merged: Mapping[str, Any],
    t_state: TrajectoryState,
    known_action_ids: set[str],
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
) -> None:
    """Emits an ATIF agent step for a standalone assistant/choice OTLP log record."""
    raw_msg = merged.get("message")
    if isinstance(raw_msg, str):
        dec_msg = decode_payload(raw_msg)
        if dec_msg is not None and isinstance(dec_msg.value, Mapping):
            raw_msg = dec_msg.value
    src: dict[str, Any] = dict(raw_msg) if isinstance(raw_msg, Mapping) else dict(merged)
    src["role"] = "assistant"
    if "finish_reason" in merged and "finish_reason" not in src:
        src["finish_reason"] = merged["finish_reason"]
    norm = normalize_genai_message(
        src, implicit_reasoning=allows_implicit_adk_reasoning(merged, rec.scope_name)
    )
    if norm is None:
        return
    resp_id = (
        attr_str(merged, ("gen_ai.response.id", "llm.response.id", "ai.response.id"))
        or rec.span_id
        or f"log-{rec.index}"
    )
    content_parts = list(norm["parts"])
    step_d: dict[str, Any] = {"source": "agent", "start_time": rec.ts, "end_time": rec.ts}
    if model_meta := extract_model_meta_from_attrs(merged):
        step_d["model"] = model_meta
    if metrics := extract_step_metrics(merged, duration_ms=None, response_id=resp_id):
        step_d["metrics"] = metrics
    raw_log_fr = norm.get("finish_reason")
    log_fr_err = is_error_finish_reason(raw_log_fr)
    norm_log_stop = map_otel_stop_reason(
        raw_log_fr, errored=log_fr_err, has_actions=bool(norm["tool_calls"])
    )
    if norm_log_stop:
        step_d["stop_reason"] = norm_log_stop
    if log_fr_err and norm_log_stop != "cancelled":
        fr_code = str(raw_log_fr).strip().upper()
        step_d["error"] = build_error_info(fr_code, code=fr_code, category="llm_error")
    if norm["tool_calls"]:
        actions: list[dict[str, Any]] = []
        for tc_idx, tc in enumerate(norm["tool_calls"]):
            raw_cid = clean_call_id(tc.get("id"))
            base_aid = raw_cid or f"{resp_id}:tc:{tc_idx + 1}"
            aid = allocate_action_id(base_aid, rec.span_id or str(rec.index), known_action_ids)
            if raw_cid:
                t_state.register_call_action(raw_cid, aid, rec.trace_id)
            t_state.register_call_action(aid, aid, rec.trace_id)
            content_parts.append({"type": "action", "action_id": aid})
            tname = str(tc.get("name") or "tool")
            targs = tc.get("arguments") or {}
            act_obj: dict[str, Any] = {
                "action_id": aid,
                "type": "tool",
                "name": tname,
                "arguments": targs,
                "start_time": rec.ts,
            }
            if (canon := canonicalize_action(tname, targs, cwd="", extra_attrs=merged)) is not None:
                act_obj["canonical"] = canon
            actions.append(act_obj)
        step_d["actions"] = actions
    if content_parts:
        step_d["content"] = content_parts
    eid = next_event_id(f"otel-lag-{rec.index}")
    events.append(
        make_atif_event(
            session_id=t_state.session_id,
            trajectory_id=t_state.trajectory_id,
            event_id=eid,
            timestamp=rec.ts,
            response_id=resp_id,
            step=step_d,
        )
    )
    t_state.last_step_event_id = eid

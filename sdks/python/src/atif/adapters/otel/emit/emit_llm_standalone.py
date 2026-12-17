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

"""Standalone single-span LLM emitter used by log-only OTLP translation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event

from ..graph.hop_events import extract_finish_reason
from ..graph.tool_binding import allocate_action_id
from ..parse.classify import clean_call_id
from ..parse.errors import error_info_category, should_clear_cancelled_error
from ..parse.messages import extract_content_refs, extract_llm_messages, message_fingerprint
from ..parse.metadata import build_error_info, extract_span_error_info
from ..parse.metrics import extract_step_metrics
from ..parse.reasoning import OTEL_EXT_NS, redacted_reasoning_part
from ..parse.salvage import attr_get, attr_str, decode_payload
from ..parse.semconv import extract_model_meta_from_attrs, map_otel_stop_reason
from ..parse.span_model import OtelSpan, TrajectoryState
from .emit_log_assistant import emit_log_assistant, log_content_parts
from .emit_tool_parts import build_tool_output_parts

__all__ = ["emit_llm_span", "emit_log_assistant", "log_content_parts"]


def _emit_echoed_tool_responses(
    *,
    sp: OtelSpan,
    messages: list[dict[str, Any]],
    t_state: TrajectoryState,
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
) -> None:
    for msg in messages:
        for tr in msg.get("tool_responses") or []:
            tr_id = clean_call_id(tr.get("id"))
            act_id = t_state.resolve_call_action(tr_id, sp.trace_id) if tr_id else None
            if not act_id or act_id in t_state.completed_action_ids:
                continue
            t_state.completed_action_ids.add(act_id)
            res_val = tr.get("response")
            res_err = bool(tr.get("errored"))
            act_done: dict[str, Any] = {
                "action_id": act_id,
                "errored": res_err,
                "output": build_tool_output_parts(res_val) or [{"text": ""}],
                "end_time": sp.start_ts,
            }
            if res_err:
                act_done["error"] = build_error_info(
                    str(res_val) if isinstance(res_val, str) and res_val.strip() else "Tool error",
                    category="tool_error",
                )
            events.append(
                make_atif_event(
                    session_id=t_state.session_id,
                    trajectory_id=t_state.trajectory_id,
                    event_id=next_event_id(f"otel-res-{act_id[:8]}"),
                    timestamp=sp.start_ts,
                    action=act_done,
                )
            )


def _build_standalone_step_dict(
    *,
    sp: OtelSpan,
    eff_attrs: Mapping[str, Any],
    outputs: list[dict[str, Any]],
    parts: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    refs: dict[str, str],
    model_meta: dict[str, Any] | None,
    resp_id: str,
) -> dict[str, Any]:
    otel_ext: dict[str, Any] = {"trace_id": sp.trace_id, "span_id": sp.span_id}
    if refs:
        otel_ext["content_refs"] = refs
    metrics = extract_step_metrics(eff_attrs, duration_ms=None, response_id=resp_id)
    if (
        metrics
        and (metrics.get("reasoning_tokens") or 0) > 0
        and not any("reasoning" in p or p.get("type") == "reasoning" for p in parts)
    ):
        parts.insert(0, redacted_reasoning_part())
    finish_reason = extract_finish_reason((eff_attrs,), (), ()) or next(
        (str(m["finish_reason"]) for m in outputs if m.get("finish_reason")), None
    )
    err_info = extract_span_error_info(
        sp,
        eff_attrs=eff_attrs,
        finish_reason=finish_reason,
        default_message="LLM span error",
        default_category="llm_error",
    )
    norm_stop = map_otel_stop_reason(
        finish_reason,
        errored=err_info is not None,
        has_actions=bool(actions),
        error_category=error_info_category(err_info),
    )
    if norm_stop == "cancelled" and should_clear_cancelled_error(sp, eff_attrs):
        err_info = None
    step_d: dict[str, Any] = {
        "source": "agent",
        "start_time": sp.start_ts,
        "end_time": sp.end_ts,
        "content": parts or [{"text": ""}],
        "extensions": {OTEL_EXT_NS: otel_ext},
    }
    if model_meta:
        step_d["model"] = model_meta
    if actions:
        step_d["actions"] = actions
    if norm_stop:
        step_d["stop_reason"] = norm_stop
    if metrics:
        step_d["metrics"] = metrics
    if err_info is not None:
        step_d["error"] = err_info
    return step_d


def emit_llm_span(
    *,
    sp: OtelSpan,
    eff_attrs: Mapping[str, Any],
    t_state: TrajectoryState,
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
    cwd: str = "",
    known_action_ids: set[str] | None = None,
) -> None:
    """Emits ATIF-E events for a single standalone LLM span (e.g., from OTLP log details)."""
    sys_parts, inputs, outputs = extract_llm_messages(eff_attrs, scope_name=sp.scope_name)
    if not sys_parts:
        inline_sys = [
            p
            for msg in inputs
            if msg.get("role") in ("system", "developer")
            for p in (msg.get("parts") or [])
        ]
        if inline_sys:
            sys_parts = inline_sys
    model_meta = extract_model_meta_from_attrs(eff_attrs)
    if sys_parts:
        s_hash = hashlib.sha256(
            json.dumps(sys_parts, sort_keys=True, default=str).encode("utf-8", errors="replace")
        ).hexdigest()
        if s_hash != t_state.seen_system_hash:
            t_state.seen_system_hash = s_hash
            events.append(
                make_atif_event(
                    session_id=t_state.session_id,
                    trajectory_id=t_state.trajectory_id,
                    event_id=next_event_id(f"otel-sys-{sp.span_id[:8]}"),
                    timestamp=sp.start_ts,
                    step={
                        "source": "system",
                        "start_time": sp.start_ts,
                        "end_time": sp.start_ts,
                        "content": sys_parts,
                        "extensions": {OTEL_EXT_NS: {"trace_id": sp.trace_id}},
                    },
                )
            )
    _emit_echoed_tool_responses(
        sp=sp, messages=inputs, t_state=t_state, events=events, next_event_id=next_event_id
    )
    user_msgs = [msg for msg in inputs if msg["role"] == "user" and msg["parts"]]
    cur_fps = [message_fingerprint(msg) for msg in user_msgs]
    prev_fps = t_state.seen_msg_fingerprints
    prefix_len = 0
    limit = min(len(prev_fps), len(cur_fps))
    while prefix_len < limit and prev_fps[prefix_len] == cur_fps[prefix_len]:
        prefix_len += 1
    for msg in user_msgs[prefix_len:]:
        events.append(
            make_atif_event(
                session_id=t_state.session_id,
                trajectory_id=t_state.trajectory_id,
                event_id=next_event_id(f"otel-usr-{sp.span_id[:8]}"),
                timestamp=sp.start_ts,
                step={
                    "source": "user",
                    "start_time": sp.start_ts,
                    "end_time": sp.start_ts,
                    "content": msg["parts"],
                    "extensions": {OTEL_EXT_NS: {"trace_id": sp.trace_id}},
                },
            )
        )
    if cur_fps:
        t_state.seen_msg_fingerprints = cur_fps

    if known_action_ids is not None:
        used_aids = known_action_ids
    else:
        t_state.used_action_ids.update(t_state.call_to_action_id.values())
        used_aids = t_state.used_action_ids
    parts: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    tc_seq = 0
    for out_m in outputs:
        parts.extend(out_m.get("parts") or [])
        for tc in out_m.get("tool_calls") or []:
            tc_seq += 1
            raw_cid = clean_call_id(tc.get("id"))
            aid = allocate_action_id(raw_cid or f"{sp.span_id}:tc:{tc_seq}", sp.span_id, used_aids)
            if raw_cid:
                t_state.register_call_action(raw_cid, aid, sp.trace_id)
            t_state.register_call_action(aid, aid, sp.trace_id)
            tname = str(tc.get("name") or "tool")
            targs = tc.get("arguments") or {}
            act_obj: dict[str, Any] = {
                "action_id": aid,
                "type": "tool",
                "name": tname,
                "arguments": targs,
                "start_time": sp.end_ts,
            }
            if (
                canon := canonicalize_action(tname, targs, cwd=cwd, extra_attrs=eff_attrs)
            ) is not None:
                act_obj["canonical"] = canon
            parts.append({"type": "action", "action_id": aid})
            actions.append(act_obj)
    refs = extract_content_refs(eff_attrs)
    for base_key, has_val in (
        ("gen_ai.input.messages", bool(inputs)),
        ("gen_ai.output.messages", bool(outputs)),
        ("gen_ai.system_instructions", bool(sys_parts)),
    ):
        if base_key in refs and has_val:
            dec = decode_payload(attr_get(eff_attrs, base_key))
            if dec is None or not dec.truncated:
                refs.pop(base_key, None)
    resp_id = (
        attr_str(eff_attrs, ("gen_ai.response.id", "llm.response.id", "ai.response.id"))
        or sp.span_id
    )
    step_d = _build_standalone_step_dict(
        sp=sp,
        eff_attrs=eff_attrs,
        outputs=outputs,
        parts=parts,
        actions=actions,
        refs=refs,
        model_meta=model_meta,
        resp_id=resp_id,
    )
    events.append(
        make_atif_event(
            session_id=t_state.session_id,
            trajectory_id=t_state.trajectory_id,
            event_id=next_event_id(f"otel-ag-{sp.span_id[:8]}"),
            timestamp=sp.end_ts,
            response_id=resp_id,
            step=step_d,
        )
    )
    _emit_echoed_tool_responses(
        sp=sp, messages=outputs, t_state=t_state, events=events, next_event_id=next_event_id
    )

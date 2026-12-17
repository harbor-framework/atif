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

"""ATIF-E emitters for standalone (un-correlated) OTLP GenAI log records."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

from atif._json_utils import assert_json_serializable, ts_key
from atif.adapters._common._helpers import first_present
from atif.adapters._common.events import make_atif_event

from ..graph.tool_binding import allocate_action_id
from ..parse.classify import clean_call_id, extract_tool_call_id, log_event_name
from ..parse.messages import extract_details_payload
from ..parse.metadata import collect_evaluations
from ..parse.reasoning import OTEL_EVAL_EXT_NS, OTEL_EXT_NS
from ..parse.salvage import attr_get, attr_str, decode_payload
from ..parse.semconv import extract_model_meta_from_attrs, extract_tool_definitions_from_attrs
from ..parse.session import extract_explicit_session_id
from ..parse.span_model import OtelSpan, ParsedOtelLogRecord, TrajectoryState
from .emit_llm_standalone import emit_llm_span, emit_log_assistant, log_content_parts
from .emit_scope_header import record_started_scope_state, record_trace_id

_LOG_DETAILS_KEYS = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.input.messages_ref",
    "gen_ai.output.messages_ref",
)

NATIVE_ATIF_LOG_EVENTS = frozenset({"gen_ai.trajectory.event", "atif.event"})

_KNOWN_GENAI_LOG_EVENTS = frozenset(
    {
        "gen_ai.user.message",
        "gen_ai.system.message",
        "gen_ai.assistant.message",
        "gen_ai.choice",
        "gen_ai.tool.message",
    }
)

_SPAN_CORRELATED_LOG_EVENTS = _KNOWN_GENAI_LOG_EVENTS | frozenset(
    {
        "gen_ai.client.inference.operation.details",
        "gen_ai.evaluation.result",
    }
)


def _get_or_create_log_traj_state(
    rec: ParsedOtelLogRecord,
    merged: Mapping[str, Any],
    known_trajs: dict[str, TrajectoryState],
    *,
    session_id_override: str | None,
    agent_name_override: str | None,
    trace_session_ids: Mapping[str, str],
) -> TrajectoryState:
    explicit_sid = trace_session_ids.get(rec.trace_id) or extract_explicit_session_id(
        merged, rec.scope_attrs, rec.resource_attrs
    )
    session_id = session_id_override or explicit_sid or rec.trace_id or "otel-logs-session"
    traj_id = session_id if (session_id_override or explicit_sid) else (rec.trace_id or session_id)
    t_state = known_trajs.get(traj_id)
    if t_state is None:
        ag_name = agent_name_override or str(
            attr_str(merged, ("gen_ai.agent.name", "gen_ai.subagent.name", "gcp.vertex.agent.name"))
            or rec.resource_attrs.get("gen_ai.agent.name")
            or rec.resource_attrs.get("service.name")
            or rec.scope_name
            or "otel-agent"
        )
        t_state = TrajectoryState(trajectory_id=traj_id, session_id=session_id, agent_name=ag_name)
        known_trajs[traj_id] = t_state
    return t_state


def _ensure_log_traj_started(
    rec: ParsedOtelLogRecord,
    merged: Mapping[str, Any],
    t_state: TrajectoryState,
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
) -> None:
    if t_state.started:
        record_trace_id(t_state, rec.trace_id)
        return
    t_state.started = True
    log_agent_meta: dict[str, Any] = {"name": t_state.agent_name}
    log_ver = attr_str(merged, ("gen_ai.agent.version", "agent.version")) or first_present(
        rec.resource_attrs, "gen_ai.agent.version", "agent.version", "service.version"
    )
    if log_ver is not None and str(log_ver).strip():
        log_agent_meta["version"] = str(log_ver).strip()
    log_model = extract_model_meta_from_attrs(merged)
    if log_model:
        log_agent_meta["model"] = log_model
    log_tools = extract_tool_definitions_from_attrs(merged)
    if log_tools:
        log_agent_meta["tools"] = log_tools
    traj_patch: dict[str, Any] = {
        "agent": log_agent_meta,
        "extensions": {OTEL_EXT_NS: {"trace_id": rec.trace_id or t_state.trajectory_id}},
    }
    record_started_scope_state(t_state, trace_id=rec.trace_id, header_patch=traj_patch)
    events.append(
        make_atif_event(
            session_id=t_state.session_id,
            trajectory_id=t_state.trajectory_id,
            event_id=next_event_id(f"otel-lstart-{t_state.trajectory_id[:8]}"),
            timestamp=rec.ts,
            trajectory=traj_patch,
        )
    )


def is_native_atif_log(rec: ParsedOtelLogRecord, ev_name: str | None = None) -> bool:
    """Returns True when `rec` should be routed through native ATIF-E passthrough."""
    resolved = ((log_event_name(rec) or "") if ev_name is None else ev_name).lower()
    if resolved in NATIVE_ATIF_LOG_EVENTS:
        return True
    if resolved in _SPAN_CORRELATED_LOG_EVENTS:
        return False
    return _try_native_atif_log(rec, resolved) is not None


_R9_PATCH_KEYS = frozenset({"source", "metrics", "stop_reason", "step_id", "event_ids"})
_R9_EMPTY_LIST_KEYS = frozenset({"content", "actions", "citations"})


def _is_nonempty_str(val: Any) -> bool:
    return type(val) is str and len(val) > 0


def _validate_native_atif_structure(obj: Mapping[str, Any]) -> bool:
    ev = obj.get("event")
    if obj.get("type") != "event" or not isinstance(ev, Mapping):
        return False
    if not _is_nonempty_str(ev.get("event_id")) or not _is_nonempty_str(ev.get("timestamp")):
        return False
    try:
        ts_key(ev["timestamp"])
        assert_json_serializable(obj)
    except (TypeError, ValueError):
        return False

    payloads = [k for k in ("session", "trajectory", "step", "action") if k in ev]
    has_branch = "branch" in ev
    if len(payloads) > 1 or (len(payloads) == 0 and not has_branch):
        return False
    if has_branch:
        if any(k in ("session", "trajectory", "action") for k in payloads):
            return False
        branch = ev.get("branch")
        if not isinstance(branch, Mapping):
            return False
        if "after_event_id" in branch:
            after_id = branch["after_event_id"]
            if after_id is not None and not _is_nonempty_str(after_id):
                return False

    if "session" in ev:
        if not _is_nonempty_str(obj.get("session_id")) or "trajectory_id" in obj:
            return False
        return isinstance(ev["session"], Mapping)

    if not _is_nonempty_str(obj.get("trajectory_id")):
        return False
    if "session_id" in obj and not _is_nonempty_str(obj.get("session_id")):
        return False

    if "trajectory" in ev:
        traj = ev["trajectory"]
        if not isinstance(traj, Mapping):
            return False
        if traj.get("parent_trajectory_id") == obj.get("trajectory_id"):
            return False
    if "step" in ev:
        step = ev["step"]
        if not isinstance(step, Mapping) or not _is_nonempty_str(step.get("source")):
            return False
    if "action" in ev:
        action = ev["action"]
        if not isinstance(action, Mapping) or not _is_nonempty_str(action.get("action_id")):
            return False
    return True


def _try_native_atif_log(rec: ParsedOtelLogRecord, ev_name: str) -> dict[str, Any] | None:
    if ev_name not in NATIVE_ATIF_LOG_EVENTS and not (
        isinstance(rec.body, str) and ("ATIF-v2.0" in rec.body or '"type"' in rec.body)
    ):
        return None
    dec = decode_payload(rec.body)
    if dec is None or dec.truncated or not isinstance(dec.value, Mapping):
        return None
    obj = dict(dec.value)
    if not _validate_native_atif_structure(obj):
        return None
    try:
        from pydantic import ValidationError

        from atif.v2 import EventRecord
    except ImportError:
        return obj
    try:
        EventRecord.model_validate(obj)
    except ValidationError:
        return None
    return obj


def _is_r9_or_empty_agent_step_patch(raw_step: Mapping[str, Any]) -> bool:
    for k, v in raw_step.items():
        if k in _R9_PATCH_KEYS:
            continue
        if k in _R9_EMPTY_LIST_KEYS and isinstance(v, list) and not v:
            continue
        return False
    return True


def _is_native_subagent_event(rec_obj: Mapping[str, Any]) -> bool:
    ev = rec_obj.get("event")
    traj = ev.get("trajectory") if isinstance(ev, Mapping) else None
    return isinstance(traj, Mapping) and bool(traj.get("parent_trajectory_id"))


def _apply_native_overrides(
    native: dict[str, Any],
    session_id_override: str | None,
    agent_name_override: str | None,
    subagent_tids: Collection[str] = frozenset(),
) -> dict[str, Any]:
    if not session_id_override and not agent_name_override:
        return native
    out = dict(native)
    if session_id_override:
        out["session_id"] = session_id_override
    if not agent_name_override or (
        str(out.get("trajectory_id") or "") in subagent_tids or _is_native_subagent_event(out)
    ):
        return out
    ev = dict(out["event"])
    out["event"] = ev
    if isinstance(raw_traj := ev.get("trajectory"), Mapping):
        raw_ag = raw_traj.get("agent")
        ag = {**(raw_ag if isinstance(raw_ag, Mapping) else {}), "name": agent_name_override}
        ev["trajectory"] = {**raw_traj, "agent": ag}
    if (
        isinstance(raw_step := ev.get("step"), Mapping)
        and raw_step.get("source") == "agent"
        and not _is_r9_or_empty_agent_step_patch(raw_step)
    ):
        ev["step"] = {**raw_step, "agent_name": agent_name_override}
    return out


def _emit_log_tool_message(
    rec: ParsedOtelLogRecord,
    merged: Mapping[str, Any],
    t_state: TrajectoryState,
    traj_aids: set[str],
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
) -> None:
    cid = (
        clean_call_id(merged.get("id"))
        or clean_call_id(merged.get("tool_call_id"))
        or extract_tool_call_id(merged)
        or ""
    )
    raw_c = merged.get("content") if "content" in merged else rec.body
    act_id = t_state.resolve_call_action(cid, rec.trace_id) or cid
    declared = bool(act_id and act_id in traj_aids)
    if not declared:
        if not cid and raw_c is None:
            return
        base_aid = act_id or f"otel-tool-{rec.span_id or rec.index}"
        act_id = allocate_action_id(base_aid, rec.span_id or str(rec.index), traj_aids)
        if cid:
            t_state.register_call_action(cid, act_id, rec.trace_id)
    t_state.completed_action_ids.add(act_id)
    action_d: dict[str, Any] = {
        "action_id": act_id,
        "output": log_content_parts(raw_c, allow_empty_text=True),
        "end_time": rec.ts,
    }
    if not declared:
        action_d["type"] = "tool"
        action_d["name"] = attr_str(merged, ("name", "gen_ai.tool.name", "tool.name")) or "tool"
    events.append(
        make_atif_event(
            session_id=t_state.session_id,
            trajectory_id=t_state.trajectory_id,
            event_id=next_event_id(f"otel-ltr-{rec.index}"),
            timestamp=rec.ts,
            action=action_d,
        )
    )


def emit_standalone_logs(
    *,
    logs: list[ParsedOtelLogRecord],
    known_trajs: dict[str, TrajectoryState],
    events: list[dict[str, Any]],
    next_event_id: Callable[[str], str],
    session_id_override: str | None,
    agent_name_override: str | None,
    initial_trace_sessions: Mapping[str, str] | None = None,
) -> None:
    """Translates standalone OTLP GenAI logs, native ATIF-E logs, and evaluations."""
    ordered = sorted(logs, key=lambda r: (r.time_ns, r.index))
    prepared: list[tuple[ParsedOtelLogRecord, str, dict[str, Any], dict[str, Any] | None]] = []
    trace_session_ids: dict[str, str] = dict(initial_trace_sessions or ())
    subagent_tids: set[str] = {
        str(e["trajectory_id"])
        for e in events
        if e.get("trajectory_id") and _is_native_subagent_event(e)
    }
    for rec in ordered:
        ev_name = (log_event_name(rec) or "").lower()
        merged = {**rec.attrs, **extract_details_payload(rec.body)}
        if rec.trace_id and rec.trace_id not in trace_session_ids:
            sid = extract_explicit_session_id(merged, rec.scope_attrs, rec.resource_attrs)
            if sid:
                trace_session_ids[rec.trace_id] = sid
        native = _try_native_atif_log(rec, ev_name)
        if native is not None and native.get("trajectory_id") and _is_native_subagent_event(native):
            subagent_tids.add(str(native["trajectory_id"]))
        prepared.append((rec, ev_name, merged, native))

    def _traj(rec: ParsedOtelLogRecord, merged: Mapping[str, Any]) -> TrajectoryState:
        return _get_or_create_log_traj_state(
            rec,
            merged,
            known_trajs,
            session_id_override=session_id_override,
            agent_name_override=agent_name_override,
            trace_session_ids=trace_session_ids,
        )

    for rec, ev_name, merged, native in prepared:
        if native is not None:
            events.append(
                _apply_native_overrides(
                    native, session_id_override, agent_name_override, subagent_tids
                )
            )
            continue

        if ev_name == "gen_ai.evaluation.result":
            if evals := collect_evaluations((rec,)):
                t_state = _traj(rec, merged)
                ext = {"namespace": OTEL_EVAL_EXT_NS, "data": {"evaluations": evals}}
                events.append(
                    {
                        "type": "extension",
                        "session_id": t_state.session_id,
                        "trajectory_id": t_state.trajectory_id,
                        "extension": ext,
                    }
                )
            continue

        is_details = ev_name == "gen_ai.client.inference.operation.details" or any(
            attr_get(merged, k) is not None for k in _LOG_DETAILS_KEYS
        )
        if not (is_details or ev_name in _KNOWN_GENAI_LOG_EVENTS):
            continue

        t_state = _traj(rec, merged)
        _ensure_log_traj_started(rec, merged, t_state, events, next_event_id)
        t_state.used_action_ids.update(t_state.call_to_action_id.values())
        traj_aids = t_state.used_action_ids

        if is_details:
            fake_span = OtelSpan(
                trace_id=rec.trace_id or t_state.trajectory_id,
                span_id=rec.span_id or f"log{rec.index:012x}",
                parent_span_id="",
                name="inference.details",
                kind=0,
                start_ns=rec.time_ns,
                end_ns=rec.time_ns,
                start_ts=rec.ts,
                end_ts=rec.ts,
                resource_attrs=rec.resource_attrs,
                scope_name=rec.scope_name,
                scope_version="",
                attrs=merged,
                scope_attrs=rec.scope_attrs,
            )
            emit_llm_span(
                sp=fake_span,
                eff_attrs=merged,
                t_state=t_state,
                events=events,
                next_event_id=next_event_id,
                known_action_ids=traj_aids,
            )
        elif ev_name in ("gen_ai.user.message", "gen_ai.system.message"):
            raw_c = merged.get("content") if "content" in merged else rec.body
            if raw_c is None:
                continue
            eid = next_event_id(f"otel-lmsg-{rec.index}")
            events.append(
                make_atif_event(
                    session_id=t_state.session_id,
                    trajectory_id=t_state.trajectory_id,
                    event_id=eid,
                    timestamp=rec.ts,
                    step={
                        "source": "system" if "system" in ev_name else "user",
                        "start_time": rec.ts,
                        "end_time": rec.ts,
                        "content": log_content_parts(raw_c),
                    },
                )
            )
            t_state.last_step_event_id = eid
        elif ev_name in ("gen_ai.assistant.message", "gen_ai.choice"):
            emit_log_assistant(
                rec=rec,
                merged=merged,
                t_state=t_state,
                known_action_ids=traj_aids,
                events=events,
                next_event_id=next_event_id,
            )
        elif ev_name == "gen_ai.tool.message":
            _emit_log_tool_message(rec, merged, t_state, traj_aids, events, next_event_id)

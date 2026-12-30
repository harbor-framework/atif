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

"""Translate OpenCode sessions into ATIF-E events."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from atif.adapters._common._helpers import fallback_id, format_iso, parse_iso_time

from .actions import SHELL_TOOLS
from .builder import AGENT_NAME, NO_MODEL, OPENCODE_EXT_NAMESPACE, Builder, Turn, location_dir
from .norm import (
    append_text,
    as_mapping,
    as_maps,
    as_seq,
    as_str,
    duration_ms,
    error_stop_reason,
    extract_opencode_metrics,
    file_part,
    later_time,
    metadata_failure,
    model_tuple,
    nn_int,
    normalize_error_info,
    outcome_status,
    root_session_id,
)
from .parser import OpenCodeSessionPayload, parse_opencode_stream

V2_STEP_TYPES = ("user", "assistant", "synthetic", "system", "skill", "shell", "compaction")
_V1_USER_SHELL = "The following tool was executed by the user"
_V1_TASK_RESULT = re.compile(r'^<task id="(ses[\w-]+)" state="(completed|error)">')


def _text(val: Any) -> str:
    return val if isinstance(val, str) else ""


def _when(val: Any) -> datetime | None:
    return parse_iso_time(val) if val else None


def _part_start(part: Mapping[str, Any]) -> datetime | None:
    time = as_mapping(part.get("time"))
    state_time = as_mapping(as_mapping(part.get("state")).get("time"))
    return _when(
        time.get("start") or time.get("ran") or time.get("created") or state_time.get("start")
    )


def _inference_end(parts: Sequence[Mapping[str, Any]], end: Any) -> Any:
    """Estimate when generation ended for layouts without a ``streamed`` timestamp."""
    if not any(p.get("type") == "tool" for p in parts):
        return end
    marks = [
        t
        for p in parts
        if (t := _when(as_mapping(p.get("time")).get("end")) or _part_start(p)) is not None
    ]
    return max(marks) if marks else end


def _metrics(
    b: Builder, src: Mapping[str, Any], *, settled: bool = True, **extra: Any
) -> dict[str, Any] | None:
    cost = src.get("cost")
    tokens = as_mapping(src.get("tokens"))
    if cost is None and settled:
        # OpenCode leaves unbilled calls without a cost and omits them from the session total.
        cost = 0
    return extract_opencode_metrics(
        tokens or None, cost=cost, legacy_inclusive_output=b.legacy_output, **extra
    )


def _v2_retries(attempt: Any) -> int:
    # V2 numbers the first retry as attempt 2.
    return max(0, (nn_int(attempt) or 0) - 1)


def _seed_v2(b: Builder, messages: Sequence[Mapping[str, Any]]) -> None:
    """Recover the model, agent, and directory the session started with."""
    model, role, cwd = NO_MODEL, "", ""
    for msg in messages:
        kind = msg.get("type")
        if kind == "model-switched" and not model[0]:
            prev = model_tuple(msg.get("previous"))
            model = prev if prev[0] else model_tuple(msg.get("model"))
        elif kind == "agent-switched" and not role:
            role = as_str(msg.get("previous")) or as_str(msg.get("agent"))
        elif kind == "location-switched" and not cwd:
            cwd = location_dir(as_mapping(msg.get("previous")).get("location")) or location_dir(
                msg.get("location")
            )
        elif kind == "assistant":
            model = model if model[0] else model_tuple(msg.get("model"))
            role = role or as_str(msg.get("agent"))
    b.set_context(model=model, role=role, cwd=cwd)


def _user_tool(b: Builder, tool: Mapping[str, Any], ts: str, end_ts: str = "") -> None:
    """Emit a tool the user ran directly, such as a ``!`` shell command."""
    turn = Turn(b, ts)
    turn.add(tool)
    if not turn.actions:
        return
    action = turn.actions[0]
    content: list[dict[str, Any]] = []
    if action["name"] in SHELL_TOOLS and (command := _text(action["arguments"].get("command"))):
        append_text(content, f"!{command}")
    b.step(
        "oc-exec",
        ts,
        "user",
        content + turn.content,
        actions=turn.actions,
        end_time=later_time(ts, end_ts),
    )
    b.finish_tools(turn.results)


def _v2_shell(b: Builder, msg: Mapping[str, Any], ts: str) -> None:
    command = _text(msg.get("command"))
    if not command.strip():
        return
    time = as_mapping(msg.get("time"))
    status = as_str(msg.get("status"))
    meta: dict[str, Any] = {"exit": msg["exit"]} if "exit" in msg else {}
    if status in ("timeout", "killed"):
        meta[status] = True
    state = {
        "status": "running" if status == "running" else "completed",
        "input": {"command": command},
        "output": _text(as_mapping(msg.get("output")).get("output")),
        "metadata": meta,
    }
    tool = {
        "type": "tool",
        "name": "shell",
        "id": as_str(msg.get("shellID")),
        "state": state,
        "time": time,
    }
    _user_tool(b, tool, ts, b.observe(time.get("completed")))


def _v2_assistant(b: Builder, msg: Mapping[str, Any], ts: str) -> None:
    model, role = model_tuple(msg.get("model")), as_str(msg.get("agent"))
    b.set_context(model=model, role=role)
    turn = Turn(b, ts)
    content = as_maps(msg.get("content"))
    for part in content:
        turn.add(part)
    time = as_mapping(msg.get("time"))
    created, completed = time.get("created"), time.get("completed")
    end_ts = b.observe(completed)
    error = normalize_error_info(msg.get("error"))
    streamed = time.get("streamed") or _inference_end(content, completed)
    metrics = _metrics(
        b,
        msg,
        settled=bool(end_ts) or error is not None,
        duration=duration_ms(created, streamed),
        ttft=duration_ms(created, time.get("firstToken")),
        retry_count=_v2_retries(as_mapping(msg.get("retry")).get("attempt")),
    )
    b.agent_step(
        turn,
        message_id=as_str(msg.get("id")),
        end_ts=end_ts,
        role=role,
        model=model,
        finish=msg.get("finish"),
        error=error,
        metrics=metrics,
        snapshot=as_mapping(msg.get("snapshot")),
    )
    if b.status is None and (not end_ts or msg.get("finish") == "tool-calls"):
        b.set_status("running")


def _v2_compaction(b: Builder, msg: Mapping[str, Any], ts: str) -> None:
    status = msg.get("status")
    if status == "running":
        b.set_status("running")
    if status not in ("completed", "failed"):
        return
    error = normalize_error_info(msg.get("error"))
    failed = status == "failed"
    b.compaction(
        ts,
        end_ts=b.observe(as_mapping(msg.get("time")).get("completed")),
        manual=msg.get("reason") == "manual",
        summary=_text(msg.get("summary")),
        keep_id=as_str(as_mapping(msg.get("metadata")).get("keepID")),
        model=model_tuple(msg.get("model")),
        metrics=_metrics(b, msg),
        error=error,
        failed=failed,
        recent=_text(msg.get("recent")),
        provider_window=as_mapping(msg.get("native")).get("messages") or msg.get("providerContext"),
    )


def _v2_notice(b: Builder, kind: str, msg: Mapping[str, Any], ts: str) -> None:
    text = _text(msg.get("text"))
    if not text:
        return
    meta = as_mapping(msg.get("metadata"))
    source = as_str(meta.get("source"))
    task = ""
    if kind == "synthetic" and source:
        task = (
            as_str(meta.get("shellID")) or as_str(meta.get("jobID")) or as_str(meta.get("childID"))
        )
    ext = b.extension(
        message_type=kind,
        description=_text(msg.get("description")),
        skill_id=as_str(msg.get("skill")),
        skill_name=as_str(msg.get("name")),
        metadata=dict(meta) if meta else None,
    )
    if not task:
        b.step(f"oc-{kind}", ts, "system", [{"type": "text", "text": text}], extensions=ext)
        return
    _task_result(b, ts, source, task, text, as_str(meta.get("state")), meta, ext)


def _task_result(
    b: Builder,
    ts: str,
    source: str,
    task: str,
    text: str,
    state: str,
    meta: Mapping[str, Any],
    ext: dict[str, Any],
) -> None:
    action: dict[str, Any] = {
        "action_id": b.action_id(),
        "type": "system",
        "name": f"{source}.result",
        "task_id": task,
        "output": [{"type": "text", "text": text}],
    }
    failure = metadata_failure(meta) if source == "shell" else ""
    if failure or state in ("error", "cancelled"):
        action["errored"] = True
        action["error"] = {"message": failure or f"Background task {state}"}
    else:
        action["errored"] = False
    if ts:
        action["start_time"] = action["end_time"] = ts
    marker = [{"type": "action", "action_id": action["action_id"]}]
    b.step("oc-synthetic", ts, "system", marker, actions=[action], extensions=ext)


def _settle(b: Builder, outcome: Any, error: dict[str, Any] | None = None) -> None:
    if (status := outcome_status(outcome)) is None:
        return
    error = error or b.error
    if status == "completed":
        b.set_status(status)
    else:
        b.record_error(error or {"message": f"Session {outcome}"}, status)


def _translate_v2(b: Builder, messages: Sequence[Mapping[str, Any]]) -> None:
    _seed_v2(b, messages)
    b.set_fork_messages(as_str(m.get("id")) for m in messages)
    last_activity = ""
    idle_seen = False
    for msg in messages:
        kind = as_str(msg.get("type"))
        ts = b.observe(as_mapping(msg.get("time")).get("created"))
        if kind == "model-switched":
            b.set_context(model=model_tuple(msg.get("model")))
        elif kind == "agent-switched":
            b.set_context(role=as_str(msg.get("agent")))
        elif kind == "location-switched":
            b.set_context(cwd=location_dir(msg.get("location")))
        elif kind == "idle":
            idle_seen, last_activity = True, ""
            _settle(b, msg.get("outcome"), normalize_error_info(msg.get("error")))
        elif kind in V2_STEP_TYPES:
            b.begin_message(as_str(msg.get("id")), ts)
            if kind in ("user", "assistant", "compaction"):
                last_activity = later_time(last_activity, ts)
            if kind == "user":
                b.set_status("running")
                content: list[dict[str, Any]] = []
                append_text(content, _text(msg.get("text")))
                content += [part for item in as_maps(msg.get("files")) if (part := file_part(item))]
                b.step("oc-user", ts, "user", content or [{"type": "text", "text": ""}])
                for skill in as_maps(msg.get("skills")):
                    if body := _text(skill.get("text")):
                        b.system_text(
                            "oc-skill",
                            ts,
                            body,
                            message_type="skill",
                            skill_id=as_str(skill.get("id")),
                            skill_name=as_str(skill.get("name")),
                        )
            elif kind == "assistant":
                _v2_assistant(b, msg, ts)
            elif kind == "shell":
                _v2_shell(b, msg, ts)
            elif kind == "compaction":
                _v2_compaction(b, msg, ts)
            else:
                _v2_notice(b, kind, msg, ts)

    # Session.Info is authoritative for the final context and outcome.
    info = b.info
    b.set_context(
        model=model_tuple(info.get("model")),
        role=as_str(info.get("agent")),
        cwd=location_dir(info.get("location")),
    )
    time = as_mapping(info.get("time"))
    busy, idle = _when(time.get("busy")), _when(time.get("idle"))
    if busy and (idle is None or busy > idle):
        b.set_status("running")
    elif info.get("outcome") and not idle_seen:
        # V2.0 has no idle marker, so compare activity with ``time.idle``.
        active = _when(last_activity)
        if active and idle and active > idle:
            b.set_status("running")
        else:
            _settle(b, info.get("outcome"))


def _v1_model(info: Mapping[str, Any]) -> tuple[str, str, str]:
    if info.get("role") == "assistant":
        return model_tuple({k: info.get(k) for k in ("modelID", "providerID", "variant")})
    return model_tuple(info.get("model"))


def _v1_user(b: Builder, parts: Sequence[Mapping[str, Any]], ts: str) -> None:
    """Emit the user's input, followed by any context OpenCode injected alongside it."""
    user: list[dict[str, Any]] = []
    injected: list[dict[str, Any]] = []
    for part in parts:
        kind = part.get("type")
        target = injected if part.get("synthetic") is True else user
        if kind == "text" and part.get("ignored") is not True:
            append_text(target, _text(part.get("text")))
        elif kind == "file" and (media := file_part(part)):
            target.append(media)
        elif kind == "subtask":
            append_text(user, _text(part.get("description")))
            append_text(user, _text(part.get("prompt")))
    if user:
        b.step("oc-user", ts, "user", user)
    if not injected:
        return
    ext = b.extension(message_type="synthetic")
    first = _text(injected[0].get("text"))
    if not user and len(injected) == 1 and (task := _V1_TASK_RESULT.match(first)):
        _task_result(b, ts, "task", task.group(1), first, task.group(2), {}, ext)
    else:
        b.step("oc-synthetic", ts, "system", injected, extensions=ext)


def _translate_v1(b: Builder, messages: Sequence[Mapping[str, Any]]) -> None:
    rows = [(as_mapping(m.get("info")), as_maps(m.get("parts"))) for m in messages]
    b.set_fork_messages(as_str(info.get("id")) for info, _ in rows)
    parents = {as_str(info.get("id")): parts for info, parts in rows if info.get("role") == "user"}
    first = next((info for info, _ in rows if _v1_model(info)[0]), {})
    first_cwd = next(
        (cwd for info, _ in rows if (cwd := as_str(as_mapping(info.get("path")).get("cwd")))), ""
    )
    b.set_context(
        model=_v1_model(first),
        role=as_str(first.get("agent")) or as_str(first.get("mode")),
        cwd=first_cwd,
    )

    for info, parts in rows:
        time, mid = as_mapping(info.get("time")), as_str(info.get("id"))
        ts = b.observe(time.get("created"))
        role = info.get("role")
        if role == "user":
            b.set_context(model=_v1_model(info), role=as_str(info.get("agent")))
            b.begin_message(mid, ts)
            if _is_v1_shell(parts) or _compaction_part(parts) is not None:
                continue
            b.set_status("running")
            _v1_user(b, parts, ts)
            continue
        if role != "assistant":
            continue

        created, completed = time.get("created"), time.get("completed")
        end_ts = b.observe(completed)
        error = normalize_error_info(info.get("error"))
        finish = next((p for p in reversed(parts) if p.get("type") == "step-finish"), {})
        starts = sum(p.get("type") == "step-start" for p in parts)
        turn = Turn(b, ts)
        parent_parts = parents.get(as_str(info.get("parentID")), [])

        if info.get("summary") is True:
            b.begin_message(mid, ts)
            marker = _compaction_part(parent_parts) or {}
            for part in parts:
                turn.add(part)
            if not end_ts and error is None:
                b.set_status("running")
                continue
            failed = error is not None or info.get("finish") == "error"
            b.compaction(
                ts,
                end_ts=end_ts,
                manual=marker.get("auto") is False,
                summary="\n".join(p["text"] for p in turn.content if p.get("type") == "text"),
                keep_id=as_str(marker.get("tail_start_id")),
                model=_v1_model(info),
                metrics=_metrics(
                    b, info, duration=duration_ms(created, completed), retry_count=turn.retries
                ),
                error=error,
                failed=failed,
            )
            continue

        b.set_context(cwd=as_str(as_mapping(info.get("path")).get("cwd")))
        b.begin_message(mid, ts)
        tool = next((p for p in parts if p.get("type") == "tool"), None)
        if (
            not starts
            and tool is not None
            and (
                _is_v1_shell(parent_parts) or any(p.get("type") == "subtask" for p in parent_parts)
            )
        ):
            _user_tool(b, tool, ts, end_ts)
            if any(p.get("type") == "subtask" and p.get("command") for p in parent_parts):
                b.set_status("running")
            else:
                b.set_status(None if end_ts else "running")
            continue

        model = _v1_model(info)
        agent = as_str(info.get("agent")) or as_str(info.get("mode"))
        b.set_context(model=model, role=agent)
        for part in parts:
            turn.add(part)
        metrics = _metrics(
            b,
            info if end_ts or error or finish else {},
            settled=bool(end_ts) or error is not None,
            duration=duration_ms(created, _inference_end(parts, completed)),
            retry_count=max(turn.retries, starts - 1),
        )
        reason = info.get("finish") or finish.get("reason")
        b.agent_step(
            turn,
            message_id=mid,
            end_ts=end_ts,
            role=agent,
            model=model,
            finish=reason,
            error=error,
            metrics=metrics,
            response_id=_v1_step_start_id(parts),
        )
        if b.status is None and (not end_ts or reason == "tool-calls"):
            b.set_status("running")

    b.set_context(
        model=model_tuple(b.info.get("model")),
        role=as_str(b.info.get("agent")),
        cwd=as_str(b.info.get("directory")),
    )


def _is_v1_shell(parts: Sequence[Mapping[str, Any]]) -> bool:
    return any(p.get("synthetic") is True and p.get("text") == _V1_USER_SHELL for p in parts)


def _compaction_part(parts: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    return next((p for p in parts if p.get("type") == "compaction"), None)


def _v1_step_start_id(parts: Sequence[Mapping[str, Any]]) -> str:
    """Return the first V1 ``step-start`` bracket id, the OpenCode inference bracket."""
    for part in parts:
        if part.get("type") == "step-start" and (pid := as_str(part.get("id"))):
            return pid
    return ""


@dataclass
class _RunMessage:
    id: str
    start: str
    end: str = ""
    parts: dict[str, dict[str, Any]] = field(default_factory=dict)
    finish: Mapping[str, Any] | None = None
    error: dict[str, Any] | None = None
    retries: int = 0
    starts: int = 0
    start_id: str = ""
    synthetic: bool = False

    def finish_failed(self) -> bool:
        return self.finish is None or self.finish.get("reason") == "error"

    def takes_error(self) -> bool:
        return self.error is None and not self.synthetic and self.finish_failed()

    def add(self, part: Mapping[str, Any]) -> None:
        key = as_str(part.get("partID")) or as_str(part.get("id")) or f"#{len(self.parts)}"
        kind = as_str(part.get("type"))
        prefix = f"prt_{self.id.removeprefix('msg_')}_{kind}-"
        ordinal = key.removeprefix(prefix)
        if (
            kind == "text"
            and key.startswith(prefix)
            and ordinal.isascii()
            and ordinal.isdigit()
            and len(ordinal) < 9
        ):
            # V2 reconciliation appends the unprinted rest of an earlier text part.
            same = [p for p in self.parts.values() if p.get("type") == "text"]
            if int(ordinal) < len(same):
                prev = same[int(ordinal)]
                prev["text"] = _text(prev.get("text")) + _text(part.get("text"))
                return
        self.parts[key] = dict(part)

    def ordered(self) -> list[dict[str, Any]]:
        parts = list(self.parts.values())
        timed = [(t, i) for i, p in enumerate(parts) if (t := _part_start(p)) is not None]
        return [parts[i] for _, i in sorted(timed)] if len(timed) == len(parts) else parts


def _run_error(b: Builder, ts: str, err: dict[str, Any]) -> None:
    b.header(ts)
    b.record_error(err)
    b.step(
        "oc-error",
        ts,
        "system",
        [{"type": "text", "text": as_str(err.get("message"))}],
        error=err,
        stop_reason=error_stop_reason(err),
    )


def _translate_run(b: Builder, events: Sequence[Mapping[str, Any]]) -> None:
    """Group run events by message, since parts of one message can arrive late."""
    v1_run = b.schema == "v1"
    messages: dict[str, _RunMessage] = {}
    current: _RunMessage | None = None
    retrying: _RunMessage | None = None
    errors: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    for ev in events:
        kind, ts = ev.get("type"), b.observe(ev.get("timestamp"))
        part = as_mapping(ev.get("part"))
        mid = as_str(part.get("messageID")) or as_str(ev.get("messageID"))
        if kind == "background_wait":
            continue
        if kind == "error":
            err = normalize_error_info(ev.get("error")) or {"message": "OpenCode run failed"}
            if current is not None and current.takes_error():
                current.error, current.end = err, later_time(current.end, ts)
            else:
                errors.setdefault(current.id if current else "", []).append((ts, err))
            continue
        if (msg := messages.get(mid)) is None:
            msg = messages[mid] = _RunMessage(mid, ts)
            if retrying is not None and retrying.finish_failed():
                # V2 may retry on a fresh assistant message.
                msg.retries, retrying.retries = retrying.retries, 0
                if not retrying.parts and retrying.finish is None and retrying.error is None:
                    messages.pop(retrying.id)
                    msg.start = retrying.start
                retrying = None
            current = msg
        if kind == "retry":
            msg.retries = max(msg.retries, _v2_retries(ev.get("attempt")))
            retrying, current = msg, msg
            continue
        if retrying is msg:
            retrying = None
        msg.end = later_time(msg.end, ts)
        if kind == "step_start":
            msg.starts += 1
            if ts and (not msg.start or later_time(ts, msg.start) == msg.start):
                msg.start = ts
            if v1_run and not msg.start_id and (pid := as_str(part.get("id"))):
                msg.start_id = pid
        elif kind == "step_finish":
            msg.finish = part
        else:
            msg.synthetic = msg.synthetic or part.get("synthetic") is True
            msg.add(part)

    for ts, err in errors.get("", []):
        _run_error(b, ts, err)
    for msg in messages.values():
        _emit_run_message(b, msg)
        for ts, err in errors.get(msg.id, []):
            _run_error(b, ts, err)


def _emit_run_message(b: Builder, msg: _RunMessage) -> None:
    parts = msg.ordered()
    if msg.synthetic:
        b.header(msg.start)
        for p in parts:
            if text := _text(p.get("text")):
                b.system_text("oc-synthetic", msg.start, text, message_type="synthetic")
        return
    start = msg.start
    if (first := min((t for p in parts if (t := _part_start(p))), default=None)) is not None:
        earliest = format_iso(first)
        if later_time(earliest, start) == start:
            start = earliest
    b.header(start)
    turn = Turn(b, start)
    for p in parts:
        turn.add(p)
    finish = msg.finish or {}
    settled = msg.finish is not None or msg.error is not None
    reason = finish.get("reason")
    metrics = _metrics(
        b,
        finish,
        settled=settled,
        duration=duration_ms(start, _inference_end(parts, msg.end)) if settled else None,
        retry_count=max(msg.retries, msg.starts - 1),
    )
    b.agent_step(
        turn,
        message_id=msg.id,
        end_ts=msg.end,
        finish=reason,
        error=msg.error,
        metrics=metrics,
        response_id=msg.start_id,
    )
    if b.status is None and (not settled or reason == "tool-calls"):
        b.set_status("running")


def translate_opencode_session_to_atif_events(
    payload: OpenCodeSessionPayload,
    *,
    session_id: str = "",
    trajectory_id: str = "",
) -> list[dict[str, Any]]:
    """Translate a normalized :class:`OpenCodeSessionPayload` into ATIF v2.0 event dicts."""
    raw_id = as_str(payload.info.get("id"))
    sid = (
        session_id.strip()
        or payload.root_id
        or as_str(payload.info.get("parentID"))
        or raw_id
        or fallback_id(
            "opencode",
            {"info": payload.info, "messages": payload.messages[:4], "events": payload.events[:4]},
        )
    )
    b = Builder(
        session_id=sid,
        trajectory_id=trajectory_id.strip() or raw_id or sid,
        info=payload.info,
        schema=payload.schema_version,
        source=payload.source,
        vcs=payload.vcs,
        parent_action_id=payload.parent_action_id,
    )
    if payload.source == "run_log":
        _translate_run(b, payload.events)
    elif payload.schema_version == "v1":
        _translate_v1(b, payload.messages)
    else:
        _translate_v2(b, payload.messages)
    return b.finalize()


def child_action_ids(events: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Map child session IDs to the parent action that launched them."""
    found: dict[str, str] = {}
    for rec in events:
        for action in as_seq(as_mapping(rec["event"].get("step")).get("actions")):
            sub = as_mapping(as_mapping(action.get("canonical")).get("subagent"))
            if child := as_str(sub.get("trajectory_id")):
                found.setdefault(child, action["action_id"])
    return found


def _link_parent_action(
    events: list[dict[str, Any]], actions: Mapping[tuple[str, str], str]
) -> list[dict[str, Any]]:
    if not events:
        return events
    header = events[0]["event"]["trajectory"]
    key = (header.get("parent_trajectory_id", ""), events[0]["trajectory_id"])
    if aid := actions.get(key):
        header["parent_action_id"] = aid
    return events


def iter_translate_opencode_payloads(
    payloads: Iterable[OpenCodeSessionPayload],
    *,
    session_id: str = "",
    trajectory_id: str = "",
) -> Iterator[dict[str, Any]]:
    """Translate OpenCode payloads as they arrive, linking children once parents are known."""
    incoming = iter(payloads)
    first = next(incoming, None)
    if first is None:
        return
    second = next(incoming, None)
    if second is None:
        yield from translate_opencode_session_to_atif_events(
            first, session_id=session_id, trajectory_id=trajectory_id
        )
        return

    parents: dict[str, str] = {}
    translated_ids: set[str] = set()
    actions: dict[tuple[str, str], str] = {}
    queued: deque[tuple[OpenCodeSessionPayload, list[dict[str, Any]] | None]] = deque()

    def remember(payload: OpenCodeSessionPayload) -> None:
        pid = as_str(payload.info.get("id"))
        parents.setdefault(pid, as_str(payload.info.get("parentID")))
        queued.append((payload, None))

    def chain_ready(payload: OpenCodeSessionPayload) -> bool:
        current = as_str(payload.info.get("id"))
        walked = {current}
        while parent := parents.get(current):
            if parent not in parents:
                return False
            if parent in walked:
                return True
            walked.add(parent)
            current = parent
        declared = as_str(payload.info.get("parentID"))
        return not declared or declared in parents

    def translate_one(payload: OpenCodeSessionPayload) -> list[dict[str, Any]]:
        payload.root_id = root_session_id(
            as_str(payload.info.get("id")), lambda sid: parents.get(sid, "")
        )
        events = translate_opencode_session_to_atif_events(payload, session_id=session_id)
        translated_ids.add(as_str(payload.info.get("id")))
        if events:
            tid = events[0]["trajectory_id"]
            actions.update({(tid, child): aid for child, aid in child_action_ids(events).items()})
        return events

    def flush(*, eof: bool) -> Iterator[dict[str, Any]]:
        progressed = True
        while progressed:
            progressed = False
            for index, (payload, events) in enumerate(queued):
                parent = as_str(payload.info.get("parentID"))
                if events is None and (
                    eof or (chain_ready(payload) and (not parent or parent in translated_ids))
                ):
                    queued[index] = (payload, translate_one(payload))
                    progressed = True
        while queued and queued[0][1] is not None:
            _, events = queued.popleft()
            yield from _link_parent_action(events or [], actions)

    remember(first)
    remember(second)
    yield from flush(eof=False)
    for payload in incoming:
        remember(payload)
        yield from flush(eof=False)
    yield from flush(eof=True)


def translate_opencode_to_atif_events(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
) -> list[dict[str, Any]]:
    """Parse and translate an OpenCode export JSON, export JSONL, or run JSONL into ATIF events."""
    return list(
        iter_translate_opencode_payloads(
            parse_opencode_stream(raw), session_id=session_id, trajectory_id=trajectory_id
        )
    )


__all__ = [
    "AGENT_NAME",
    "OPENCODE_EXT_NAMESPACE",
    "V2_STEP_TYPES",
    "child_action_ids",
    "iter_translate_opencode_payloads",
    "translate_opencode_session_to_atif_events",
    "translate_opencode_to_atif_events",
]

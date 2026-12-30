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

"""ATIF-E event builder for OpenCode sessions."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from atif.adapters._common._helpers import format_iso, parse_iso_time
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import parse_non_negative_float, parse_tool_args

from .actions import SHELL_TOOLS, normalize_opencode_action
from .norm import (
    append_reasoning,
    append_text,
    as_mapping,
    as_seq,
    as_str,
    build_environment,
    error_stop_reason,
    is_legacy_inclusive_output,
    later_time,
    metadata_failure,
    model_meta,
    model_tuple,
    nn_int,
    normalize_error_info,
    normalize_stop_reason,
    status_for_error,
    tool_approval,
    tool_output,
)
from .parser import SchemaVersion, SessionSource

AGENT_NAME = "opencode"
OPENCODE_EXT_NAMESPACE = "ai.opencode"

type Model = tuple[str, str, str]
NO_MODEL: Model = ("", "", "")
_BACKGROUND_TOOLS = frozenset(
    {"execute", "generate_image", "generate_video", "experimental_image_generate"}
)
_FORK_COPY_ID = re.compile(r"^msg_[0-9A-Za-z]{20,}_\d+$")


def _detached_task(tool: str, meta: Mapping[str, Any], canon: Mapping[str, Any] | None) -> str:
    if tool in SHELL_TOOLS and meta.get("status") == "running":
        return as_str(meta.get("shellID"))
    if tool in _BACKGROUND_TOOLS:
        return as_str(meta.get("jobID"))
    if tool in ("subagent", "task") and (meta.get("status") == "running" or meta.get("background")):
        return as_str(as_mapping(as_mapping(canon).get("subagent")).get("trajectory_id"))
    return ""


class Turn:
    """Content, actions, and retries collected for one OpenCode assistant message."""

    def __init__(self, builder: Builder, ts: str) -> None:
        self.builder, self.ts = builder, ts
        self.content: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.results: list[dict[str, Any]] = []
        self.retries = 0
        self.patches: list[dict[str, Any]] = []

    def add(self, part: Mapping[str, Any]) -> None:
        kind = part.get("type")
        if kind == "text":
            if part.get("ignored") is not True and isinstance(part.get("text"), str):
                append_text(self.content, part["text"])
        elif kind == "reasoning":
            append_reasoning(self.content, part)
        elif kind == "tool":
            self._add_tool(part)
        elif kind == "patch":
            files = [f for f in as_seq(part.get("files")) if isinstance(f, str)]
            self.patches.append({"hash": as_str(part.get("hash")), "files": files})
        elif kind == "retry":
            self.retries = max(self.retries, nn_int(part.get("attempt")) or 0)

    def _add_tool(self, part: Mapping[str, Any]) -> None:
        name = as_str(part.get("name")) or as_str(part.get("tool"))
        if not name:
            return
        state = as_mapping(part.get("state"))
        enveloped = "partID" in part
        envelope = as_mapping(state.get("metadata")) if enveloped else {}
        meta = (
            as_mapping(envelope.get("metadata")) if enveloped else as_mapping(state.get("metadata"))
        )
        provider = (
            part.get("executed") is True
            or as_mapping(part.get("metadata")).get("providerExecuted") is True
            or as_mapping(envelope.get("providerResult")).get("executed") is True
        )
        top, inner = as_mapping(part.get("time")), as_mapping(state.get("time"))
        decl, result = self.builder.tool_action(
            call_id=as_str(part.get("callID")) or as_str(part.get("id")),
            name=name,
            args=parse_tool_args(state.get("input")),
            status=as_str(state.get("status")),
            start=top.get("ran") or top.get("created") or inner.get("start"),
            end=top.get("completed") or inner.get("end"),
            fallback=self.ts,
            meta=meta,
            output=tool_output(state, enveloped=enveloped),
            error=state.get("error"),
        )
        if provider:
            decl["executor"] = "provider"
        self.content.append({"type": "action", "action_id": decl["action_id"]})
        self.actions.append(decl)
        if result is not None:
            self.results.append(result)


class Builder:
    """Deterministic ATIF-E event builder for a single OpenCode session."""

    def __init__(
        self,
        *,
        session_id: str,
        trajectory_id: str,
        info: Mapping[str, Any],
        schema: SchemaVersion,
        source: SessionSource = "session_export",
        vcs: Mapping[str, Any] | None = None,
        parent_action_id: str = "",
    ) -> None:
        self.session_id, self.trajectory_id, self.info, self.schema, self.source = (
            session_id,
            trajectory_id,
            info,
            schema,
            source,
        )
        self.vcs, self.parent_action_id = vcs, parent_action_id
        self.version = as_str(info.get("version"))
        self.legacy_output = is_legacy_inclusive_output(self.version) if schema == "v1" else None
        self.cwd = location_dir(info.get("location")) or as_str(info.get("directory"))
        self.role = as_str(info.get("agent"))
        self.model: Model = model_tuple(info.get("model"))
        self.header_role, self.header_model, self.header_cwd = "", NO_MODEL, ""
        self.events: list[dict[str, Any]] = []
        self.max_ts = ""
        self._max_dt: datetime | None = None
        self._header_ext: dict[str, Any] = {}
        self._action_ids: set[str] = set()
        self._window: list[str] = []
        self._message_start: dict[str, int] = {}
        self.status: str | None = None
        self.error: dict[str, Any] | None = None
        self._copied = False
        self.attributed_cost = 0.0
        fork = as_mapping(info.get("fork"))
        self._fork_origin = as_str(fork.get("sessionID"))
        self._fork_boundary_id = as_str(as_mapping(fork.get("boundary")).get("messageID"))
        self._copied_ids: set[str] | None = None
        self._fork_created_dt = parse_iso_time(as_mapping(info.get("time")).get("created"))

    def observe(self, raw: Any) -> str:
        if not raw or (dt := parse_iso_time(raw)) is None:
            return ""
        ts = format_iso(dt)
        if self._max_dt is None or dt >= self._max_dt:
            self._max_dt, self.max_ts = dt, ts
        return ts

    def emit(self, prefix: str, ts: str, *, response_id: str | None = None, **payload: Any) -> None:
        if "step" in payload:
            step = payload["step"]
            if self._copied and self._fork_origin and self._fork_origin != self.trajectory_id:
                step["original_trajectory_id"] = self._fork_origin
                step["original_trajectory_reason"] = "fork"
            if not self._copied:
                metrics = as_mapping(step.get("metrics"))
                if (cost := parse_non_negative_float(metrics.get("cost_usd"))) is not None:
                    self.attributed_cost += cost
        event_id = f"{prefix}-{len(self.events) + 1}"
        rec = make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=event_id,
            timestamp=ts or self.max_ts,
            response_id=response_id,
            **payload,
        )
        self.events.append(rec)
        if "step" in payload:
            self._window.append(event_id)

    def header(self, ts: str) -> None:
        if self.events:
            return
        info = self.info
        agent: dict[str, Any] = {"name": AGENT_NAME}
        if self.version:
            agent["version"] = self.version
        if self.role:
            agent["role"] = self.role
        if self.model[0]:
            agent["model"] = model_meta(self.model)
        ext: dict[str, Any] = {"schema_version": self.schema, "source": self.source}
        share = as_str(as_mapping(info.get("share")).get("url"))
        for key, val in (
            ("project_id", as_str(info.get("projectID"))),
            ("slug", as_str(info.get("slug"))),
            ("share_url", share),
            ("subpath", as_str(info.get("subpath")) or as_str(info.get("path"))),
        ):
            if val:
                ext[key] = val
        fork = as_mapping(info.get("fork"))
        if boundary := as_mapping(fork.get("boundary")):
            ext["fork_boundary"] = dict(boundary)
        self._header_ext = ext
        patch: dict[str, Any] = {"agent": agent, "extensions": {OPENCODE_EXT_NAMESPACE: ext}}
        if title := as_str(info.get("title")):
            patch["title"] = title
        if env := self._environment():
            patch["environments"] = [env]
        if (parent := as_str(info.get("parentID"))) and parent != self.trajectory_id:
            patch["parent_trajectory_id"], patch["parent_reason"] = parent, "subagent"
            if self.parent_action_id:
                patch["parent_action_id"] = self.parent_action_id
        elif (origin := as_str(fork.get("sessionID"))) and origin != self.trajectory_id:
            patch["parent_trajectory_id"], patch["parent_reason"] = origin, "fork"
        self.header_role, self.header_model, self.header_cwd = self.role, self.model, self.cwd
        self.emit("oc-init", ts, trajectory=patch)

    def _environment(self) -> dict[str, Any] | None:
        root = as_str(as_mapping(self.vcs).get("root_dir")).replace("\\", "/").rstrip("/")
        cwd = self.cwd.replace("\\", "/")
        inside = not (root and cwd) or cwd == root or cwd.startswith(f"{root}/")
        return build_environment(self.cwd, self.vcs if inside else None)

    def set_fork_messages(self, message_ids: Iterable[str]) -> None:
        """Use ``info.fork.boundary.messageID`` to mark copied prefix when present."""
        if not self._fork_boundary_id or not self._fork_origin:
            return
        seen: list[str] = []
        for mid in message_ids:
            if mid:
                seen.append(mid)
                if mid == self._fork_boundary_id:
                    self._copied_ids = set(seen)
                    return

    def begin_message(self, message_id: str, ts: str) -> None:
        self.header(ts)
        self._copied = self._is_copied_fork_message(message_id, ts)
        if message_id:
            self._message_start[message_id] = len(self._window)

    def _is_copied_fork_message(self, message_id: str, ts: str) -> bool:
        if not self._fork_origin or self._fork_origin == self.trajectory_id:
            return False
        if self._copied_ids is not None:
            return message_id in self._copied_ids
        if message_id and _FORK_COPY_ID.match(message_id):
            return True
        if ts and self._fork_created_dt is not None and (ts_dt := parse_iso_time(ts)) is not None:
            return ts_dt < self._fork_created_dt
        return False

    def set_context(self, *, model: Model = NO_MODEL, role: str = "", cwd: str = "") -> None:
        """Track the active model, agent, and working directory."""
        if model[0]:
            self.model = model
        if role:
            self.role = role
        if cwd:
            self.cwd = cwd

    def set_status(self, status: str | None, error: dict[str, Any] | None = None) -> None:
        self.status = status
        self.error = error if status not in (None, "completed", "running") else None

    def record_error(self, error: dict[str, Any], status: str | None = None) -> None:
        derived = status_for_error(error)
        if status in (None, "failed"):
            status = derived
        self.set_status(status, error)

    def step(
        self, prefix: str, ts: str, source: str, content: list[dict[str, Any]], **extra: Any
    ) -> None:
        body: dict[str, Any] = {"source": source}
        if content:
            body["content"] = content
        if ts:
            body["start_time"] = body["end_time"] = ts
        body.update({k: v for k, v in extra.items() if v})
        self.emit(prefix, ts, step=body)

    def extension(self, **data: Any) -> dict[str, Any]:
        return {OPENCODE_EXT_NAMESPACE: {k: v for k, v in data.items() if v}}

    def system_text(self, prefix: str, ts: str, text: str, **ext: Any) -> None:
        self.step(
            prefix, ts, "system", [{"type": "text", "text": text}], extensions=self.extension(**ext)
        )

    def action_id(self, call_id: str = "") -> str:
        base = call_id or f"oc-call-{len(self._action_ids) + 1}"
        action_id, n = base, 1
        while action_id in self._action_ids:
            n += 1
            action_id = f"{base}#{n}"
        self._action_ids.add(action_id)
        return action_id

    def tool_action(
        self,
        *,
        call_id: str,
        name: str,
        args: dict[str, Any],
        status: str,
        start: Any,
        end: Any,
        fallback: str,
        meta: Mapping[str, Any],
        output: list[dict[str, Any]],
        error: Any = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        action_id = self.action_id(call_id)

        tool = name.lower()
        start_ts = self.observe(start) or fallback
        err = normalize_error_info(error) if status == "error" else None
        text = "\n".join(p["text"] for p in output if "text" in p)
        canon = normalize_opencode_action(
            name,
            args,
            cwd=self.cwd,
            metadata=meta,
            output_text=text or as_str(as_mapping(err).get("message")),
            session_id=as_str(self.info.get("id")),
        )
        decl: dict[str, Any] = {
            "action_id": action_id,
            "type": "user_interaction" if tool == "question" else "tool",
            "name": name,
            "arguments": args,
        }
        if canon is not None:
            decl["canonical"] = canon
        if status == "completed" and (task := _detached_task(tool, meta, canon)):
            decl["task_detached"], decl["task_id"] = True, task
        if start_ts:
            decl["start_time"] = start_ts
        if status not in ("completed", "error"):
            return decl, None

        end_ts = later_time(start_ts, self.observe(end))
        result: dict[str, Any] = {"action_id": action_id}
        if output:
            result["output"] = output
        if status == "error":
            err = err or {"message": "Tool execution failed"}
            result["errored"], result["error"] = True, err
            if approval := tool_approval(err, end_ts):
                result["approval"] = approval
        elif (tool in SHELL_TOOLS or tool == "execute") and (
            failure := metadata_failure(meta, text)
        ):
            result["errored"], result["error"] = True, {"message": failure}
        elif not (tool in SHELL_TOOLS and meta.get("exit", 0) is None):
            result["errored"] = False
        if end_ts:
            result["end_time"] = end_ts
        return decl, result

    def finish_tools(self, results: Iterable[dict[str, Any]]) -> None:
        for result in results:
            self.emit("oc-tool", result.get("end_time", ""), action=result)

    def agent_step(
        self,
        turn: Turn,
        *,
        message_id: str,
        end_ts: str = "",
        role: str = "",
        model: Model = NO_MODEL,
        finish: Any = None,
        error: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        snapshot: Mapping[str, Any] | None = None,
        response_id: str = "",
    ) -> None:
        stop = normalize_stop_reason(finish, error, has_tools=bool(turn.actions))
        if not (turn.content or error or metrics or stop):
            return
        body: dict[str, Any] = {"source": "agent"}
        if model[0]:
            body["model"] = model_meta(model)
        if turn.content:
            body["content"] = turn.content
        if turn.actions:
            body["actions"] = turn.actions
        if error is not None:
            body["error"] = error
            self.record_error(error)
        else:
            self.set_status(None)
        if stop:
            body["stop_reason"] = stop
        if metrics:
            body["metrics"] = metrics
        if turn.ts:
            body["start_time"] = turn.ts
        if end_ts:
            body["end_time"] = later_time(turn.ts, end_ts)
        ext = self.extension(
            agent=role if role != self.header_role else "",
            patches=turn.patches,
            snapshot=dict(snapshot) if snapshot and snapshot.get("files") else None,
        )[OPENCODE_EXT_NAMESPACE]
        if ext:
            body["extensions"] = {OPENCODE_EXT_NAMESPACE: ext}
        self.emit(
            "oc-agent",
            turn.ts,
            response_id=response_id or message_id or f"oc-turn-{len(self.events) + 1}",
            step=body,
        )
        self.finish_tools(turn.results)

    def compaction(
        self,
        ts: str,
        *,
        end_ts: str = "",
        manual: bool,
        summary: str = "",
        keep_id: str = "",
        model: Model = NO_MODEL,
        metrics: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        failed: bool = False,
        recent: str = "",
        provider_window: Any = None,
    ) -> None:
        self.header(ts)
        comp: dict[str, Any] = {"trigger": "manual" if manual else "limit"}
        content: list[dict[str, Any]] = []
        extra: dict[str, Any] = {"compaction": comp, "metrics": metrics}
        if end_ts:
            extra["end_time"] = later_time(ts, end_ts)
        if model[0]:
            extra["model"] = model_meta(model)
        if failed:
            extra["error"] = error or {"message": "Compaction failed"}
            extra["stop_reason"] = error_stop_reason(extra["error"])
        else:
            # Steps from ``keep_id`` onward survive the compaction verbatim.
            cut = self._message_start.get(keep_id, len(self._window))
            comp["boundary"] = "replace"
            if cut:
                comp["event_id_start"], comp["event_id_end"] = (
                    self._window[0],
                    self._window[cut - 1],
                )
            self._window = self._window[cut:]
            self._message_start = {k: v - cut for k, v in self._message_start.items() if v >= cut}
            if summary:
                comp["summary"] = summary
                append_text(content, summary)
            append_text(content, recent)
            if provider_window:
                comp["extensions"] = self.extension(provider_window=provider_window)
        self.step("oc-compact", ts, "system", content, **extra)
        if failed:
            self.record_error(extra["error"])

    def finalize(self) -> list[dict[str, Any]]:
        if len(self.events) <= 1:
            return []
        patch: dict[str, Any] = {}
        agent: dict[str, Any] = {}
        # A model patch without a provider merges onto the previous provider, so skip it.
        loses_provider = bool(self.header_model[1]) and not self.model[1]
        if self.model[0] and self.model != self.header_model and not loses_provider:
            meta = model_meta(self.model)
            if self.header_model[2] and not self.model[2]:
                meta["parameters"] = {}
            agent["model"] = meta
        if self.role and self.role != self.header_role:
            agent["role"] = self.role
        if agent:
            patch["agent"] = agent
        if self.cwd and self.cwd != self.header_cwd:
            patch["environments"] = [self._environment()]
        patch["status"] = self.status or "completed"
        if self.error is not None:
            patch["error"] = self.error
        if (session_cost := parse_non_negative_float(self.info.get("cost"))) is not None:
            residual = round(session_cost - self.attributed_cost, 10)
            if residual > 1e-9:
                patch["extensions"] = {
                    OPENCODE_EXT_NAMESPACE: {**self._header_ext, "unattributed_cost_usd": residual}
                }
        self.emit("oc-end", self.max_ts, trajectory=patch)
        return self.events


def location_dir(location: Any) -> str:
    """Return the directory of a V2 ``Location.Ref``."""
    return as_str(as_mapping(location).get("directory"))

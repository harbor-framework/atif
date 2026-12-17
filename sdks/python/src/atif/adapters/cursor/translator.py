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

"""Cursor `agent-transcripts/<uuid>.jsonl` -> ATIF v2.0 EventStream & Bundle translator."""

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from atif.adapters._common import consolidate_events
from atif.adapters._common._helpers import normalize_timestamp, utc_now_rfc3339
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event

from .blocks import (
    build_cursor_assistant_block,
    build_cursor_tool_result_action,
    collect_cursor_parts,
    map_cursor_stop_reason,
    non_empty_str,
)
from .meta import _ts_ge, derive_cursor_ids, ensure_cursor_header, handle_cursor_meta_or_control
from .norm import DEFAULT_MAX_LINE_BYTES, coerce_cursor_text, derive_cursor_session_id

if TYPE_CHECKING:
    from atif.v2 import AtifTrajectoriesDocument, TrajectoryWithSteps

logger = logging.getLogger(__name__)


def _apply_ts(ev: dict[str, Any], ts: str) -> None:
    ev["event"]["timestamp"] = ts
    act = ev["event"].get("action")
    if isinstance(act, dict) and not act.get("end_time"):
        act["end_time"] = ts
    step = ev["event"].get("step")
    if isinstance(step, dict):
        for s_act in step.get("actions") or ():
            if isinstance(s_act, dict) and not s_act.get("start_time"):
                s_act["start_time"] = ts


class CursorTranslator:
    """Stateful translator from Cursor JSONL/JSON transcripts to ATIF v2.0 event records."""

    def __init__(
        self,
        *,
        filename: str = "",
        session_id: str = "",
        trajectory_id: str = "",
        content_hint: str = "",
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self._filename = filename
        sid, tid, ptid, preason, fb_sid = derive_cursor_ids(
            filename=filename,
            session_id=session_id,
            trajectory_id=trajectory_id,
            derive_sid_fn=derive_cursor_session_id,
            content_hint=content_hint,
        )
        self._explicit_sid, self._explicit_tid = (
            bool(session_id.strip()),
            bool(trajectory_id.strip()),
        )
        self._session_id, self._trajectory_id = sid, tid
        self._parent_trajectory_id, self._parent_reason = ptid, preason
        self._sid_from_fallback = fb_sid
        self._max_line_bytes = max_line_bytes
        self._model: str | None = None
        self._cwd: str | None = None
        self._tools: list[dict[str, Any]] | None = None
        self._header_idx: int | None = None
        self._open_agent_idx: int | None = None
        self._first_ts: str | None = None
        self._last_ts: str | None = None
        self._empty_ts_indices: list[int] = []
        self._action_canonical_types: dict[str, str] = {}
        self._unpaired_call_ids: deque[str] = deque()
        self._seen_call_ids: set[str] = set()
        self._active_call_ids: dict[str, deque[str]] = {}
        self._resolved_call_ids: dict[str, str] = {}
        self._has_explicit_status = False
        self._seq = 0
        self._events: list[dict[str, Any]] = []

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _observe_ts(self, raw_ts: Any) -> str:
        norm_ts = normalize_timestamp(raw_ts, fallback="") if raw_ts is not None else ""
        if norm_ts:
            if self._first_ts is None:
                self._first_ts = norm_ts
                for idx in self._empty_ts_indices:
                    _apply_ts(self._events[idx], norm_ts)
                self._empty_ts_indices.clear()
            self._last_ts = norm_ts
            return norm_ts
        return self._last_ts or self._first_ts or ""

    def _push(self, prefix: str, ts: str, **payload: Any) -> int:
        ev = make_atif_event(
            session_id=self._session_id,
            trajectory_id=self._trajectory_id,
            event_id=self._next_id(prefix),
            timestamp=ts,
            **payload,
        )
        has_ts = bool(ts)
        carry_ts = self._last_ts or self._first_ts
        if not has_ts and carry_ts is not None:
            _apply_ts(ev, carry_ts)
            has_ts = True
        idx = len(self._events)
        self._events.append(ev)
        if not has_ts:
            self._empty_ts_indices.append(idx)
        return idx

    def _close_open_agent_step(self) -> None:
        if self._open_agent_idx is None:
            return
        step = self._events[self._open_agent_idx]["event"].get("step")
        if isinstance(step, dict) and "stop_reason" not in step:
            step["stop_reason"] = "completed"
        self._open_agent_idx = None

    def _ensure_header(self, ts: str) -> None:
        ensure_cursor_header(self, ts)

    def _emit_tool_result(
        self, block: Mapping[str, Any], ts: str, *, fallback_obj: Mapping[str, Any] | None = None
    ) -> None:
        act = build_cursor_tool_result_action(
            block,
            self._action_canonical_types,
            fallback_obj=fallback_obj,
            unpaired_call_ids=self._unpaired_call_ids,
            active_call_ids=self._active_call_ids,
            resolved_call_ids=self._resolved_call_ids,
            seen_call_ids=self._seen_call_ids,
        )
        if act is not None:
            eff_ts = ts or self._last_ts or self._first_ts or ""
            if eff_ts:
                act["end_time"] = eff_ts
            self._ensure_header(ts)
            self._push("cur-tr", ts, action=act)

    def _handle_user(self, msg: Mapping[str, Any], ts: str) -> None:
        parts = collect_cursor_parts(
            msg.get("content"), on_tool_result=lambda b: self._emit_tool_result(b, ts)
        )
        if parts:
            self._close_open_agent_step()
            self._ensure_header(ts)
            self._push("cur-u", ts, step={"source": "user", "content": parts})

    def _handle_system(self, msg: Mapping[str, Any], ts: str) -> None:
        parts = collect_cursor_parts(msg.get("content"))
        if parts:
            self._close_open_agent_step()
            self._ensure_header(ts)
            self._push("cur-s", ts, step={"source": "system", "content": parts})

    def _handle_tool(self, obj: Mapping[str, Any], msg: Mapping[str, Any], ts: str) -> None:
        raw_content = msg.get("content")
        if isinstance(raw_content, list):
            tr_blocks = [
                b
                for b in raw_content
                if isinstance(b, Mapping)
                and str(b.get("type") or "").strip().lower() == "tool_result"
            ]
            if tr_blocks:
                block_fb: Mapping[str, Any] = obj
                if msg is not obj:
                    merged = dict(obj)
                    for key in (
                        "tool_use_id",
                        "tool_call_id",
                        "name",
                        "tool_name",
                        "is_error",
                        "exit_code",
                        "exitCode",
                    ):
                        if msg.get(key) is not None:
                            merged[key] = msg[key]
                    if str(msg.get("type") or "").strip().lower() == "message":
                        merged["type"] = "message"
                    elif msg.get("id") is not None:
                        merged["id"] = msg["id"]
                        merged.pop("type", None)
                    block_fb = merged
                for block in tr_blocks:
                    self._emit_tool_result(block, ts, fallback_obj=block_fb)
                return
        self._emit_tool_result(msg, ts, fallback_obj=obj)

    def _handle_assistant(self, obj: Mapping[str, Any], msg: Mapping[str, Any], ts: str) -> None:
        step_model = non_empty_str(msg, "model") or non_empty_str(obj, "model")
        if self._model is None and step_model is not None:
            self._model = step_model

        content: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        raw_content = msg.get("content")
        if isinstance(raw_content, str):
            if raw_content.strip():
                content.append({"text": raw_content})
        elif isinstance(raw_content, list):
            act_ts = ts or self._last_ts or self._first_ts or ""
            for block in raw_content:
                part, act_obj = build_cursor_assistant_block(
                    block,
                    next_call_id=self._next_id,
                    canonicalize_fn=canonicalize_action,
                    action_canonical_types=self._action_canonical_types,
                    cwd=self._cwd or "",
                    timestamp=act_ts,
                    unpaired_call_ids=self._unpaired_call_ids,
                    seen_call_ids=self._seen_call_ids,
                    active_call_ids=self._active_call_ids,
                    resolved_call_ids=self._resolved_call_ids,
                )
                if part is not None:
                    content.append(part)
                if act_obj is not None:
                    actions.append(act_obj)

        explicit_stop = map_cursor_stop_reason(obj, msg)
        if explicit_stop and explicit_stop not in ("completed", "tools"):
            stop_reason: str | None = explicit_stop
        elif actions:
            stop_reason = "tools"
        else:
            stop_reason = explicit_stop
        if not content and not actions:
            if not stop_reason:
                return
            self._ensure_header(ts)
            if self._open_agent_idx is not None:
                open_ev = self._events[self._open_agent_idx]["event"]
                open_step = open_ev.get("step")
                if isinstance(open_step, dict) and "stop_reason" not in open_step:
                    open_step["stop_reason"] = stop_reason
                    if step_model and not open_step.get("model"):
                        open_step["model"] = {"name": step_model}
                    eff_ts = ts or self._last_ts or self._first_ts or ""
                    open_ts = str(open_ev.get("timestamp") or "")
                    if eff_ts and _ts_ge(eff_ts, open_ts):
                        open_step["end_time"] = eff_ts
                    self._open_agent_idx = None
                    return
                self._open_agent_idx = None
            step_patch: dict[str, Any] = {"source": "agent", "stop_reason": stop_reason}
            if eff_model := (step_model or self._model):
                step_patch["model"] = {"name": eff_model}
            elif eff_ts := (ts or self._last_ts or self._first_ts):
                step_patch["start_time"] = eff_ts
                step_patch["end_time"] = eff_ts
            else:
                step_patch["agent_name"] = "cursor"
            self._push("cur-a", ts, step=step_patch)
            return
        self._ensure_header(ts)
        step: dict[str, Any] = {"source": "agent"}
        if eff_model := (step_model or self._model):
            step["model"] = {"name": eff_model}
        if content:
            step["content"] = content
        if actions:
            step["actions"] = actions
        if stop_reason:
            step["stop_reason"] = stop_reason
        idx = self._push("cur-a", ts, step=step)
        self._open_agent_idx = None if stop_reason else idx

    def _feed_object(self, obj: Mapping[str, Any]) -> None:
        raw_ts = obj.get("timestamp") if obj.get("timestamp") is not None else obj.get("created_at")
        ts = self._observe_ts(raw_ts)
        if handle_cursor_meta_or_control(self, obj, ts):
            return
        msg_raw = obj.get("message")
        sts_role = (
            non_empty_str(msg_raw, "role")
            if obj.get("type") == "message" and isinstance(msg_raw, Mapping)
            else None
        )
        role = (non_empty_str(obj, "role") or sts_role or "").lower()
        msg: Mapping[str, Any] | None = (
            msg_raw
            if isinstance(msg_raw, Mapping)
            else (
                obj
                if (
                    (role == "system" and "content" in obj)
                    or (
                        role == "tool"
                        and any(
                            k in obj for k in ("content", "output", "tool_call_id", "tool_use_id")
                        )
                    )
                )
                else None
            )
        )
        if msg is None:
            return
        if role == "user":
            self._handle_user(msg, ts)
        elif role == "assistant":
            self._handle_assistant(obj, msg, ts)
        elif role == "system":
            self._handle_system(msg, ts)
        elif role == "tool":
            self._handle_tool(obj, msg, ts)

    def _finalize_timestamps(self) -> list[dict[str, Any]]:
        self._close_open_agent_step()
        if self._empty_ts_indices:
            fallback_ts = self._first_ts or utc_now_rfc3339()
            for idx in self._empty_ts_indices:
                _apply_ts(self._events[idx], fallback_ts)
            self._empty_ts_indices.clear()
        return list(self._events)

    def _translate_coerced_text(self, coerced: str) -> list[dict[str, Any]]:
        for line_num, raw_line in enumerate(coerced.splitlines(), start=1):
            if len(raw_line.encode("utf-8", errors="ignore")) > self._max_line_bytes:
                logger.warning(
                    "Skipping oversized Cursor line %d in %s",
                    line_num,
                    self._filename or "<memory>",
                )
                continue
            line = raw_line.lstrip("\ufeff") if line_num == 1 else raw_line
            trimmed = line.strip()
            if not trimmed:
                continue
            try:
                obj = json.loads(trimmed)
            except (json.JSONDecodeError, RecursionError):
                continue
            if isinstance(obj, Mapping):
                self._feed_object(obj)
        return self._finalize_timestamps()

    def translate_text(self, text: str) -> list[dict[str, Any]]:
        """Translates a Cursor JSONL or JSON transcript string into ATIF v2.0 EventRecords."""
        coerced = coerce_cursor_text(
            text,
            max_doc_bytes=max(self._max_line_bytes, DEFAULT_MAX_LINE_BYTES),
            filename=self._filename,
        )
        return self._translate_coerced_text(coerced)


def translate_cursor_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    filename: str = "",
    session_id: str = "",
    trajectory_id: str = "",
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
) -> list[dict[str, Any]]:
    """Translates a Cursor JSONL or JSON transcript into validated ATIF v2.0 event records."""
    text = coerce_cursor_text(
        raw_data,
        max_doc_bytes=max(max_line_bytes, DEFAULT_MAX_LINE_BYTES),
        filename=filename,
    )
    return CursorTranslator(
        filename=filename,
        session_id=session_id,
        trajectory_id=trajectory_id,
        content_hint=text,
        max_line_bytes=max_line_bytes,
    )._translate_coerced_text(text)


def translate_cursor(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    filename: str = "",
    session_id: str = "",
    trajectory_id: str = "",
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translates a Cursor JSONL or JSON transcript into a consolidated ATIF v2.0 document.

    Returns an :class:`~atif.v2.AtifTrajectoriesDocument` when ``bundle=True``, or
    a single :class:`~atif.v2.TrajectoryWithSteps` when ``bundle=False``.
    """
    events = translate_cursor_to_atif_events(
        raw_data,
        filename=filename,
        session_id=session_id,
        trajectory_id=trajectory_id,
        max_line_bytes=max_line_bytes,
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)

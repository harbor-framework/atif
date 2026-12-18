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

"""Cursor session metadata, STS-v3 detection, tool catalog, and subagent lineage helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import extract_last_uuid

from .blocks import non_empty_str

_CURSOR_STS_ROLES = frozenset({"user", "assistant", "system", "tool"})
_TURN_ENDED_MAP: dict[str, tuple[str, str]] = {
    "success": ("completed", "completed"),
    "completed": ("completed", "completed"),
    "error": ("errored", "failed"),
    "failed": ("errored", "failed"),
    "cancelled": ("cancelled", "cancelled"),
    "canceled": ("cancelled", "cancelled"),
    "aborted": ("cancelled", "cancelled"),
}


def parse_cursor_subagent_id(raw_id: str) -> tuple[str, str] | None:
    """Parses `<parent_id>__subagent__<child_id>` into `(parent_id, child_id)`, or None."""
    cleaned = (raw_id or "").strip()
    if "__subagent__" not in cleaned:
        return None
    parent, child = cleaned.split("__subagent__", 1)
    p_clean, c_clean = parent.strip(), child.strip()
    return (p_clean, c_clean) if (p_clean and c_clean) else None


def derive_cursor_ids(
    *,
    filename: str,
    session_id: str,
    trajectory_id: str,
    derive_sid_fn: Callable[[str, str], str],
    content_hint: str,
) -> tuple[str, str, str | None, str | None, bool]:
    """Resolve initial `(session_id, trajectory_id, parent_tid, parent_reason, is_fallback_sid)`."""
    exp_sid = session_id.strip()
    exp_tid = trajectory_id.strip()
    if filename:
        stem = Path(filename.replace("\\", "/")).stem.strip()
        sub = parse_cursor_subagent_id(stem)
        if sub is not None:
            parent_id, child_id = sub
            eff_sid = exp_sid or parent_id
            eff_tid = exp_tid or f"{eff_sid}#sub-{child_id}"
            parent_tid = parent_id if parent_id != eff_tid else None
            parent_reason = "subagent" if parent_tid is not None else None
            return eff_sid, eff_tid, parent_tid, parent_reason, False
    derived = exp_sid or derive_sid_fn(filename, content_hint)
    eff_tid = exp_tid or derived
    from_fallback = (not exp_sid) and (not filename or extract_last_uuid(filename) is None)
    return derived, eff_tid, None, None, from_fallback


def is_cursor_meta_line(obj: Mapping[str, Any]) -> bool:
    """Returns True for `cursor_session_meta` or `cursor_available_tools`."""
    return obj.get("type") in ("cursor_session_meta", "cursor_available_tools")


def is_cursor_sts_line(obj: Mapping[str, Any]) -> bool:
    """Returns True for Cursor STS-v3 `session` (`agent=='cursor'`) and `message` lines."""
    tp = obj.get("type")
    if tp == "session" and str(obj.get("agent") or "").lower() == "cursor":
        return True
    if (
        tp == "message"
        and "parentUuid" not in obj
        and "sessionId" not in obj
        and non_empty_str(obj, "id") is not None
        and isinstance(obj.get("message"), Mapping)
    ):
        msg = obj["message"]
        role = non_empty_str(msg, "role")
        return (
            role is not None
            and role.lower() in _CURSOR_STS_ROLES
            and isinstance(msg.get("content"), (list, str))
        )
    return False


def parse_cursor_tools(raw_tools: Any) -> list[dict[str, Any]] | None:
    """Parses OpenAI/function-wrapped `cursor_available_tools` into `ToolDefinition` dicts.

    Returns:
        A list of `ToolDefinition` dicts, or `None` when `raw_tools` is not a list
        or contains no valid named tools.
    """
    if not isinstance(raw_tools, list):
        return None
    out: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        fn = item.get("function")
        src = fn if isinstance(fn, Mapping) else item
        name = non_empty_str(src, "name")
        if not name:
            continue
        td: dict[str, Any] = {"name": name}
        if desc := non_empty_str(src, "description"):
            td["description"] = desc
        params = src.get("parameters") or src.get("inputSchema") or src.get("input_schema")
        if isinstance(params, Mapping):
            td["input_schema"] = dict(params)
        out.append(td)
    return out or None


def map_cursor_turn_ended(status_raw: str) -> tuple[str, str] | None:
    """Maps Cursor `turn_ended.status` into `(step_stop_reason, trajectory_status)`.

    Returns:
        `(step_stop_reason, trajectory_status)`, or `None` when `status_raw` is
        not a recognized turn-ended status.
    """
    return _TURN_ENDED_MAP.get(status_raw.strip().lower())


def _ts_ge(later: str, earlier: str) -> bool:
    if not earlier:
        return True
    try:
        dt_l = datetime.fromisoformat(later.replace("Z", "+00:00"))
        dt_e = datetime.fromisoformat(earlier.replace("Z", "+00:00"))
    except ValueError:
        return later >= earlier
    return dt_l >= dt_e


def ensure_cursor_header(translator: Any, ts: str) -> None:
    """Emits or backfills the Cursor trajectory header event with model, tools, cwd, and parent."""
    if translator._header_idx is not None:
        hdr_traj = translator._events[translator._header_idx]["event"].get("trajectory")
        if isinstance(hdr_traj, dict):
            if translator._model is not None:
                agent = hdr_traj.get("agent")
                if isinstance(agent, dict) and not (agent.get("model") or {}).get("name"):
                    agent["model"] = {"name": translator._model}
            if translator._cwd is not None and not hdr_traj.get("environments"):
                hdr_traj["environments"] = [{"cwd": translator._cwd}]
        return
    agent_obj: dict[str, Any] = {"name": "cursor-cli"}
    if translator._model:
        agent_obj["model"] = {"name": translator._model}
    if translator._tools:
        agent_obj["tools"] = translator._tools
    traj_patch: dict[str, Any] = {"agent": agent_obj}
    if translator._cwd:
        traj_patch["environments"] = [{"cwd": translator._cwd}]
    if translator._parent_trajectory_id:
        traj_patch["parent_trajectory_id"] = translator._parent_trajectory_id
        traj_patch["parent_reason"] = translator._parent_reason or "subagent"
    translator._header_idx = translator._push("cur-hdr", ts, trajectory=traj_patch)


def _apply_cursor_session_meta(translator: Any, obj: Mapping[str, Any], ts: str) -> None:
    if (m := non_empty_str(obj, "model")) and translator._model is None:
        translator._model = m
    if (cwd_v := non_empty_str(obj, "cwd")) and translator._cwd is None:
        translator._cwd = cwd_v
    if translator._header_idx is not None:
        ensure_cursor_header(translator, ts)
        return
    if (
        translator._sid_from_fallback
        and not translator._explicit_sid
        and (sid := non_empty_str(obj, "session_id"))
    ):
        translator._session_id = sid
        if not translator._explicit_tid:
            translator._trajectory_id = sid
        translator._sid_from_fallback = False


def _apply_cursor_sts_session(translator: Any, obj: Mapping[str, Any], ts: str) -> None:
    if (cwd_v := non_empty_str(obj, "cwd")) and translator._cwd is None:
        translator._cwd = cwd_v
    if translator._header_idx is not None:
        ensure_cursor_header(translator, ts)
        return
    if not (raw_id := non_empty_str(obj, "id")):
        return
    if sub := parse_cursor_subagent_id(raw_id):
        if not translator._explicit_tid:
            translator._trajectory_id = f"{sub[0]}#sub-{sub[1]}"
        if translator._parent_trajectory_id is None and sub[0] != translator._trajectory_id:
            translator._parent_trajectory_id = sub[0]
            translator._parent_reason = "subagent"
        if not translator._explicit_sid:
            translator._session_id = sub[0]
            translator._sid_from_fallback = False
    elif translator._sid_from_fallback and not translator._explicit_sid:
        translator._session_id = raw_id
        if not translator._explicit_tid:
            translator._trajectory_id = raw_id
        translator._sid_from_fallback = False


def _apply_cursor_turn_ended(translator: Any, obj: Mapping[str, Any], ts: str) -> None:
    ended = map_cursor_turn_ended(str(obj.get("status") or ""))
    if not ended:
        return
    has_open = translator._open_agent_idx is not None
    if has_open:
        open_ev = translator._events[translator._open_agent_idx]["event"]
        st = open_ev.get("step")
        if isinstance(st, dict):
            st["stop_reason"] = ended[0]
            open_ts = str(open_ev.get("timestamp") or "")
            if ts and _ts_ge(ts, open_ts):
                st["end_time"] = ts
        translator._open_agent_idx = None
    if (
        not has_open
        or ended[1] != "completed"
        or getattr(translator, "_has_explicit_status", False)
    ):
        translator._ensure_header(ts)
        translator._push("cur-end", ts, trajectory={"status": ended[1]})
        translator._has_explicit_status = True


def handle_cursor_meta_or_control(translator: Any, obj: Mapping[str, Any], ts: str) -> bool:
    """Handles Cursor metadata, STS-v3 `session`, and `turn_ended` lines on `translator`."""
    tp = str(obj.get("type") or "").strip().lower()
    if tp == "cursor_session_meta":
        _apply_cursor_session_meta(translator, obj, ts)
        return True
    if tp == "cursor_available_tools":
        if parsed := parse_cursor_tools(obj.get("tools")):
            translator._tools = parsed
            if translator._header_idx is not None:
                translator._push(
                    "cur-tools", ts, trajectory={"agent": {"name": "cursor-cli", "tools": parsed}}
                )
        return True
    if tp == "session" and str(obj.get("agent") or "").lower() == "cursor":
        _apply_cursor_sts_session(translator, obj, ts)
        return True
    if tp == "turn_ended":
        _apply_cursor_turn_ended(translator, obj, ts)
        return True
    return False

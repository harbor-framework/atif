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

"""Action updates, background-task completion, and orphan flushing for Antigravity."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from atif.adapters._common._helpers import first_present
from atif.adapters._common.normalize import exit_code_canonical

from .events import match_pending_action
from .parser import extract_subagent_cids
from .tool_output import build_approval_from_parsed, parse_task_finished, parse_tool_output


def _attach_subagent_cids(
    matched: Mapping[str, Any],
    cids: Sequence[str],
    act_update: dict[str, Any],
) -> None:
    if not cids:
        return
    raw_entries = matched.get("subagent_entries")
    entries = (
        [dict(e) for e in raw_entries if isinstance(e, Mapping)]
        if isinstance(raw_entries, list)
        else []
    )
    raw_names = matched.get("subagent_names")
    sub_names = raw_names if isinstance(raw_names, list) else []
    sub_name = matched.get("subagent_name")
    if len(entries) > 1 or len(cids) > 1:
        sub_items: list[dict[str, Any]] = []
        for pos in range(max(len(entries), len(cids))):
            if pos < len(entries):
                sub_entry = entries[pos]
            else:
                sub_entry = {}
                role = (sub_names[pos] if pos < len(sub_names) else None) if sub_names else sub_name
                if role:
                    sub_entry["agent_name"] = role
            if pos < len(cids):
                sub_entry["trajectory_id"] = cids[pos]
            sub_items.append({"type": "subagent", "subagent": sub_entry})
        act_update["canonical"] = {"multi": {"actions": sub_items}}
        return
    raw_single = matched.get("subagent_entry")
    single_sub = dict(raw_single) if isinstance(raw_single, Mapping) else {}
    if "agent_name" not in single_sub:
        role = (sub_names[0] if sub_names and sub_names[0] else None) or sub_name
        if role:
            single_sub["agent_name"] = role
    single_sub["trajectory_id"] = cids[0]
    act_update.setdefault("canonical", {})["subagent"] = single_sub


def clamp_end_time(start_ts: str, end_ts: str) -> str:
    """Clamp ``end_ts`` to ``>= start_ts`` when both RFC 3339 timestamps are non-empty."""
    if not start_ts or not end_ts:
        return end_ts
    try:
        dt_s = datetime.fromisoformat(start_ts.replace("Z", "+00:00"))
        dt_e = datetime.fromisoformat(end_ts.replace("Z", "+00:00"))
    except ValueError:
        return start_ts if end_ts < start_ts else end_ts
    return start_ts if dt_e < dt_s else end_ts


def build_tool_output_action(
    *,
    idx: int,
    trajectory_id: str,
    entry: Mapping[str, Any],
    ts: str,
    content_text: str,
    parsed_out: Mapping[str, Any],
    matched: Mapping[str, Any] | None,
    task_action_ids: dict[str, tuple[str, str | bool]] | None = None,
    seen_action_ids: set[str] | None = None,
    resolved_action_ids: Mapping[str, str] | None = None,
    action_start_times: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Builds an ATIF action event payload for a matched or orphan tool response."""
    approval = build_approval_from_parsed(parsed_out)
    if matched is None:
        raw_cid = str(first_present(entry, "call_id", "tool_call_id", "id") or "").strip()
        resolved_id = (
            resolved_action_ids.get(raw_cid, raw_cid)
            if (raw_cid and resolved_action_ids is not None)
            else raw_cid
        )
        if resolved_id and seen_action_ids is not None and resolved_id in seen_action_ids:
            prior_start = parsed_out["created_at"] or (
                action_start_times.get(resolved_id, "") if action_start_times else ""
            )
            end_ts = clamp_end_time(prior_start, parsed_out["completed_at"] or ts)
            late_update: dict[str, Any] = {
                "action_id": resolved_id,
                "errored": parsed_out["errored"],
                "end_time": end_ts,
            }
            if parsed_out["created_at"]:
                late_update["start_time"] = parsed_out["created_at"]
                if action_start_times is not None:
                    action_start_times[resolved_id] = parsed_out["created_at"]
            if parsed_out["output"]:
                late_update["output"] = [{"text": parsed_out["output"]}]
            if parsed_out["errored"] and parsed_out["output"]:
                late_update["error"] = {"message": str(parsed_out["output"])[:500]}
            if approval is not None:
                late_update["approval"] = approval
            return late_update
        orphan_id = resolved_id or f"{trajectory_id}-orphan-{idx}"
        if seen_action_ids is not None:
            seen_action_ids.add(orphan_id)
        start_ts = parsed_out["created_at"] or ts
        end_ts = clamp_end_time(start_ts, parsed_out["completed_at"] or ts)
        if action_start_times is not None:
            action_start_times[orphan_id] = start_ts
        action: dict[str, Any] = {
            "action_id": orphan_id,
            "type": "tool",
            "name": str(first_present(entry, "name", "tool_name") or "tool_output"),
            "errored": parsed_out["errored"],
            "output": [{"text": parsed_out["output"]}] if parsed_out["output"] else [],
            "start_time": start_ts,
            "end_time": end_ts,
        }
        if parsed_out["errored"] and parsed_out["output"]:
            action["error"] = {"message": str(parsed_out["output"])[:500]}
        if approval is not None:
            action["approval"] = approval
        return action

    aid = matched["action_id"]
    eff_start = parsed_out["created_at"] or str(matched.get("start_time") or "")
    end_ts = clamp_end_time(eff_start, parsed_out["completed_at"] or ts)
    if action_start_times is not None and eff_start:
        action_start_times[str(aid)] = eff_start
    act_update: dict[str, Any] = {
        "action_id": aid,
        "errored": parsed_out["errored"],
        "end_time": end_ts,
    }
    if approval is not None:
        act_update["approval"] = approval
    can_type = (
        "shell_command"
        if matched.get("is_shell")
        else ("skill_script" if matched.get("is_skill_script") else "")
    )
    bg_task = parsed_out.get("background_task")
    if bg_task:
        act_update["task_id"] = bg_task
        if not matched.get("is_timer"):
            act_update["task_detached"] = True
            if task_action_ids is not None:
                task_action_ids[str(bg_task)] = (str(aid), can_type)
    if parsed_out["created_at"]:
        act_update["start_time"] = parsed_out["created_at"]
    if parsed_out["output"]:
        act_update["output"] = [{"text": parsed_out["output"]}]
    if parsed_out["errored"] and parsed_out["output"]:
        act_update["error"] = {"message": str(parsed_out["output"])[:500]}
    exit_canon = exit_code_canonical(can_type, parsed_out["exit_code"])
    if exit_canon is not None:
        act_update["canonical"] = exit_canon
    if matched["name"] == "invoke_subagent" or matched.get("is_subagent"):
        _attach_subagent_cids(matched, extract_subagent_cids(content_text), act_update)
    return act_update


def build_task_finished_update(
    content_text: str,
    ts: str,
    task_action_ids: dict[str, tuple[str, str | bool]],
    *,
    action_id: str = "",
    seen_action_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Builds a separate completion ``Action`` correlated by ``task_id`` for a detached task."""
    finished = parse_task_finished(content_text)
    if finished is None or finished[0] not in task_action_ids:
        return None
    task_id, result_text = finished
    launch_aid, _ = task_action_ids.pop(task_id)
    parsed = parse_tool_output(result_text)
    if parsed["exit_code"] is not None:
        errored = parsed["exit_code"] != 0
    else:
        errored = bool(parsed["errored"])
    completion_aid = action_id or f"{launch_aid}:done:{task_id}"
    if seen_action_ids is not None:
        if completion_aid in seen_action_ids:
            suffix = 2
            while f"{completion_aid}#{suffix}" in seen_action_ids:
                suffix += 1
            completion_aid = f"{completion_aid}#{suffix}"
        seen_action_ids.add(completion_aid)
    action: dict[str, Any] = {
        "action_id": completion_aid,
        "type": "tool",
        "name": "task_completed",
        "task_id": task_id,
        "start_time": ts,
        "end_time": ts,
        "errored": errored,
        "canonical": {"type": "task_status", "task_status": {"task_id": task_id}},
    }
    if parsed["output"]:
        action["output"] = [{"text": parsed["output"]}]
    if errored:
        err_msg = str(parsed["output"] or "").strip() or (
            f"Background task exited with code {parsed['exit_code']}"
            if parsed["exit_code"] is not None
            else "Background task failed"
        )
        action["error"] = {"message": err_msg[:500]}
    return action


def _partition_orphans(
    orphan_outputs: list[tuple[int, str, dict[str, Any], dict[str, Any], str]],
    planner_idx: int | None,
    preceding_only: bool,
) -> list[tuple[int, str, dict[str, Any], dict[str, Any], str]]:
    if not preceding_only:
        held, orphan_outputs[:] = orphan_outputs[:], []
        return held
    if planner_idx is None:
        return []
    held: list[tuple[int, str, dict[str, Any], dict[str, Any], str]] = []
    keep: list[tuple[int, str, dict[str, Any], dict[str, Any], str]] = []
    for item in orphan_outputs:
        o_sidx = item[2].get("step_index")
        if isinstance(o_sidx, int) and not isinstance(o_sidx, bool) and o_sidx < planner_idx:
            held.append(item)
        else:
            keep.append(item)
    orphan_outputs[:] = keep
    return held


def flush_orphan_outputs(
    *,
    trajectory_id: str,
    orphan_outputs: list[tuple[int, str, dict[str, Any], dict[str, Any], str]],
    pending_actions: list[dict[str, Any]],
    task_action_ids: dict[str, tuple[str, str | bool]],
    planner_idx: int | None,
    n_calls: int,
    emit_action: Callable[[int, str, dict[str, Any]], dict[str, Any]],
    preceding_only: bool = False,
    seen_action_ids: set[str] | None = None,
    resolved_action_ids: Mapping[str, str] | None = None,
    action_start_times: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Attaches held results to a just-declared planner call, or emits them as orphans."""
    out: list[dict[str, Any]] = []
    held = _partition_orphans(orphan_outputs, planner_idx, preceding_only)
    for o_idx, o_ts, o_entry, o_parsed, o_text in held:
        o_sidx = o_entry.get("step_index")
        resp_cid = str(first_present(o_entry, "call_id", "tool_call_id", "id") or "").strip()
        cid_matches = bool(resp_cid) and any(
            str(pa.get("action_id") or "") == resp_cid
            or str(pa.get("raw_call_id") or "") == resp_cid
            for pa in pending_actions
        )
        in_window = (
            isinstance(planner_idx, int)
            and isinstance(o_sidx, int)
            and not isinstance(o_sidx, bool)
            and 0 <= o_sidx - planner_idx <= max(1, n_calls)
        )
        claimable = not preceding_only and bool(pending_actions) and (cid_matches or in_window)
        matched = match_pending_action(pending_actions, o_entry) if claimable else None
        action = build_tool_output_action(
            idx=o_idx,
            trajectory_id=trajectory_id,
            entry=o_entry,
            ts=o_ts,
            content_text=o_text,
            parsed_out=o_parsed,
            matched=matched,
            task_action_ids=task_action_ids,
            seen_action_ids=seen_action_ids,
            resolved_action_ids=resolved_action_ids,
            action_start_times=action_start_times,
        )
        out.append(emit_action(o_idx, o_ts, action))
    return out

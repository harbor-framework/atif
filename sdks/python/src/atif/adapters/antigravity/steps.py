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

"""Step and action payload builders for the Antigravity translator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from atif.adapters._common import canonicalize_action
from atif.adapters._common.canonical_skill_helpers import extract_subagent_names

from .events import resolve_step_metrics, resolve_step_model
from .metadata import build_gen_metadata_ext, is_serving_error
from .parser import is_tool_output_entry, media_parts, normalize_tool_args

__all_reexports__ = (is_tool_output_entry,)

# Argument keys this harness uses only to label a call in its UI.
_LABEL_ARG_KEYS = ("toolSummary", "toolAction")


def build_user_step(
    entry: Mapping[str, Any],
    ts: str,
    clean_prompt: str,
    content_text: str,
    summaries: list[str],
) -> dict[str, Any] | None:
    """Builds the ATIF `user` step payload, or None when only summaries existed."""
    user_content: list[dict[str, Any]] = []
    if clean_prompt:
        user_content.append({"text": clean_prompt})
    user_content.extend(media_parts(entry))
    if not user_content and summaries:
        return None
    if not user_content:
        user_content.append({"text": content_text})
    return {
        "source": "user",
        "start_time": ts,
        "end_time": ts,
        "content": user_content,
    }


def build_checkpoint_step(
    ts: str,
    content_text: str,
    metrics: dict[str, Any] | None,
) -> dict[str, Any]:
    """Builds a system compaction step for an Antigravity `CHECKPOINT` entry."""
    comp: dict[str, Any] = {
        "trigger": "limit",
        "boundary": "replace",
    }
    if content_text:
        comp["summary"] = content_text
    step_obj: dict[str, Any] = {
        "source": "system",
        "start_time": ts,
        "end_time": ts,
        "compaction": comp,
    }
    if content_text:
        step_obj["content"] = [{"text": content_text}]
    if metrics is not None:
        step_obj["metrics"] = metrics
    return step_obj


def _extract_error_text(raw_err: Any) -> str:
    if isinstance(raw_err, Mapping):
        return str(
            raw_err.get("message") or raw_err.get("error") or json.dumps(dict(raw_err))
        ).strip()
    return str(raw_err or "").strip()


def build_system_step(
    ts: str,
    entry: Mapping[str, Any],
    step_type: str,
    content_text: str,
    *,
    retried_system_error: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Builds a `system` step payload and returns `(sys_step, is_unretried_error)`."""
    err_msg = _extract_error_text(entry.get("error"))
    is_err = (
        step_type == "ERROR_MESSAGE"
        or str(entry.get("status") or "").upper() == "ERROR"
        or bool(err_msg)
    )
    sys_step: dict[str, Any] = {
        "source": "system",
        "start_time": ts,
        "end_time": ts,
    }
    body_text = content_text or err_msg
    if body_text:
        sys_step["content"] = [{"text": body_text}]
    unretried_err = False
    if is_err:
        sys_step["stop_reason"] = "errored"
        effective_err = err_msg or body_text
        if effective_err:
            sys_step["error"] = {"message": effective_err}
        if retried_system_error:
            sys_step["extensions"] = {"com.google.antigravity.step": {"retried": True}}
        else:
            unretried_err = True
    return sys_step, unretried_err


def build_planner_actions(
    *,
    idx: int,
    trajectory_id: str,
    ts: str,
    tool_calls_raw: Any,
    cwd: str = "",
    seen_action_ids: set[str] | None = None,
    resolved_action_ids: dict[str, str] | None = None,
    action_start_times: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Builds content parts, ATIF actions, and pending-action records for planner tool calls."""
    content_parts: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    for tc_idx, tc in enumerate(tool_calls_raw if isinstance(tool_calls_raw, list) else []):
        if not isinstance(tc, Mapping):
            continue
        func_raw = tc.get("function")
        func_map = func_raw if isinstance(func_raw, Mapping) else None
        tname = str(
            tc.get("name")
            or tc.get("tool_name")
            or (func_map.get("name") if func_map is not None else func_raw)
            or "custom_tool"
        )
        raw_targs = tc.get("arguments")
        if raw_targs is None:
            raw_targs = tc.get("args")
        if raw_targs is None and func_map is not None:
            raw_targs = func_map.get("arguments")
        targs = normalize_tool_args(raw_targs if raw_targs is not None else {})
        raw_explicit = str(tc.get("id") or "").strip() or str(tc.get("call_id") or "").strip()
        base_aid = raw_explicit or f"{trajectory_id}:tc:{idx}:{tc_idx}"
        aid = base_aid
        if seen_action_ids is not None:
            if aid in seen_action_ids:
                suffix = 2
                while f"{base_aid}#{suffix}" in seen_action_ids:
                    suffix += 1
                aid = f"{base_aid}#{suffix}"
            seen_action_ids.add(aid)
        if resolved_action_ids is not None and raw_explicit:
            resolved_action_ids[raw_explicit] = aid
        if action_start_times is not None:
            action_start_times[aid] = ts
        content_parts.append({"action_id": aid})
        act_obj: dict[str, Any] = {
            "action_id": aid,
            "type": "tool",
            "name": tname,
            "arguments": targs,
            "start_time": ts,
        }
        label_keys = [k for k in _LABEL_ARG_KEYS if k in targs]
        if label_keys:
            act_obj["extensions"] = {"com.google.antigravity.args": {"labels": label_keys}}
        canon = canonicalize_action(tname, targs, cwd=cwd)
        if canon is not None:
            act_obj["canonical"] = canon
        if tc.get("result") is not None:
            res_val = tc["result"]
            act_obj["output"] = (
                [{"text": res_val}]
                if isinstance(res_val, str)
                else [{"data": dict(res_val)}]
                if isinstance(res_val, Mapping)
                else [{"text": json.dumps(res_val)}]
            )
            act_obj["end_time"] = ts
        else:
            sub_names = extract_subagent_names(targs)
            multi_obj = canon.get("multi") if canon else None
            multi_acts = multi_obj.get("actions") if isinstance(multi_obj, Mapping) else None
            is_multi_sub = isinstance(multi_acts, list) and any(
                isinstance(a, Mapping) and (a.get("type") == "subagent" or "subagent" in a)
                for a in multi_acts
            )
            sub_name = (
                canon["subagent"].get("agent_name")
                if canon and isinstance(canon.get("subagent"), Mapping)
                else (sub_names[0] if len(sub_names) == 1 else None)
            )
            pending.append(
                {
                    "action_id": aid,
                    "raw_call_id": raw_explicit,
                    "start_time": ts,
                    "name": tname,
                    "is_shell": bool(canon and "shell_command" in canon),
                    "is_skill_script": bool(canon and "skill_script" in canon),
                    "is_subagent": bool((canon and "subagent" in canon) or is_multi_sub),
                    "subagent_name": sub_name,
                    "subagent_names": sub_names,
                    "subagent_entry": (
                        dict(canon["subagent"])
                        if canon and isinstance(canon.get("subagent"), Mapping)
                        else None
                    ),
                    "subagent_entries": (
                        [
                            dict(a["subagent"])
                            for a in multi_acts
                            if isinstance(a, Mapping) and isinstance(a.get("subagent"), Mapping)
                        ]
                        if is_multi_sub and isinstance(multi_acts, list)
                        else None
                    ),
                    "is_timer": bool(canon and "timer" in canon),
                }
            )
        actions.append(act_obj)
    return content_parts, actions, pending


def build_planner_step_payload(
    *,
    ts: str,
    entry: Mapping[str, Any],
    step_model: str,
    matched_call: Mapping[str, Any] | None,
    content_parts: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    metrics: dict[str, Any] | None,
    content_text: str = "",
    is_last_agent_turn: bool = False,
) -> dict[str, Any]:
    """Builds the ATIF `agent` step payload for a planner/model response."""
    err_text = _extract_error_text(entry.get("error"))
    is_err = str(entry.get("status") or "").upper() == "ERROR" or bool(err_text)
    stripped_content = content_text.strip()
    if (
        is_last_agent_turn
        and not actions
        and not is_err
        and matched_call is None
        and is_serving_error(stripped_content)
    ):
        is_err = True
        err_text = stripped_content

    step_payload: dict[str, Any] = {
        "source": "agent",
        "start_time": ts,
        "end_time": ts,
        "stop_reason": "errored" if is_err else ("tools" if actions else "completed"),
    }
    if step_model:
        step_payload["model"] = {"name": step_model}
        if matched_call and isinstance(matched_call.get("context_window"), Mapping):
            cw = matched_call["context_window"].get("context_window_tokens")
            if cw:
                step_payload["model"]["context_window_tokens"] = cw
    if content_parts:
        step_payload["content"] = content_parts
    if actions:
        step_payload["actions"] = actions
    if metrics is not None:
        step_payload["metrics"] = metrics
    if is_err and err_text:
        step_payload["error"] = {"message": err_text}
    gen_ext = build_gen_metadata_ext(matched_call)
    if gen_ext:
        step_payload["extensions"] = {"com.google.antigravity.gen_metadata": gen_ext}
    return step_payload


def build_planner_turn(
    *,
    idx: int,
    trajectory_id: str,
    ts: str,
    entry: Mapping[str, Any],
    call_by_step_idx: Mapping[int, Mapping[str, Any]],
    cwd: str = "",
    credited_calls: set[int] | None = None,
    is_last_agent_turn: bool = False,
    seen_action_ids: set[str] | None = None,
    resolved_action_ids: dict[str, str] | None = None,
    action_start_times: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Assembles planner step payload, newly pending actions, and effective model name."""
    content_text = str(entry.get("content") or "")
    thinking_text = str(entry.get("thinking") or "")
    tool_calls_raw = entry.get("tool_calls") or []
    content_parts: list[dict[str, Any]] = []
    if thinking_text:
        content_parts.append({"reasoning": {"text": thinking_text}})
    if content_text:
        content_parts.append({"text": content_text})
    content_parts.extend(media_parts(entry))
    tc_parts, actions, pending = build_planner_actions(
        idx=idx,
        trajectory_id=trajectory_id,
        ts=ts,
        tool_calls_raw=tool_calls_raw,
        cwd=cwd,
        seen_action_ids=seen_action_ids,
        resolved_action_ids=resolved_action_ids,
        action_start_times=action_start_times,
    )
    content_parts.extend(tc_parts)
    matched_call, metrics = resolve_step_metrics(entry, call_by_step_idx, credited_calls)
    step_model = resolve_step_model(entry, matched_call)
    step_payload = build_planner_step_payload(
        ts=ts,
        entry=entry,
        step_model=step_model,
        matched_call=matched_call,
        content_parts=content_parts,
        actions=actions,
        metrics=metrics,
        content_text=content_text,
        is_last_agent_turn=is_last_agent_turn,
    )
    return step_payload, pending, step_model

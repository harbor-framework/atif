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

"""Step and action payload builders for the Claude Code translator."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from atif.adapters._common import canonicalize_action
from atif.adapters._common.normalize import (
    exit_code_canonical,
    parse_optional_bool,
    parse_tool_args,
)

from .events import build_claude_model_meta, build_compact_boundary_step, resolve_claude_provider
from .norm import (
    COMMAND_PREFIXES,
    INTERRUPT_MARKERS,
    anthropic_step_metrics,
    convert_media_block,
    extract_exit_code_from_tool_result,
    is_user_interrupt_text,
    map_anthropic_stop_reason,
    subagent_child_id,
    tool_result_to_content_parts,
)


def build_tool_result_action_payload(
    block: Mapping[str, Any],
    entry: Mapping[str, Any],
    ts: str,
    *,
    next_id_fn: Callable[[str], str],
    action_canonical_types: Mapping[str, str],
    action_tool_names: Mapping[str, str] | None = None,
    session_id: str = "",
) -> dict[str, Any]:
    """Builds an ATIF action outcome payload from a `tool_result` block."""
    call_id = str(block.get("tool_use_id") or block.get("toolUseId") or next_id_fn("tu"))
    parsed_err = parse_optional_bool(block.get("is_error"))
    has_err_flag = parsed_err is not None
    is_err = bool(parsed_err)
    raw_content = block.get("content") if "content" in block else block.get("output")
    parts, flat_text = tool_result_to_content_parts(raw_content)

    is_interrupt = is_err and is_user_interrupt_text(flat_text)
    action_payload: dict[str, Any] = {
        "action_id": call_id,
        "errored": False if is_interrupt else is_err,
        "end_time": ts,
    }
    if action_tool_names is not None and call_id not in action_tool_names:
        action_payload["type"] = "tool"
        action_payload["name"] = str(block.get("name") or block.get("tool_name") or "tool_output")
    if parts:
        action_payload["output"] = parts
    if is_err and not is_interrupt and flat_text:
        action_payload["error"] = {"message": flat_text[:500]}
    if is_interrupt:
        action_payload["approval"] = {
            "decision": "rejected",
            "authority": "user",
            "reason": flat_text[:200],
        }
    exit_code = extract_exit_code_from_tool_result(entry, flat_text)
    can_type = action_canonical_types.get(call_id)
    exit_canon = exit_code_canonical(can_type, exit_code)
    if exit_canon is not None:
        action_payload["canonical"] = exit_canon
    if (
        can_type in ("shell_command", "skill_script")
        and exit_code is not None
        and not has_err_flag
        and not is_interrupt
        and exit_code != 0
    ):
        action_payload["errored"] = True
        action_payload.setdefault(
            "error", {"message": (flat_text or f"Exited with code {exit_code}")[:500]}
        )
    child_tid = subagent_child_id(
        call_id, entry, session_id=session_id, action_tool_names=action_tool_names
    )
    if child_tid:
        action_payload.setdefault("canonical", {})["subagent"] = {"trajectory_id": child_tid}
    return action_payload


def _append_assistant_block(
    idx: int,
    block: Any,
    native_uuid: str,
    ts: str,
    cwd: str,
    step_content: list[dict[str, Any]],
    step_actions: list[dict[str, Any]],
    action_canonical_types: dict[str, str],
    action_tool_names: dict[str, str] | None = None,
) -> None:
    if not isinstance(block, Mapping):
        if block is not None and str(block):
            step_content.append({"text": str(block)})
        return
    btype = str(block.get("type") or "").lower()
    if btype == "thinking":
        reasoning: dict[str, Any] = {"text": str(block.get("thinking") or block.get("text") or "")}
        if block.get("signature"):
            reasoning["signature"] = str(block["signature"])
        step_content.append({"reasoning": reasoning})
    elif btype == "redacted_thinking":
        reasoning = {"signature": str(block["data"])} if block.get("data") else {}
        step_content.append({"reasoning": reasoning})
    elif btype == "text":
        txt = str(block.get("text") or "")
        if txt:
            step_content.append({"text": txt})
    elif btype == "tool_use":
        aid = str(block.get("id") or f"{native_uuid}-act-{idx}")
        tname = str(block.get("name") or "unknown_tool")
        args_dict = parse_tool_args(
            block.get("input"), non_mapping_key="raw", non_str_key="raw", keep_raw_str=True
        )
        step_content.append({"action_id": aid})
        action_obj: dict[str, Any] = {
            "action_id": aid,
            "type": "tool",
            "name": tname,
            "arguments": args_dict,
            "start_time": ts,
        }
        if action_tool_names is not None:
            action_tool_names[aid] = tname
        canon = canonicalize_action(tname, args_dict, cwd=cwd)
        if canon is not None:
            action_obj["canonical"] = canon
            if "shell_command" in canon:
                action_canonical_types[aid] = "shell_command"
            elif "skill_script" in canon:
                action_canonical_types[aid] = "skill_script"
        step_actions.append(action_obj)
    elif btype in ("image", "document"):
        media_part = convert_media_block(block)
        if media_part is not None:
            step_content.append(media_part)


def build_assistant_step_payload(
    entry: Mapping[str, Any],
    msg_obj: Mapping[str, Any],
    native_uuid: str,
    ts: str,
    cwd: str,
    action_canonical_types: dict[str, str],
    action_tool_names: dict[str, str] | None = None,
    *,
    default_provider: str | None = None,
) -> dict[str, Any] | None:
    """Builds the ATIF `agent` step payload for an assistant entry, or None if empty."""
    content_raw = msg_obj.get("content")
    step_content: list[dict[str, Any]] = []
    step_actions: list[dict[str, Any]] = []

    if isinstance(content_raw, str) and content_raw:
        step_content.append({"text": content_raw})
    elif isinstance(content_raw, list):
        for idx, block in enumerate(content_raw):
            _append_assistant_block(
                idx,
                block,
                native_uuid,
                ts,
                cwd,
                step_content,
                step_actions,
                action_canonical_types,
                action_tool_names,
            )

    metrics = anthropic_step_metrics(entry, msg_obj)
    is_api_err = bool(parse_optional_bool(entry.get("isApiErrorMessage"))) or bool(
        parse_optional_bool(msg_obj.get("isApiErrorMessage"))
    )
    stop_reason = map_anthropic_stop_reason(msg_obj.get("stop_reason"), is_api_err)
    if not (step_content or step_actions or metrics or stop_reason):
        return None

    step_payload: dict[str, Any] = {
        "source": "agent",
        "start_time": ts,
        "end_time": ts,
    }
    raw_model = str(msg_obj.get("model") or entry.get("model") or "").strip()
    if raw_model and raw_model != "<synthetic>":
        step_payload["model"] = build_claude_model_meta(
            raw_model,
            resolve_claude_provider(entry, msg_obj, raw_model, default_provider=default_provider),
        )
    if step_content:
        step_payload["content"] = step_content
    if step_actions:
        step_payload["actions"] = step_actions
    if stop_reason is not None:
        step_payload["stop_reason"] = stop_reason
    if metrics is not None:
        step_payload["metrics"] = metrics
    if is_api_err:
        err_txt = "".join(p["text"] for p in step_content if "text" in p).strip()
        if err_txt:
            step_payload["error"] = {"message": err_txt}
    return step_payload


def build_user_payloads(
    entry: Mapping[str, Any],
    msg_obj: Mapping[str, Any],
    ts: str,
    *,
    next_id_fn: Callable[[str], str],
    action_canonical_types: Mapping[str, str],
    action_tool_names: Mapping[str, str] | None = None,
    session_id: str = "",
    boundary_trigger: str | None = None,
) -> list[tuple[str, dict[str, Any], str | None]]:
    """Builds ordered `(kind, body, response_id)` payloads from a Claude Code `user` record."""
    content = msg_obj.get("content")
    payloads: list[tuple[str, dict[str, Any], str | None]] = []
    user_parts: list[dict[str, Any]] = []
    text_chunks: list[str] = []

    if isinstance(content, str):
        if content.strip():
            user_parts.append({"text": content})
            text_chunks.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, Mapping):
                if block is not None and str(block).strip():
                    user_parts.append({"text": str(block)})
                    text_chunks.append(str(block))
                continue
            btype = str(block.get("type") or "").lower()
            if btype == "tool_result":
                act = build_tool_result_action_payload(
                    block,
                    entry,
                    ts,
                    next_id_fn=next_id_fn,
                    action_canonical_types=action_canonical_types,
                    action_tool_names=action_tool_names,
                    session_id=session_id,
                )
                payloads.append(("action", act, None))
            elif btype in ("image", "document"):
                media_part = convert_media_block(block)
                if media_part is not None:
                    user_parts.append(media_part)
            elif btype == "text" and block.get("text"):
                txt = str(block["text"])
                user_parts.append({"text": txt})
                text_chunks.append(txt)

    combined_text = "\n".join(text_chunks).strip()
    if combined_text in INTERRUPT_MARKERS:
        # Structured interrupt: mark the interrupted agent step as cancelled.
        payloads.insert(0, ("step", {"source": "agent", "stop_reason": "cancelled"}, None))
        return payloads
    if not user_parts:
        return payloads

    is_compact = bool(parse_optional_bool(entry.get("isCompactSummary"))) or bool(
        parse_optional_bool(msg_obj.get("isCompactSummary"))
    )
    is_cmd = any(combined_text.startswith(pfx) for pfx in COMMAND_PREFIXES)
    # A summary step after a boundary record takes the boundary's trigger and sets no time.
    times = {} if (is_compact and boundary_trigger) else {"start_time": ts, "end_time": ts}
    step_obj: dict[str, Any] = {
        "source": "system" if (is_compact or is_cmd) else "user",
        **times,
        "content": user_parts,
    }
    if is_compact:
        step_obj["compaction"] = {
            "trigger": boundary_trigger or "limit",
            "boundary": "replace",
            "summary": combined_text,
        }
    payloads.append(("step", step_obj, None))
    return payloads


def build_system_error_step(entry: Mapping[str, Any], ts: str) -> dict[str, Any] | None:
    """Builds an error `system` step if the entry represents a system error, else None."""
    level = str(entry.get("level") or "").lower()
    subtype = str(entry.get("subtype") or "").lower()
    if (
        level not in ("error", "fatal", "critical")
        and subtype != "api_error"
        and not bool(parse_optional_bool(entry.get("is_error")))
    ):
        return None
    raw_err = entry.get("message") or entry.get("content") or entry.get("error") or ""
    err_text = json.dumps(raw_err) if isinstance(raw_err, Mapping) else str(raw_err).strip()
    if not err_text:
        return None
    return {
        "source": "system",
        "start_time": ts,
        "end_time": ts,
        "content": [{"text": err_text}],
        "error": {"message": err_text},
        "stop_reason": "errored",
    }


def build_system_payload(
    entry: Mapping[str, Any], ts: str, *, end_event_id: str | None
) -> dict[str, Any] | None:
    """Builds a `system` step payload for a Claude Code system record, or None."""
    if str(entry.get("subtype") or "").lower() == "compact_boundary":
        return build_compact_boundary_step(entry, ts, end_event_id=end_event_id)
    return build_system_error_step(entry, ts)

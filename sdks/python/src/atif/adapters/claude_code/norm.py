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

"""Format detection, ID resolution, and normalization for Claude Code logs."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import (
    extract_last_uuid,
    fallback_id,
    parse_json_or_jsonl,
    safe_int,
)
from atif.adapters._common.normalize import (
    convert_media_block,
    normalize_token_metrics,
    parse_non_negative_float,
    parse_optional_bool,
)

from .control import CC_MARKER_TYPES, CC_TOP_TYPES, is_claude_marker_obj

COMMAND_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<command-args>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
)

INTERRUPT_PHRASES = (
    "interrupted by user",
    "request interrupted",
    "user rejected",
    "the user rejected",
    "the user doesn't want to proceed",
    "rejected by user",
    "tool use rejected",
)

# A user message whose whole text is one of these markers is a structured
# interrupt written by the harness (not user prose).
INTERRUPT_MARKERS = frozenset(
    {
        "[Request interrupted by user]",
        "[Request interrupted by user for tool use]",
    }
)
SUBAGENT_TOOL_NAMES = frozenset({"task", "agent"})

_EXIT_CODE_RE = re.compile(
    r"^(?:(?:Command|Process|Shell)\s+)?"
    r"(?:Exit code|exit_code|exited with code)\s*[:=]?\s*(-?\d+)(?:\s|$|[.,;])",
)


def is_user_interrupt_text(flat_text: str) -> bool:
    """Returns True only when a tool error begins with a harness user-interrupt message."""
    stripped = (flat_text or "").strip()
    if not stripped:
        return False
    first = (
        stripped.splitlines()[0].strip().lstrip("[").strip().lower().removeprefix("error:").strip()
    )
    return any(first.startswith(phrase) for phrase in INTERRUPT_PHRASES)


def subagent_child_id(
    call_id: str,
    entry: Mapping[str, Any],
    *,
    session_id: str,
    action_tool_names: Mapping[str, str] | None,
) -> str:
    """Links a parent Task/Agent call to its child run (`{sid}#sub-{agentId}`)."""
    if (
        not session_id
        or not action_tool_names
        or action_tool_names.get(call_id, "").lower() not in SUBAGENT_TOOL_NAMES
    ):
        return ""
    tur = entry.get("toolUseResult")
    if not isinstance(tur, Mapping):
        return ""
    agent_id = str(tur.get("agentId") or tur.get("agent_id") or "").strip()
    if not agent_id:
        return ""
    return f"{session_id}#sub-{agent_id}"


def coerce_claude_entries(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Coerces raw Claude Code transcript input into `(entries, top_meta)`."""
    if isinstance(raw_data, Mapping):
        raw_dict = dict(raw_data)
        for key in ("messages", "conversation", "events"):
            raw_msgs = raw_dict.get(key)
            if isinstance(raw_msgs, list):
                return [dict(m) for m in raw_msgs if isinstance(m, Mapping)], raw_dict
        otype = str(raw_dict.get("type") or "").lower()
        if otype in CC_TOP_TYPES or otype in CC_MARKER_TYPES or "message" in raw_dict:
            return [raw_dict], {}
        return [], raw_dict

    doc, lines, _ = parse_json_or_jsonl(raw_data)
    if doc is not None:
        return coerce_claude_entries(doc)
    return lines, {}


_NON_CLAUDE_TOP_KEYS = frozenset(
    {
        "schema_version",
        "steps",
        "record_type",
        "providerIdentifier",
        "resourceSpans",
        "resourceLogs",
        "resource_spans",
        "resource_logs",
    }
)


def _is_openai_chat_entry(obj: Mapping[str, Any]) -> bool:
    role = str(obj.get("role") or "").lower()
    return role == "tool" or isinstance(obj.get("tool_calls"), list)


def looks_like_claude_code(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> bool:
    """Returns True if `raw_data` matches Claude Code JSONL/JSON shape."""
    entries, top_meta = coerce_claude_entries(raw_data)
    if top_meta:
        if any(k in top_meta for k in _NON_CLAUDE_TOP_KEYS):
            return False
        if top_meta.get("agent") == "cursor":
            return False
        if "session" in top_meta and "items" in top_meta:
            return False
        if isinstance(top_meta.get("info"), Mapping) and isinstance(top_meta.get("messages"), list):
            return False
    if any(_is_openai_chat_entry(obj) for obj in entries[:64]):
        return False
    if entries and top_meta and "claude" in str(top_meta.get("model") or "").lower():
        return True
    for obj in entries[:64]:
        if "record_type" in obj or obj.get("agent") == "cursor" or "providerIdentifier" in obj:
            return False
        otype = str(obj.get("type") or "").lower()
        if otype in CC_MARKER_TYPES and is_claude_marker_obj(otype, obj):
            return True
        if otype in CC_TOP_TYPES:
            if "parentUuid" in obj or "logicalParentUuid" in obj or "sessionId" in obj:
                return True
            msg = obj.get("message")
            if isinstance(msg, Mapping) and ("role" in msg or "content" in msg or "id" in msg):
                if "claude" in str(msg.get("model") or "").lower():
                    return True
                content = msg.get("content")
                if isinstance(content, list) and any(
                    isinstance(b, Mapping)
                    and b.get("type")
                    in ("tool_use", "tool_result", "thinking", "redacted_thinking")
                    for b in content
                ):
                    return True
                if otype in ("user", "assistant") and "uuid" in obj:
                    return True
    return False


def detect_subagent(filename: str, entries: Sequence[Mapping[str, Any]]) -> tuple[bool, str, str]:
    """Detects whether the transcript represents a Claude Code subagent."""
    raw_base = os.path.basename(filename)
    is_agent_stem = raw_base.lower().startswith("agent-")
    agent_id = ""
    parent_session_id = ""
    for entry in entries:
        if not agent_id:
            agent_id = str(entry.get("agentId") or entry.get("agent_id") or "").strip()
        if not parent_session_id:
            parent_session_id = str(entry.get("sessionId") or entry.get("session_id") or "").strip()
        if agent_id and parent_session_id:
            break
    if not agent_id and is_agent_stem:
        agent_id = raw_base.split(".", 1)[0][len("agent-") :]
    msg_entries = [
        e
        for e in entries
        if e.get("type") in ("message", "user", "assistant")
        or bool(parse_optional_bool(e.get("isSidechain")))
    ]
    is_sidechain_only = bool(msg_entries) and all(
        bool(parse_optional_bool(e.get("isSidechain"))) for e in msg_entries
    )
    return (is_agent_stem or is_sidechain_only), agent_id, parent_session_id


def resolve_session_and_trajectory_ids(
    *,
    session_id: str,
    trajectory_id: str,
    filename: str,
    entries: Sequence[Mapping[str, Any]],
    top_meta: Mapping[str, Any],
    raw_data: Any,
) -> tuple[str, str, bool, str]:
    """Resolves `(session_id, trajectory_id, is_subagent, parent_session_id)`."""
    is_sub, agent_id, detected_parent_sid = detect_subagent(filename, entries)

    found_sid = ""
    for cand in (
        session_id,
        top_meta.get("sessionId"),
        top_meta.get("session_id"),
        detected_parent_sid,
    ):
        if cand and str(cand).strip():
            found_sid = str(cand).strip()
            break
    if not found_sid:
        for e in entries:
            cand = e.get("sessionId") or e.get("session_id")
            if cand and str(cand).strip():
                found_sid = str(cand).strip()
                break
    if not found_sid and filename and not is_sub:
        found_sid = extract_last_uuid(filename) or ""
    if not found_sid:
        found_sid = fallback_id("claude", raw_data)

    eff_traj = str(trajectory_id or "").strip()
    if not eff_traj:
        if is_sub:
            sub_suffix = agent_id or fallback_id("sub", raw_data)
            eff_traj = f"{found_sid}#sub-{sub_suffix}"
        else:
            eff_traj = found_sid

    return found_sid, eff_traj, is_sub, detected_parent_sid or found_sid


def anthropic_step_metrics(
    entry: Mapping[str, Any], msg_obj: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Normalizes Anthropic token usage to ATIF v2.0 inclusive token metrics."""
    usage = msg_obj.get("usage") or entry.get("usage")
    if not isinstance(usage, Mapping):
        return None
    raw_in = max(0, safe_int(usage.get("input_tokens")))
    cache_write = max(0, safe_int(usage.get("cache_creation_input_tokens")))
    cache_read = max(0, safe_int(usage.get("cache_read_input_tokens")))
    metrics: dict[str, Any] = normalize_token_metrics(
        raw_in,
        max(0, safe_int(usage.get("output_tokens"))),
        cache_read=cache_read if ("cache_read_input_tokens" in usage or cache_read > 0) else None,
        cache_write=cache_write
        if ("cache_creation_input_tokens" in usage or cache_write > 0)
        else None,
        additive_cache=True,
    )

    raw_cost = entry.get("costUSD") if entry.get("costUSD") is not None else entry.get("cost_usd")
    parsed_cost = parse_non_negative_float(raw_cost)
    if parsed_cost is not None:
        metrics["cost_usd"] = parsed_cost
        metrics["cost_source"] = "reported"
    return metrics


_ANTHROPIC_STOP_MAP: dict[str, str] = {
    "tool_use": "tools",
    "end_turn": "completed",
    "stop_sequence": "completed",
    "max_tokens": "max_tokens",
    "refusal": "refused",
}


def map_anthropic_stop_reason(raw_stop: Any, is_api_error: bool) -> str | None:
    """Maps Anthropic `stop_reason` to ATIF v2.0 `Step.stop_reason`."""
    if is_api_error:
        return "errored"
    s = str(raw_stop).strip().lower() if raw_stop is not None else ""
    return _ANTHROPIC_STOP_MAP.get(s, s) if s else None


def tool_result_to_content_parts(res_content: Any) -> tuple[list[dict[str, Any]], str]:
    """Converts `tool_result.content` into ATIF `ContentPart` dicts and flat text."""
    if res_content is None:
        return [], ""
    if isinstance(res_content, str):
        return ([{"text": res_content}] if res_content else []), res_content
    if isinstance(res_content, Mapping):
        return [{"data": dict(res_content)}], json.dumps(res_content)
    if not isinstance(res_content, list):
        txt = str(res_content)
        return ([{"text": txt}] if txt else []), txt

    parts: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    for item in res_content:
        if isinstance(item, str):
            if item:
                parts.append({"text": item})
                text_chunks.append(item)
            continue
        if not isinstance(item, Mapping):
            txt = str(item)
            parts.append({"text": txt})
            text_chunks.append(txt)
            continue
        itype = str(item.get("type") or "").lower()
        if itype in ("image", "document"):
            media_part = convert_media_block(item)
            if media_part is not None:
                parts.append(media_part)
                continue
        if "text" in item and item["text"] is not None:
            txt = str(item["text"])
            parts.append({"text": txt})
            text_chunks.append(txt)
        else:
            parts.append({"data": dict(item)})
            text_chunks.append(json.dumps(dict(item)))
    return parts, "\n".join(text_chunks)


def extract_exit_code_from_tool_result(entry: Mapping[str, Any], flat_text: str) -> int | None:
    """Extracts shell exit code from `toolUseResult` metadata or result text."""
    tur = entry.get("toolUseResult")
    if isinstance(tur, Mapping):
        for key in ("exitCode", "exit_code", "returnCode", "returncode"):
            if tur.get(key) is not None and not isinstance(tur.get(key), bool):
                return safe_int(tur.get(key))
    if flat_text:
        non_empty = [ln.strip() for ln in flat_text.splitlines() if ln.strip()]
        if non_empty:
            candidates = (non_empty[0],) if len(non_empty) == 1 else (non_empty[0], non_empty[-1])
            for cand in candidates:
                m = _EXIT_CODE_RE.search(cand)
                if m:
                    return safe_int(m.group(1))
    return None

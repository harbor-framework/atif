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

"""Out-of-order streaming tool_result stabilization and control-record patches for Claude Code."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from atif.adapters._common.normalize import parse_optional_bool

from .events import build_claude_meta_patch

if TYPE_CHECKING:
    from .translator import ClaudeCodeTranslator


def _assistant_tool_use_ids(entry: Mapping[str, Any]) -> list[str]:
    msg = entry.get("message")
    msg_obj: Mapping[str, Any] = msg if isinstance(msg, Mapping) else entry
    etype = str(entry.get("type") or msg_obj.get("type") or msg_obj.get("role") or "").lower()
    if etype != "assistant":
        return []
    content = msg_obj.get("content")
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for blk in content:
        if isinstance(blk, Mapping) and str(blk.get("type") or "").lower() == "tool_use":
            tid = str(blk.get("id") or "").strip()
            if tid:
                out.append(tid)
    return out


def _pure_tool_result_ids(entry: Mapping[str, Any]) -> list[str]:
    msg = entry.get("message")
    msg_obj: Mapping[str, Any] = msg if isinstance(msg, Mapping) else entry
    if parse_optional_bool(entry.get("isMeta")) or parse_optional_bool(msg_obj.get("isMeta")):
        return []
    etype = str(entry.get("type") or msg_obj.get("type") or msg_obj.get("role") or "").lower()
    if etype == "tool_result":
        tid = str(entry.get("tool_use_id") or "").strip()
        return [tid] if tid else []
    if etype != "user":
        return []
    content = msg_obj.get("content")
    if not isinstance(content, list) or not content:
        return []
    tids: list[str] = []
    for blk in content:
        if isinstance(blk, Mapping) and str(blk.get("type") or "").lower() == "tool_result":
            tid = str(blk.get("tool_use_id") or "").strip()
            if tid:
                tids.append(tid)
        elif blk is not None:
            return []
    return tids


def reorder_early_tool_results(entries: Sequence[Any]) -> list[Any]:
    """Defers out-of-order `tool_result` entries until after their matching `tool_use` entry."""
    tool_use_idx: dict[str, int] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            continue
        for tid in _assistant_tool_use_ids(entry):
            tool_use_idx.setdefault(tid, idx)

    if not tool_use_idx:
        return list(entries)

    wait_until: dict[int, list[Any]] = defaultdict(list)
    ordered: list[Any] = []
    for idx, entry in enumerate(entries):
        if isinstance(entry, Mapping):
            pending = [
                tool_use_idx[tid]
                for tid in _pure_tool_result_ids(entry)
                if tool_use_idx.get(tid, -1) > idx
            ]
            if pending:
                wait_until[max(pending)].append(entry)
                continue
        ordered.append(entry)
        if idx in wait_until:
            ordered.extend(wait_until.pop(idx))
    for leftover in wait_until.values():
        ordered.extend(leftover)
    return ordered


def build_control_trajectory_patch(
    etype: str,
    entry: Mapping[str, Any],
    translator: ClaudeCodeTranslator,
) -> dict[str, Any] | None:
    """Applies Claude Code title, agent-name, or permission-mode updates.

    Returns:
        A trajectory patch dict, or `None` when `etype` is not a supported
        control record or the update is empty, unchanged, or suppressed.
    """
    if etype in ("custom-title", "ai-title"):
        custom_title = str(entry.get("customTitle") or "").strip()
        ai_title = str(entry.get("aiTitle") or "").strip()
        if etype == "custom-title" and custom_title:
            translator.has_custom_title = True
            return {"title": custom_title}
        if ai_title and not translator.has_custom_title:
            return {"title": ai_title}
        return None
    if etype == "agent-name":
        role = str(entry.get("agentName") or "").strip()
        if role and role != translator.agent_role:
            translator.agent_role = role
            return {"agent": {"name": "claude-code", "role": role}}
        return None
    if etype == "permission-mode":
        pm = str(entry.get("permissionMode") or "").strip()
        if pm and pm != translator.approval_mode:
            translator.approval_mode = pm
            return build_claude_meta_patch(
                update_agent=False,
                update_env=True,
                model_name="",
                provider=translator.provider,
                version="",
                cwd=translator.cwd,
                git_branch=translator.git_branch,
                approval_mode=translator.approval_mode,
            )
        return None
    return None


CC_TOP_TYPES = frozenset({"assistant", "user", "system", "summary", "tool_result"})
CC_MARKER_TYPES = frozenset(
    {
        "queue-operation",
        "file-history-snapshot",
        "permission-mode",
        "mode",
        "last-prompt",
        "ai-title",
        "custom-title",
        "agent-name",
        "attachment",
        "progress",
    }
)


def is_claude_marker_obj(otype: str, obj: Mapping[str, Any]) -> bool:
    """Returns True when a non-turn Claude Code marker entry identifies Claude Code."""
    if otype == "file-history-snapshot":
        return isinstance(obj.get("snapshot"), Mapping) or "messageId" in obj
    if otype == "queue-operation":
        return "operation" in obj and ("sessionId" in obj or "timestamp" in obj)
    if otype == "attachment":
        return "attachment" in obj and ("sessionId" in obj or "uuid" in obj)
    return (
        "sessionId" in obj
        or "permissionMode" in obj
        or "aiTitle" in obj
        or "customTitle" in obj
        or "agentName" in obj
        or "lastPrompt" in obj
        or "toolUseID" in obj
    )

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

"""Tool output, denial authority, and background-task parsers for Antigravity logs."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp

TOOL_OUTPUT_TYPES = frozenset(
    {
        "GENERIC",
        "RUN_COMMAND",
        "VIEW_FILE",
        "CODE_SEARCH",
        "LIST_DIRECTORY",
        "GREP_SEARCH",
        "CODE_ACTION",
        "FIND",
        "INTERNAL_SEARCH",
        "MCP_TOOL",
        "READ_URL_CONTENT",
        "SEARCH_WEB",
        "COMMAND_STATUS",
        "TOOL_RESPONSE",
    }
)
LITERAL_ARG_KEYS = frozenset(
    {
        "body",
        "code",
        "codecontent",
        "command",
        "commandline",
        "cmd",
        "content",
        "contents",
        "diff",
        "input",
        "message",
        "new_string",
        "old_string",
        "patch",
        "pattern",
        "prompt",
        "query",
        "raw",
        "replacementcontent",
        "script",
        "source",
        "summary",
        "targetcontent",
        "text",
        "title",
        "toolaction",
        "toolsummary",
        "value",
    }
)

_TOOL_OUT_HEADER_RE = re.compile(
    r"^Created At:\s*([^\r\n]+)(?:\r?\nCompleted At:\s*([^\r\n]+))?\r?\n?([\s\S]*)$"
)
_TOOL_EXIT_RE = re.compile(
    r"^(?:The\s+)?[Cc]ommand exited with code\s+(-?\d+)\.?"
    r"(?:[ \t]*(?:Command\s+)?[Oo]utput:\s*|\r?\n\s*(?:(?:Command\s+)?[Oo]utput:\s*)?|\s*$)"
    r"([\s\S]*)$"
)
_TOOL_EXIT_TAIL_RE = re.compile(r"^(?:The\s+)?[Cc]ommand exited with code\s+(-?\d+)\.?$")
_TOOL_HEADER_LINE_RE = re.compile(r"^(?:Created At:[^\r\n]*\r?\n(?:Completed At:[^\r\n]*\r?\n?)?)")
# Harness blocks before the tool ran (hook denials, hook crashes, and hard
# permission boundaries): policy or infrastructure decisions, not tool failures.
_POLICY_DENIAL_RE = re.compile(
    r"tool call denied by (?:a )?pre-tool hook"
    r'|JSON hook "[^"]*PreToolUse[^"]*" failed'
    r"|Matches hardcoded system protection boundary rule"
    r"|unexpected user interaction type: not permission"
    r"|Permission prompt for action\s+'[^']+'\s+on"
    r" target\s+'[\s\S]{0,1200}?'\s+"
    r"(?:was denied|timed out waiting for user response)",
    re.IGNORECASE,
)
_STEP_ERROR_PREFIX = "Encountered error in step execution:"
# The user answered a permission prompt with "deny": a user rejection.
_USER_DENIED_RE = re.compile(r"\buser denied permission\b", re.IGNORECASE)
_STANDALONE_USER_REJECTED_RE = re.compile(r"^user rejected the tool call\.?$", re.IGNORECASE)
_BACKGROUND_TASK_RE = re.compile(r"^Tool is running as a background task with task id:\s*(\S+)")
_TASK_FINISHED_HEAD_RE = re.compile(r'Task id "([^"]+)" finished with result:')
_TASK_LOG_TAIL_LINE_RE = re.compile(r"^Log: \S+$")
_MAX_REPEATED_HEADERS = 256
_POLICY_SCAN_MAX_CHARS = 2000
_REASON_MAX_CHARS = 500


def parse_task_finished(content_text: str) -> tuple[str, str] | None:
    """Extracts `(task_id, result_text)` from a background-task completion message."""
    text = content_text or ""
    head = _TASK_FINISHED_HEAD_RE.search(text)
    if not head:
        return None
    task_id = head.group(1)
    raw_result = text[head.end() :]
    trimmed_end = raw_result.rstrip()
    nl = trimmed_end.rfind("\n")
    if nl != -1 and _TASK_LOG_TAIL_LINE_RE.fullmatch(trimmed_end[nl + 1 :].lstrip()):
        return task_id, trimmed_end[:nl].strip()
    return task_id, raw_result.strip()


def parse_tool_output(raw_content: str) -> dict[str, Any]:
    """Parses timestamps, exit codes, denial authority, and background tasks from tool output."""
    text = (raw_content or "").strip()
    header_match = _TOOL_OUT_HEADER_RE.fullmatch(text)
    created_str = ""
    completed_str = ""
    body = text
    if header_match:
        created_str = normalize_timestamp(header_match.group(1).strip())
        completed_str = normalize_timestamp(
            (header_match.group(2) or "").strip() or header_match.group(1).strip()
        )
        body = header_match.group(3).strip()

    # Some records repeat the timestamp header; strip duplicates up to a safe bound.
    for _ in range(_MAX_REPEATED_HEADERS):
        dup = _TOOL_HEADER_LINE_RE.match(body)
        if not dup:
            break
        body = body[dup.end() :].lstrip()

    exit_code: int | None = None
    clean_output = body
    if body.startswith(_STEP_ERROR_PREFIX):
        clean_output = body[len(_STEP_ERROR_PREFIX) :].strip()
    exit_match = _TOOL_EXIT_RE.fullmatch(body)
    if exit_match:
        try:
            exit_code = int(exit_match.group(1))
        except ValueError:
            exit_code = None
        clean_output = exit_match.group(2).strip()
    else:
        trimmed = clean_output.rstrip()
        if trimmed:
            nl = trimmed.rfind("\n")
            tail_match = _TOOL_EXIT_TAIL_RE.fullmatch(trimmed[nl + 1 :].strip())
            if tail_match:
                try:
                    exit_code = int(tail_match.group(1))
                except ValueError:
                    exit_code = None
                clean_output = trimmed[:nl].strip() if nl != -1 else ""

    policy_reason = ""
    if body.startswith("Encountered error in") and _POLICY_DENIAL_RE.search(
        body[:_POLICY_SCAN_MAX_CHARS]
    ):
        policy_reason = body.split(":", 1)[1].strip() if ":" in body else body
    user_denied = ""
    if body.startswith("Encountered error in") and _USER_DENIED_RE.search(
        body[:_POLICY_SCAN_MAX_CHARS]
    ):
        user_denied = body.split(":", 1)[1].strip() if ":" in body else body
    elif _STANDALONE_USER_REJECTED_RE.fullmatch(body):
        user_denied = body
    bg_match = _BACKGROUND_TASK_RE.match(body)
    background_task = bg_match.group(1) if bg_match else ""
    is_err = (
        not policy_reason
        and not user_denied
        and not background_task
        and (
            (exit_code is not None and exit_code != 0)
            or body.startswith(("Encountered error in", "Error invalid tool call"))
        )
    )
    return {
        "errored": is_err,
        "output": clean_output,
        "created_at": created_str,
        "completed_at": completed_str,
        "exit_code": exit_code,
        "policy_denial": policy_reason[:_REASON_MAX_CHARS],
        "user_denied": user_denied[:_REASON_MAX_CHARS],
        "background_task": background_task,
    }


def build_approval_from_parsed(parsed_out: Mapping[str, Any]) -> dict[str, str] | None:
    """Builds an ATIF approval rejection payload from parsed denial flags."""
    if parsed_out.get("policy_denial"):
        return {
            "decision": "rejected",
            "authority": "policy",
            "reason": str(parsed_out["policy_denial"]),
        }
    if parsed_out.get("user_denied"):
        return {
            "decision": "rejected",
            "authority": "user",
            "reason": str(parsed_out["user_denied"]),
        }
    return None

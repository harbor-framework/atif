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

"""Schema-matrix validation for every CanonicalAction variant emitted by adapters."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters._common import canonicalize_action, make_atif_event
from atif.v2 import CanonicalAction

from ._compat import validate_events_strict

_MATRIX: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
    ("shell_command", "Bash", {"command": "echo hi"}, {"cwd": "/repo", "exit_code": 0}),
    (
        "shell_command",
        "run_command",
        {"CommandLine": "pytest -q", "task_id": "t-1"},
        {"exit_code": 1},
    ),
    ("shell_send_input", "write_stdin", {"task_id": "t-1", "input": "y\n"}, {}),
    ("task_status", "manage_task", {"Action": "status", "TaskId": "t-1"}, {}),
    ("task_list", "manage_task", {"Action": "list"}, {}),
    ("task_stop", "manage_task", {"Action": "stop", "TaskId": "t-1"}, {}),
    ("file_read", "Read", {"file_path": "/repo/a.py", "offset": 1, "limit": 20}, {"cwd": "/repo"}),
    (
        "file_write",
        "Edit",
        {"file_path": "/repo/a.py", "old_string": "foo", "new_string": "bar"},
        {"cwd": "/repo"},
    ),
    (
        "file_write",
        "Write",
        {"file_path": "/repo/b.py", "content": "x = 1\n"},
        {"cwd": "/repo"},
    ),
    (
        "file_write",
        "apply_patch",
        {"input": "*** Begin Patch\n*** Add File: c.py\n+1\n*** End Patch"},
        {},
    ),
    (
        "file_write",
        "apply_patch",
        {"input": "*** Begin Patch\n*** Update File: a.py\n@@ -1 +1 @@\n-foo\n+bar\n*** End Patch"},
        {},
    ),
    ("file_delete", "delete_file", {"path": "old.py"}, {}),
    (
        "file_delete",
        "apply_patch",
        {"input": "*** Begin Patch\n*** Delete File: dead.py\n*** End Patch"},
        {},
    ),
    ("file_move", "move_file", {"source": "a.py", "destination": "b.py"}, {}),
    ("file_search", "Grep", {"pattern": "TODO", "path": "src"}, {}),
    ("file_list", "Glob", {"pattern": "**/*.py", "path": "src"}, {}),
    ("search", "search_web", {"query": "ATIF v2"}, {}),
    ("web_fetch", "web_fetch", {"url": "https://example.com"}, {}),
    ("subagent", "invoke_subagent", {"subagent_type": "researcher", "prompt": "check"}, {}),
    ("message_send", "send_message", {"recipient": "peer-1", "message": "done"}, {}),
    ("elicitation", "ask_question", {"question": "Continue?"}, {}),
    ("timer", "schedule", {"DurationSeconds": 10, "Prompt": "check"}, {}),
    ("skill_activate", "Skill", {"skill": "deploy"}, {}),
    ("skill_activate", "load_deploy_skill", {}, {}),
    ("skill_reference", "read_deploy_skill", {"path": "SKILL.md"}, {}),
    ("skill_reference", "Read", {"file_path": "/repo/skills/deploy/SKILL.md"}, {}),
    ("skill_script", "run_demo_skill", {"script_name": "run.py", "args": "--fast"}, {}),
    ("skill_script", "execute_demo_skill", {}, {}),
    (
        "skill_script",
        "Bash",
        {"command": "python skills/demo/scripts/check.py --all"},
        {"cwd": "/repo", "exit_code": 2},
    ),
    ("resource_discovery", "skill_search", {"query": "deploy"}, {}),
    ("resource_discovery", "list_deploy_skills", {}, {}),
    ("mcp_tool", "mcp__docs__lookup", {"q": "spec"}, {}),
    ("shell_command", "mcp__runner__bash", {"command": "pwd"}, {}),
    ("mcp_tool", "call_mcp_tool", {"ServerName": "gh", "ToolName": "list_prs"}, {}),
    (
        "multi",
        "apply_patch",
        {
            "input": (
                "*** Begin Patch\n*** Add File: x.py\n+1\n*** Add File: y.py\n+2\n*** End Patch"
            )
        },
        {},
    ),
    (
        "multi",
        "invoke_subagent",
        {
            "Subagents": [
                {"Role": "a", "Prompt": "p1"},
                {"Role": "b", "Prompt": "p2"},
            ]
        },
        {},
    ),
]


@pytest.mark.parametrize(("expected_type", "tool_name", "args", "kwargs"), _MATRIX)
def test_canonical_action_validates_strictly(
    expected_type: str,
    tool_name: str,
    args: dict[str, Any],
    kwargs: dict[str, Any],
) -> None:
    """Every emitted canonical action passes Pydantic and ``atif.validate()``."""
    canon = canonicalize_action(tool_name, args, **kwargs)
    assert canon is not None, (tool_name, args)
    model = CanonicalAction.model_validate(canon)
    assert canon.get("type", model.type) == expected_type

    events = [
        make_atif_event(
            trajectory_id="t-mat",
            event_id="e1",
            timestamp="2026-10-30T10:00:00Z",
            trajectory={"agent": {"name": "matrix"}},
        ),
        make_atif_event(
            trajectory_id="t-mat",
            event_id="e2",
            timestamp="2026-10-30T10:00:01Z",
            step={
                "source": "agent",
                "content": [{"action_id": "a1"}],
                "actions": [
                    {
                        "action_id": "a1",
                        "type": "tool",
                        "name": tool_name,
                        "arguments": args,
                        "canonical": canon,
                        "start_time": "2026-10-30T10:00:01Z",
                        "end_time": "2026-10-30T10:00:01Z",
                    }
                ],
                "start_time": "2026-10-30T10:00:01Z",
                "end_time": "2026-10-30T10:00:01Z",
            },
        ),
    ]
    validate_events_strict(events)


def test_canonical_edit_diff_without_trailing_newline() -> None:
    """Edit diffs without trailing newlines keep removal and addition on separate lines."""
    canon = canonicalize_action(
        "Edit", {"file_path": "a.py", "old_string": "foo", "new_string": "bar"}
    )
    assert canon is not None
    diff = canon["file_write"]["diff"]
    assert "-foo+bar" not in diff
    assert "-foo\n" in diff and "+bar\n" in diff

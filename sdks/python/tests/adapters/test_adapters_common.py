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

"""Unit tests for shared adapter utilities in `adapters/_common`."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters._common import (
    canonicalize_action,
    consolidate_events,
    make_atif_event,
)


def test_make_atif_event_optional_fields_and_validation() -> None:
    ev = make_atif_event(
        session_id="sess-1",
        trajectory_id="traj-1",
        event_id="ev-1",
        timestamp="",
        branch={"after_event_id": "ev-0"},
        response_id="resp-1",
        seq=7,
        step={"source": "user", "content": [{"text": "hi"}]},
    )
    assert ev["type"] == "event"
    assert ev["session_id"] == "sess-1"
    assert ev["trajectory_id"] == "traj-1"
    inner = ev["event"]
    assert inner["seq"] == 7
    assert inner["branch"] == {"after_event_id": "ev-0"}
    assert inner["response_id"] == "resp-1"
    assert "T" in inner["timestamp"]

    with pytest.raises(ValueError, match="must specify one of"):
        make_atif_event(
            session_id="sess-1",
            trajectory_id="traj-1",
            event_id="ev-bad0",
            timestamp="2026-01-01T00:00:00Z",
        )
    with pytest.raises(ValueError, match="must specify one of"):
        make_atif_event(
            session_id="sess-1",
            trajectory_id="traj-1",
            event_id="ev-bad2",
            timestamp="2026-01-01T00:00:00Z",
            trajectory={"agent": {"name": "a"}},
            step={"source": "user"},
        )


def test_consolidate_events_trajectory_and_bundle_modes() -> None:
    events = [
        make_atif_event(
            session_id="s1",
            trajectory_id="t1",
            event_id="e1",
            timestamp="2026-01-01T00:00:00Z",
            trajectory={"agent": {"name": "agent-a"}},
        ),
        make_atif_event(
            session_id="s1",
            trajectory_id="t1",
            event_id="e2",
            timestamp="2026-01-01T00:00:01Z",
            step={"source": "user", "content": [{"text": "hello"}]},
        ),
    ]
    traj = consolidate_events(events, bundle=False)
    assert traj.trajectory_id == "t1"
    assert len(traj.steps) == 1

    doc = consolidate_events(events, bundle=True, self_contained=True)
    assert doc.meta.document_type == "trajectories"
    assert doc.trajectories[0].trajectory_id == "t1"


def _without_type(d: dict[str, Any] | None) -> dict[str, Any] | None:
    return {k: v for k, v in d.items() if k != "type"} if isinstance(d, dict) else d


def test_canonicalize_action_shell_command_list_and_task_id() -> None:
    out = canonicalize_action(
        "bash",
        {"command": ["echo", "ok"], "task_id": "tsk-1"},
        cwd="/workspace",
        exit_code=0,
    )
    assert out == {
        "type": "shell_command",
        "shell_command": {
            "command": "echo ok",
            "cwd": "/workspace",
            "exit_code": 0,
            "task_id": "tsk-1",
        },
    }


def test_canonicalize_action_mcp_and_blank_tools() -> None:
    assert canonicalize_action("   ", {}) is None

    assert canonicalize_action("unknown_tool", None) is None

    prefixed = canonicalize_action("mcp__docs__bash", {"command": "pwd"})
    assert prefixed == {
        "type": "shell_command",
        "mcp": {"server_name": "docs", "tool_name": "bash"},
        "shell_command": {"command": "pwd"},
    }

    pure_mcp = canonicalize_action(
        "call_mcp_tool",
        {"ServerName": "issue-tracker", "ToolName": "get_issue"},
    )
    assert pure_mcp == {
        "type": "mcp_tool",
        "mcp": {"server_name": "issue-tracker", "tool_name": "get_issue"},
    }

    wrapped_unknown = canonicalize_action(
        "custom_rpc",
        {"server_name": "auth", "tool_name": "check"},
    )
    assert wrapped_unknown == {
        "type": "mcp_tool",
        "mcp": {"server_name": "auth", "tool_name": "check"},
    }

    assert canonicalize_action("mcp__custom__do_work", {}) == {
        "type": "mcp_tool",
        "mcp": {"server_name": "custom", "tool_name": "do_work"},
    }


@pytest.mark.parametrize(
    ("tool_name", "args", "extra_attrs", "expected"),
    [
        (
            "write_stdin",
            {"TaskId": "t1", "Input": "y\n"},
            None,
            {"shell_send_input": {"task_id": "t1", "input": "y\n"}},
        ),
        (
            "manage_task",
            {"Action": "send_input", "task_id": "t2", "chars": "stop"},
            None,
            {"shell_send_input": {"task_id": "t2", "input": "stop"}},
        ),
        (
            "manage_task",
            {"Action": "status", "TaskId": "t3"},
            None,
            {"task_status": {"task_id": "t3"}},
        ),
        (
            "manage_task",
            {"action": "list"},
            None,
            {"task_list": {}},
        ),
        (
            "manage_task",
            {"Action": "cancel", "shell_id": "sh-9"},
            None,
            {"task_stop": {"task_id": "sh-9"}},
        ),
        (
            "invoke_subagent",
            {"prompt": "scan"},
            {"subagent.name": "scanner", "subagent.trajectory_id": "sub-1"},
            {
                "type": "subagent",
                "subagent": {"agent_name": "scanner", "trajectory_id": "sub-1", "prompt": "scan"},
            },
        ),
        (
            "helper_call",
            {"task": "audit"},
            {"subagent.name": "auditor"},
            {"type": "subagent", "subagent": {"agent_name": "auditor", "prompt": "audit"}},
        ),
        (
            "read_file",
            {"AbsolutePath": "/workspace/a.py", "StartLine": 10, "EndLine": True},
            None,
            {"file_read": {"scope": "workspace", "path": "/workspace/a.py", "line_start": 10}},
        ),
        (
            "read_file",
            {"path": "/etc/passwd", "StartLine": 1, "EndLine": 5},
            None,
            {
                "file_read": {
                    "scope": "computer",
                    "path": "/etc/passwd",
                    "line_start": 1,
                    "line_end": 5,
                }
            },
        ),
        (
            "grep_search",
            {"Pattern": "TODO", "SearchPath": "/workspace/src"},
            None,
            {
                "file_search": {
                    "scope": "workspace",
                    "query": "TODO",
                    "directory": "/workspace/src",
                }
            },
        ),
        (
            "list_dir",
            {"DirectoryPath": "/workspace/tests", "glob_pattern": "*.py"},
            None,
            {
                "file_list": {
                    "scope": "workspace",
                    "directory": "/workspace/tests",
                    "glob_pattern": "*.py",
                }
            },
        ),
        (
            "list_dir",
            {"path": "src"},
            None,
            {"file_list": {"scope": "workspace", "directory": "src"}},
        ),
        (
            "move_file",
            {"src": "a.py", "dst": "b.py"},
            None,
            {"file_move": {"scope": "workspace", "source": "a.py", "destination": "b.py"}},
        ),
        (
            "send_message",
            {"recipient": "coord", "message": "ready", "task_id": "tsk-2"},
            None,
            {
                "message_send": {
                    "message": "ready",
                    "recipients": [{"trajectory_id": "coord"}],
                    "task_id": "tsk-2",
                }
            },
        ),
        (
            "ask_question",
            {"questions": [{"question": "Proceed?"}], "options": ["yes", "no"]},
            None,
            {"elicitation": {"question": "Proceed?", "choices": ["yes", "no"]}},
        ),
        (
            "schedule",
            {"Prompt": "ping", "DurationSeconds": 10, "CronExpression": "*/5 * * * *"},
            None,
            {"timer": {"prompt": "ping", "duration_sec": 10.0, "cron_expression": "*/5 * * * *"}},
        ),
        (
            "activate_skill",
            {"skill": "vcs", "args": "diff"},
            None,
            {"type": "skill_activate", "skill_activate": {"skill_name": "vcs", "prompt": "diff"}},
        ),
        (
            "search_web",
            {"query": "otel semconv"},
            None,
            {"search": {"query": "otel semconv", "source": "web"}},
        ),
        (
            "web_fetch",
            {"Url": "https://example.invalid/spec"},
            None,
            {"web_fetch": {"url": "https://example.invalid/spec"}},
        ),
        (
            "skill_search",
            {"query": "coverage"},
            None,
            {
                "type": "resource_discovery",
                "resource_discovery": {"query": "coverage", "types": ["skill"]},
            },
        ),
    ],
)
def test_canonicalize_action_fallback_tools(
    tool_name: str,
    args: dict[str, Any],
    extra_attrs: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    assert _without_type(
        canonicalize_action(tool_name, args, extra_attrs=extra_attrs)
    ) == _without_type(expected)


def test_canonicalize_action_file_write_variants() -> None:
    patch_diff = "*** Begin Patch\n*** Update File: pkg/mod.py\n@@ -1 +1 @@\n-a\n+b"
    patched = canonicalize_action("apply_patch", {"patch": patch_diff})
    assert patched is not None and patched["type"] == "file_write"
    assert patched["file_write"]["path"] == "pkg/mod.py"
    assert patched["file_write"]["scope"] == "workspace"
    assert patched["file_write"]["operation"] == "edit"
    assert "@@ -1 +1 @@\n-a\n+b" in patched["file_write"]["diff"]

    old_new = canonicalize_action(
        "edit_file",
        {"file_path": "x.py", "old_string": "a\n", "new_string": "b\n"},
    )
    assert old_new is not None and "@@" in old_new["file_write"]["diff"]

    repl = canonicalize_action(
        "replace_file_content",
        {"TargetFile": "y.py", "TargetContent": "old\n", "ReplacementContent": "new\n"},
    )
    assert repl is not None and "@@" in repl["file_write"]["diff"]

    empty = canonicalize_action("write_file", {"file_path": "z.py", "content": "same"})
    assert empty == {"type": "file_write", "file_write": {"scope": "workspace", "path": "z.py"}}

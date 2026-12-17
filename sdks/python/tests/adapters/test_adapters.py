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

"""Unit tests for the Claude Code harness translator."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.claude_code.norm import looks_like_claude_code
from atif.adapters.claude_code.translator import (
    translate_claude_code,
    translate_claude_code_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def _validate_events(events: list[dict[str, Any]]) -> list[EventRecord]:
    assert events, "Expected at least one ATIF event record"
    return [EventRecord.model_validate(ev) for ev in events]


# ---------------------------------------------------------------------------
# Claude Code Translator Tests
# ---------------------------------------------------------------------------


def test_claude_code_message_id_merge_tokens_tools_compaction_and_rewind() -> None:
    entries = [
        {
            "type": "user",
            "uuid": "u-1",
            "parentUuid": None,
            "sessionId": "cc-sess-1",
            "cwd": "/workspace/proj",
            "timestamp": "2026-10-10T10:00:00Z",
            "message": {"role": "user", "content": "Read foo.py and bar.py"},
        },
        # Parallel assistant slices sharing message.id (`msg_01ABC`) -> response_id coalesce!
        {
            "type": "assistant",
            "uuid": "a-1a",
            "parentUuid": "u-1",
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:00:01Z",
            "message": {
                "id": "msg_01ABC",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "thinking", "thinking": "Checking both files."}],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 30,
                    "output_tokens": 10,
                },
            },
        },
        {
            "type": "assistant",
            "uuid": "a-1b",
            "parentUuid": "a-1a",
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:00:02Z",
            "message": {
                "id": "msg_01ABC",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "Read",
                        "input": {"file_path": "/workspace/proj/foo.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tu_2",
                        "name": "Read",
                        "input": {"file_path": "/workspace/proj/bar.py"},
                    },
                ],
                "usage": {
                    "input_tokens": 20,
                    "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 30,
                    "output_tokens": 45,
                },
            },
        },
        # User turn carrying BOTH tool results -> 1-to-K action update events.
        {
            "type": "user",
            "uuid": "u-2",
            "parentUuid": "a-1b",
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:00:03Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1", "content": "foo contents"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_2",
                        "content": "Permission error",
                        "is_error": True,
                    },
                ],
            },
        },
        # Compaction boundary + compact summary
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "sys-c1",
            "parentUuid": "u-2",
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:00:04Z",
            "compactMetadata": {"trigger": "auto", "preTokens": 120000},
        },
        {
            "type": "user",
            "uuid": "u-csum",
            "parentUuid": "sys-c1",
            "isCompactSummary": True,
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:00:05Z",
            "message": {"role": "user", "content": "Summary: inspected foo.py."},
        },
        # Rewind branch rooted back at `u-1` (`parentUuid` rewind -> child trajectory)!
        {
            "type": "assistant",
            "uuid": "a-alt",
            "parentUuid": "u-1",
            "sessionId": "cc-sess-1",
            "timestamp": "2026-10-10T10:01:00Z",
            "message": {
                "id": "msg_02ALT",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Alternative answer after rewind."}],
                "usage": {"input_tokens": 25, "output_tokens": 12},
            },
        },
    ]
    jsonl = "\n".join(json.dumps(x) for x in entries) + "\n"
    assert looks_like_claude_code(jsonl)

    events = translate_claude_code_to_atif_events(jsonl)
    _validate_events(events)

    # Check shared response_id on parallel slices
    slices = [ev for ev in events if ev.get("event", {}).get("response_id") == "msg_01ABC"]
    assert len(slices) >= 2

    doc_dict = translate_claude_code(jsonl)
    doc = AtifTrajectoriesDocument.model_validate(doc_dict)
    assert doc.sessions and doc.sessions[0].session_id == "cc-sess-1"
    assert len(doc.trajectories) == 2

    main_traj, rewind_traj = doc.trajectories
    assert rewind_traj.trajectory.parent_trajectory_id == main_traj.trajectory_id
    assert rewind_traj.trajectory.parent_reason == "rewind"
    # Winning trunk (`trajectories[0]`) holds the post-rewind continuation: u-1 -> a-alt.
    assert [s.source for s in main_traj.steps] == ["user", "agent"]
    assert main_traj.steps[1].message_text == "Alternative answer after rewind."

    # Off-trunk branch (`trajectories[1]`) holds the abandoned pre-rewind branch.
    assert [s.source for s in rewind_traj.steps] == ["agent", "system"]
    agent_steps = [s for s in rewind_traj.steps if s.source == "agent"]
    assert len(agent_steps) == 1
    m = agent_steps[0].metrics
    assert m is not None
    assert m.input_tokens == 150
    assert m.cache_read_tokens == 100
    assert m.cache_write_tokens == 30
    assert m.output_tokens == 45
    assert agent_steps[0].actions is not None and len(agent_steps[0].actions) == 2
    assert agent_steps[0].actions[0].output_text == "foo contents"
    assert agent_steps[0].actions[1].errored is True

    # Compaction coalesced into system step on the pre-rewind branch
    comp_steps = [s for s in rewind_traj.steps if s.source == "system" and s.compaction is not None]
    assert len(comp_steps) == 1
    assert comp_steps[0].compaction is not None
    assert comp_steps[0].compaction.tokens_before == 120000
    assert comp_steps[0].compaction.summary == "Summary: inspected foo.py."

    # Shell tool calls without explicit exit_code text do NOT fabricate synthetic 0 / 1 exit codes;
    # real recorded exit codes are preserved.
    bash_jsonl = (
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "bu1",
                        "sessionId": "cc-bash",
                        "timestamp": "2026-10-10T10:00:00Z",
                        "message": {"role": "user", "content": "Run echo and false"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "ba1",
                        "parentUuid": "bu1",
                        "sessionId": "cc-bash",
                        "timestamp": "2026-10-10T10:00:01Z",
                        "message": {
                            "id": "m_b1",
                            "role": "assistant",
                            "stop_reason": "tool_use",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "b1",
                                    "name": "Bash",
                                    "input": {"command": "echo ok"},
                                },
                                {
                                    "type": "tool_use",
                                    "id": "b2",
                                    "name": "Bash",
                                    "input": {"command": "false"},
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "bu2",
                        "parentUuid": "ba1",
                        "sessionId": "cc-bash",
                        "timestamp": "2026-10-10T10:00:02Z",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "b1",
                                    "is_error": False,
                                    "content": "ok\n",
                                },
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "b2",
                                    "is_error": True,
                                    "content": "Exit code: 2\nfailed",
                                },
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    bash_doc = AtifTrajectoriesDocument.model_validate(translate_claude_code(bash_jsonl))
    bash_acts = bash_doc.trajectories[0].steps[1].actions
    assert bash_acts is not None and len(bash_acts) == 2
    assert bash_acts[0].canonical is not None and bash_acts[0].canonical.shell_command is not None
    assert bash_acts[0].canonical.shell_command.exit_code is None
    assert bash_acts[1].canonical is not None and bash_acts[1].canonical.shell_command is not None
    assert bash_acts[1].canonical.shell_command.exit_code == 2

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

"""Unit tests for the Antigravity harness translator."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from atif.adapters.antigravity import (
    looks_like_antigravity,
    translate_antigravity,
    translate_antigravity_to_atif_events,
)
from atif.adapters.antigravity.tool_output import parse_tool_output
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def _validate_events(events: list[dict[str, Any]]) -> list[EventRecord]:
    assert events, "Expected at least one ATIF event record"
    return [EventRecord.model_validate(ev) for ev in events]


def _proto_varint(value: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            buf.append(chunk | 0x80)
        else:
            buf.append(chunk)
            break
    return bytes(buf)


def _proto_len_field(field_num: int, payload: bytes) -> bytes:
    return _proto_varint((field_num << 3) | 2) + _proto_varint(len(payload)) + payload


def test_antigravity_transcript_context_summary_tools_and_subagent() -> None:
    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-10T12:00:00Z",
            "content": (
                "<CONTEXT_SUMMARY>\nPrevious summary context.\n</CONTEXT_SUMMARY>\n"
                "<USER_REQUEST>\nRun status check.\n</USER_REQUEST>"
            ),
        },
        {
            "step_index": 1,
            "type": "CHECKPOINT",
            "created_at": "2026-10-10T12:00:00.500Z",
            "checkpoint": {"trigger": "auto"},
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "thinking": "Let us delegate to researcher.",
            "tool_calls": [
                {
                    "id": "ag_tc_1",
                    "name": "invoke_subagent",
                    "arguments": {"subagent_type": "researcher", "prompt": "Find docs"},
                }
            ],
            "model": "gemini-4-neon",
            "usage": {
                "promptTokenCount": 300,
                "cachedContentTokenCount": 180,
                "candidatesTokenCount": 50,
                "thoughtsTokenCount": 15,
            },
        },
        {
            "step_index": 3,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:04Z",
            "tool_call_id": "ag_tc_1",
            "content": (
                "Created At: 2026-10-10T12:00:02Z\n"
                "Completed At: 2026-10-10T12:00:04Z\n"
                "Command output line\nThe command exited with code 0"
            ),
        },
    ]
    jsonl = "\n".join(json.dumps(x) for x in lines) + "\n"
    assert looks_like_antigravity(jsonl)

    events = translate_antigravity_to_atif_events(jsonl, session_id="ag-conv-1")
    _validate_events(events)

    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(jsonl, session_id="ag-conv-1")
    )
    assert doc.sessions and doc.sessions[0].session_id == "ag-conv-1"
    steps = doc.trajectories[0].steps
    assert any(s.source == "system" and s.compaction is not None for s in steps)
    user_steps = [s for s in steps if s.source == "user"]
    assert user_steps[0].message_text == "Run status check."

    agent_steps = [s for s in steps if s.source == "agent"]
    assert agent_steps[0].metrics is not None
    assert agent_steps[0].metrics.input_tokens == 300
    assert agent_steps[0].metrics.cache_read_tokens == 180
    assert agent_steps[0].metrics.reasoning_tokens == 15
    assert agent_steps[0].actions is not None
    assert agent_steps[0].actions[0].errored is False
    assert agent_steps[0].actions[0].output_text == "Command output line"
    assert parse_tool_output(str(lines[3]["content"]))["exit_code"] == 0
    assert agent_steps[0].actions[0].canonical is not None
    assert agent_steps[0].actions[0].canonical.subagent is not None


def test_antigravity_midturn_subagent_callback_does_not_hijack_parent_and_companion_model_backfills(
    tmp_path: Path,
) -> None:
    tid = "12345678-1234-4123-8123-123456789abc"
    root = tmp_path / ".gemini" / "antigravity"
    logs_dir = root / "brain" / tid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    conv_dir = root / "conversations"
    conv_dir.mkdir(parents=True)

    # Encode minimal companion DB gen_metadata row with model_id + last_step_index
    chat_meta = _proto_len_field(19, b"gemini-3.8-flash") + _proto_len_field(
        20, _proto_len_field(1, b"last_step_index") + _proto_len_field(2, b"0")
    )
    gen_meta = _proto_len_field(1, chat_meta)
    db_path = conv_dir / f"{tid}.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE steps (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO steps VALUES (1)")
        conn.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO gen_metadata (id, data) VALUES (1, ?)", (gen_meta,))
        conn.commit()
    finally:
        conn.close()

    parent_uuid = "11111111-1111-4111-8111-111111111111"
    child_uuid = "22222222-2222-4222-8222-222222222222"
    transcript = logs_dir / "transcript.jsonl"
    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-10T12:00:00Z",
            "content": "<USER_REQUEST>\nBuild feature\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "content": "Spawning helper.",
        },
        # Child callback delivered later as SYSTEM_MESSAGE must NOT overwrite parent_trajectory_id!
        {
            "step_index": 2,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-10-10T12:01:00Z",
            "content": (
                f"[Message] timestamp=2026-10-10T12:01:00Z sender={child_uuid} "
                "priority=MESSAGE_PRIORITY_LOW content=DONE!"
            ),
        },
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(
            transcript.read_text(encoding="utf-8"),
            filename=str(transcript),
            agent_name="custom-agent",
            lookup_companion_db=True,
        )
    )
    traj = doc.trajectories[0].trajectory
    assert traj.parent_trajectory_id is None
    assert traj.agent is not None
    assert traj.agent.name == "custom-agent"
    assert traj.agent.model is not None
    assert traj.agent.model.name == "gemini-3.8-flash"

    # When [Message] SYSTEM_MESSAGE arrives BEFORE any non-system turn, parent_trajectory_id IS set.
    sub_jsonl = (
        json.dumps(
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-10-10T12:00:00Z",
                "content": (
                    f"[Message] timestamp=2026-10-10T12:00:00Z sender={parent_uuid} "
                    "priority=MESSAGE_PRIORITY_NORMAL content=Do task"
                ),
            }
        )
        + "\n"
    )
    sub_events = translate_antigravity_to_atif_events(sub_jsonl, filename=str(transcript))
    sub_doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(sub_jsonl, filename=str(transcript))
    )
    assert sub_events
    assert sub_doc.trajectories[0].trajectory.parent_trajectory_id == parent_uuid


def test_antigravity_sibling_context_summary_and_standalone_user_rejection() -> None:
    from atif.adapters.antigravity.parser import parse_user_turn
    from atif.adapters.antigravity.tool_output import build_approval_from_parsed

    raw = (
        "<CONTEXT_SUMMARY>\nPrior work.\n[Current session: helper-agent]\n</CONTEXT_SUMMARY>\n"
        "<USER_REQUEST>\nContinue.\n</USER_REQUEST>"
    )
    prompt, session_tag, summaries = parse_user_turn(raw)
    assert prompt == "Continue."
    assert session_tag == "helper-agent"
    assert len(summaries) == 1 and "Prior work." in summaries[0]

    # Standalone user rejection records user-authority approval rejection without errored=True.
    rejected = parse_tool_output("User rejected the tool call.")
    assert rejected["errored"] is False
    assert build_approval_from_parsed(rejected) == {
        "decision": "rejected",
        "authority": "user",
        "reason": "User rejected the tool call.",
    }
    # Command stdout containing the phrase is not misclassified as a standalone rejection.
    stdout_only = parse_tool_output(
        "Created At: 2026-10-10T12:00:00Z\n"
        "User rejected the tool call.\n"
        "The command exited with code 0"
    )
    assert build_approval_from_parsed(stdout_only) is None


def test_antigravity_metrics_only_planner_preserves_pending_calls() -> None:
    records = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "model": "gemini-4-neon",
            "tool_calls": [{"id": "x", "name": "run_command", "arguments": {"command": "pytest"}}],
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:01Z",
            "usage": {"promptTokenCount": 50, "candidatesTokenCount": 10},
        },
        {
            "step_index": 2,
            "type": "RUN_COMMAND",
            "created_at": "2026-10-10T12:00:02Z",
            "call_id": "x",
            "content": "The command exited with code 0\n1 passed",
        },
    ]
    jsonl = "\n".join(json.dumps(r) for r in records) + "\n"
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(jsonl, session_id="ag-pend")
    )
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 1
    assert actions[0].action_id == "x"
    assert actions[0].name == "run_command"
    assert actions[0].canonical is not None and actions[0].canonical.shell_command is not None
    assert actions[0].canonical.shell_command.exit_code == 0

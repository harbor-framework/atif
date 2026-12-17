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

from atif import adapters
from atif.adapters.antigravity.parser import looks_like_antigravity
from atif.adapters.antigravity.runner import (
    translate_antigravity,
    translate_antigravity_to_atif_events,
)
from atif.adapters.antigravity.tool_output import parse_tool_output
from atif.v2 import AtifTrajectoriesDocument, EventRecord, TrajectoryWithSteps

from ._compat import validate_events_strict, validate_trajectories_document_strict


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


def test_antigravity_detection_exclusions_and_discovery_dedup(tmp_path: Path) -> None:
    # Excludes other harnesses (even with top-level thinking) and generic non-Antigravity logs.
    assert (
        looks_like_antigravity({"source": "SYSTEM", "level": "INFO", "message": "booted"}) is False
    )
    assert looks_like_antigravity({"thinking": False, "settings": {}}) is False
    assert looks_like_antigravity({"step_index": "0", "foo": "bar"}) is False
    assert looks_like_antigravity({"step_index": True, "foo": "bar"}) is False
    assert (
        looks_like_antigravity(
            {
                "sessionId": "cc-1",
                "type": "assistant",
                "thinking": "hi",
                "message": {"role": "assistant", "content": "ok"},
            }
        )
        is False
    )
    assert (
        looks_like_antigravity(
            {"role": "assistant", "thinking": "hi", "message": {"content": "ok"}}
        )
        is False
    )
    assert looks_like_antigravity({"schema_version": "ATIF-v1.6", "steps": []}) is False
    assert looks_like_antigravity({"resourceSpans": []}) is False
    # detect_adapter does not misclassify Claude/Cursor logs with a "thinking" field as antigravity.
    cursor_with_thinking = json.dumps(
        {"role": "assistant", "thinking": "x", "message": {"content": "hi"}}
    )
    assert adapters.detect_adapter_bytes(cursor_with_thinking) == "cursor"
    claude_with_thinking = json.dumps(
        {
            "sessionId": "cc-1",
            "type": "assistant",
            "thinking": "x",
            "message": {"role": "assistant", "content": "hi"},
        }
    )
    assert adapters.detect_adapter_bytes(claude_with_thinking) == "claude-code"

    # discover_sessions deduplicates transcript_full vs transcript for root=brain/ and agent=None.
    uid = "11111111-2222-4333-8444-555555555555"
    logs_dir = tmp_path / "brain" / uid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    ag_line = json.dumps(
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-10T12:00:00Z",
            "content": "hi",
        }
    )
    full_p = logs_dir / "transcript_full.jsonl"
    short_p = logs_dir / "transcript.jsonl"
    full_p.write_text(ag_line + "\n", encoding="utf-8")
    short_p.write_text(ag_line + "\n", encoding="utf-8")
    assert [s.path for s in adapters.discover_sessions(roots=(tmp_path,))] == [full_p]
    assert [
        s.path for s in adapters.discover_sessions("antigravity", roots=(tmp_path / "brain",))
    ] == [full_p]


def test_antigravity_duplicate_ids_late_responses_time_clamp_errors_and_backfill() -> None:
    # Duplicate call IDs across turns, whitespace-only ID, late duplicate response, and time clamp.
    records: list[dict[str, Any]] = [
        # Leading record omits created_at -> backfilled from record 1's historical timestamp.
        {"step_index": 0, "type": "USER_INPUT", "content": "Run checks"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-06-01T10:00:10Z",
            "model": "gemini-4-neon",
            "tool_calls": [
                {"id": "call_1", "name": "run_command", "arguments": {"command": "echo 1"}},
                {"id": "   ", "name": "run_command", "arguments": {"command": "echo ws"}},
            ],
        },
        {
            "step_index": 2,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-06-01T10:00:05Z",
            "tool_call_id": "call_1",
            "content": (
                "Created At: 2026-06-01T10:00:20Z\n"
                "Completed At: not-a-timestamp\n"
                "The command exited with code 0\nfirst"
            ),
        },
        {
            "step_index": 3,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-06-01T10:00:25Z",
            "tool_call_id": "call_1",
            "content": "late duplicate update",
        },
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-06-01T10:00:30Z",
            "tool_calls": [
                {"id": "call_1", "name": "view_file", "arguments": {"path": "README.md"}}
            ],
        },
        {
            "step_index": 5,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-06-01T10:00:25Z",
            "tool_call_id": "call_1",
            "content": "# README",
        },
        # Two orphan responses sharing a tool_call_id.
        {
            "step_index": 6,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-06-01T10:00:35Z",
            "tool_call_id": "orph_dup",
            "content": (
                "Created At: 2026-06-01T10:00:40Z\nCompleted At: 2026-06-01T10:00:32Z\npart1"
            ),
        },
        {
            "step_index": 7,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-06-01T10:00:41Z",
            "tool_call_id": "orph_dup",
            "content": "part2",
        },
        # System step with dict error (not Python repr) and empty ERROR_MESSAGE.
        {
            "step_index": 8,
            "type": "ERROR_MESSAGE",
            "created_at": "2026-06-01T10:00:42Z",
            "error": {"message": "rate limited", "code": 429},
        },
        {
            "step_index": 9,
            "type": "ERROR_MESSAGE",
            "created_at": "2026-06-01T10:00:43Z",
            "content": "",
        },
    ]
    evs = translate_antigravity_to_atif_events(records, session_id="ag-hard")
    validate_events_strict(evs)
    # Leading :init and user step backfilled to record 1's historical timestamp.
    assert evs[0]["event"]["timestamp"] == "2026-06-01T10:00:10Z"
    assert evs[1]["event"]["timestamp"] == "2026-06-01T10:00:10Z"
    # Inline model appearing first on PLANNER_RESPONSE emitted a streaming trajectory patch.
    model_patches = [
        e
        for e in evs
        if not str(e["event"]["event_id"]).endswith((":init", ":finalize"))
        and (e["event"].get("trajectory") or {}).get("agent", {}).get("model", {}).get("name")
        == "gemini-4-neon"
    ]
    assert len(model_patches) == 1

    doc = translate_antigravity(records, session_id="ag-hard")
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert isinstance(
        translate_antigravity(records, session_id="ag-hard", bundle=False), TrajectoryWithSteps
    )
    validate_trajectories_document_strict(doc)

    acts_by_id = {a.action_id: a for s in doc.trajectories[0].steps for a in s.actions}
    assert "call_1" in acts_by_id and "call_1#2" in acts_by_id
    # Late duplicate did not clobber original tool name.
    assert acts_by_id["call_1"].name == "run_command"
    assert acts_by_id["call_1#2"].name == "view_file"
    # Clamped end_time >= start_time on both matched and orphan actions.
    assert acts_by_id["call_1"].end_time == "2026-06-01T10:00:25Z"
    assert acts_by_id["call_1#2"].end_time == "2026-06-01T10:00:30Z"
    assert acts_by_id["orph_dup"].start_time == "2026-06-01T10:00:40Z"
    assert acts_by_id["orph_dup"].end_time == "2026-06-01T10:00:41Z"

    sys_steps = [s for s in doc.trajectories[0].steps if s.source == "system"]
    assert sys_steps[0].error is not None and sys_steps[0].error.message == "rate limited"
    assert sys_steps[1].stop_reason == "errored" and sys_steps[1].error is None

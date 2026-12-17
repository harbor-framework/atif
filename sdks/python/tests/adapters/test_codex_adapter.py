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

"""Unit tests for the OpenAI Codex CLI harness translator."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.codex.norm import looks_like_codex
from atif.adapters.codex.translator import translate_codex, translate_codex_to_atif_events
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def _validate_events(events: list[dict[str, Any]]) -> list[EventRecord]:
    assert events, "Expected at least one ATIF event record"
    return [EventRecord.model_validate(ev) for ev in events]


def test_codex_rollout_translation_with_tools_tokens_compaction_and_rollback() -> None:
    lines = [
        {
            "timestamp": "2026-10-10T11:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": "cx-sess-1",
                "cwd": "/workspace/repo",
                "model_provider": "openai",
                "cli_version": "0.19.0",
            },
        },
        {
            "timestamp": "2026-10-10T11:00:00.100Z",
            "type": "turn_context",
            "payload": {
                "cwd": "/workspace/repo",
                "model": "gpt-5-codex",
                "approval_policy": "on-request",
            },
        },
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Fix test_math.py"}],
            },
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Run pytest first"}],
            },
        },
        {
            "timestamp": "2026-10-10T11:00:02.500Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call_cx_1",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest tests/test_math.py"}),
            },
        },
        {
            "timestamp": "2026-10-10T11:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_cx_1",
                "output": (
                    "Chunk ID: c1\nWall time: 0.1200 seconds\n"
                    "Process exited with code 0\nOutput:\n1 passed"
                ),
            },
        },
        {
            "timestamp": "2026-10-10T11:00:03.200Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": 400,
                        "cached_input_tokens": 250,
                        "output_tokens": 35,
                        "reasoning_output_tokens": 12,
                    }
                },
            },
        },
        {
            "timestamp": "2026-10-10T11:00:04Z",
            "type": "compacted",
            "payload": {"message": "Compacted prior test check.", "replacement_history": []},
        },
        {
            "timestamp": "2026-10-10T11:00:05Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": "2026-10-10T11:00:06Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done after rollback."}],
            },
        },
    ]
    jsonl = "\n".join(json.dumps(x) for x in lines) + "\n"
    assert looks_like_codex(jsonl)

    events = translate_codex_to_atif_events(jsonl)
    _validate_events(events)

    doc = AtifTrajectoriesDocument.model_validate(translate_codex(jsonl))
    assert doc.sessions and doc.sessions[0].session_id == "cx-sess-1"
    assert len(doc.trajectories) == 2

    root_traj, rollback_traj = doc.trajectories
    assert rollback_traj.trajectory.parent_trajectory_id == root_traj.trajectory_id
    assert rollback_traj.trajectory.parent_reason == "rewind"
    # Winning trunk (`trajectories[0]`) is the post-rollback answer.
    assert [s.message_text for s in root_traj.steps] == ["Done after rollback."]

    # Pre-rollback branch (`trajectories[1]`) retains the rolled-back turn and compaction.
    first_agent = next(s for s in rollback_traj.steps if s.source == "agent")
    assert first_agent.metrics is not None
    assert first_agent.metrics.input_tokens == 400
    assert first_agent.metrics.cache_read_tokens == 250
    assert first_agent.metrics.reasoning_tokens == 12
    assert first_agent.actions is not None and len(first_agent.actions) == 1
    act = first_agent.actions[0]
    assert act.canonical is not None
    assert act.canonical.shell_command is not None
    assert act.canonical.shell_command.exit_code == 0
    assert any(s.source == "system" and s.compaction is not None for s in rollback_traj.steps)


def test_codex_legacy_chat_exit_code_and_total_token_usage_fallback() -> None:
    lines = [
        {
            "timestamp": "2026-10-10T11:00:00Z",
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "c-leg-1",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": "pytest"}),
                    },
                }
            ],
        },
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "role": "tool",
            "tool_call_id": "c-leg-1",
            "content": "Exit code: 5\n1 failed",
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 900,
                        "cached_input_tokens": 400,
                        "output_tokens": 75,
                    }
                },
            },
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(
        translate_codex("\n".join(json.dumps(x) for x in lines) + "\n")
    )
    tws = doc.trajectories[0]
    assert tws.steps[0].actions is not None
    act = tws.steps[0].actions[0]
    assert act.errored is True
    assert act.canonical is not None and act.canonical.shell_command is not None
    assert act.canonical.shell_command.exit_code == 5
    assert tws.trajectory.final_metrics is not None
    assert tws.trajectory.final_metrics.total_input_tokens == 900
    assert tws.trajectory.final_metrics.total_output_tokens == 75

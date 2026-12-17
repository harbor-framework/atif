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

"""Regression tests for Antigravity adapter fixes."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.antigravity import companion as ag_companion
from atif.adapters.antigravity import metadata as ag_metadata
from atif.adapters.antigravity import parser as ag_parser
from atif.adapters.antigravity.runner import (
    translate_antigravity,
    translate_antigravity_to_atif_events,
)
from atif.adapters.antigravity.tool_output import parse_tool_output
from atif.v2 import AtifTrajectoriesDocument, EventRecord

_CID_1 = "11111111-1111-4111-8111-111111111111"
_CID_2 = "22222222-2222-4222-8222-222222222222"


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        chunk = val & 0x7F
        val >>= 7
        if val:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _varint_field(num: int, val: int) -> bytes:
    return _varint(num << 3) + _varint(val)


def _len_field(num: int, payload: bytes) -> bytes:
    return _varint((num << 3) | 2) + _varint(len(payload)) + payload


def test_antigravity_trailing_exit_code_and_mid_stdout_ignored() -> None:
    ok = parse_tool_output(
        "Created At: 2026-10-10T12:00:00Z\nCompleted At: 2026-10-10T12:00:01Z\n"
        "ok line\nThe command exited with code 0"
    )
    assert ok["exit_code"] == 0 and ok["errored"] is False and ok["output"] == "ok line"

    fail = parse_tool_output("trace line\nThe command exited with code 3.")
    assert fail["exit_code"] == 3 and fail["errored"] is True and fail["output"] == "trace line"

    mid = parse_tool_output(
        "running tests...\nThe command exited with code 9\nstill printing afterwards"
    )
    assert mid["exit_code"] is None and mid["errored"] is False

    # End-to-end shell command sets canonical exit_code and errored=True on trailing non-zero exit.
    records = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {"id": "sh_ok", "name": "run_command", "arguments": {"CommandLine": "echo hi"}},
                {"id": "sh_bad", "name": "run_command", "arguments": {"CommandLine": "false"}},
            ],
        },
        {
            "step_index": 1,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:01Z",
            "tool_call_id": "sh_ok",
            "content": "hi\nThe command exited with code 0",
        },
        {
            "step_index": 2,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "tool_call_id": "sh_bad",
            "content": "boom\nCommand exited with code 4",
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(translate_antigravity(records, session_id="ag-1"))
    acts = {a.action_id: a for a in (doc.trajectories[0].steps[0].actions or [])}
    assert acts["sh_ok"].errored is False
    assert acts["sh_ok"].canonical and acts["sh_ok"].canonical.shell_command
    assert acts["sh_ok"].canonical.shell_command.exit_code == 0
    assert acts["sh_bad"].errored is True
    assert acts["sh_bad"].canonical and acts["sh_bad"].canonical.shell_command
    assert acts["sh_bad"].canonical.shell_command.exit_code == 4


def test_normalize_tool_args_preserves_literal_json_like_strings() -> None:
    write_args = ag_parser.normalize_tool_args(
        {"path": "cfg.json", "content": '{"a": 1}', "CodeContent": "[1, 2, 3]"}
    )
    assert write_args["content"] == '{"a": 1}'
    assert write_args["CodeContent"] == "[1, 2, 3]"

    grep_args = ag_parser.normalize_tool_args(
        {"pattern": "[0-9]+", "query": '"exact"', "items": "[1, 2]"}
    )
    assert grep_args["pattern"] == "[0-9]+"
    assert grep_args["query"] == '"exact"'
    assert grep_args["items"] == [1, 2]


def test_tool_response_prepass_classification_and_pending_tracking() -> None:
    assert ag_metadata.classify_antigravity_record({"type": "TOOL_RESPONSE", "content": "ok"}) == (
        "tool"
    )
    records: list[dict[str, Any]] = [
        {"type": "USER_INPUT", "content": "check"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "a.py"}}],
        },
        # Unknown step type with pending action is classified as tool, not agent.
        {"type": "CUSTOM_RESULT", "content": "file body"},
        # Explicit TOOL_RESPONSE without pending actions is still classified as tool.
        {"type": "TOOL_RESPONSE", "content": "late body"},
    ]
    last_agent_idx, _ = ag_metadata.compute_record_flags(records)
    assert last_agent_idx == 1


def test_antigravity_multi_subagent_heterogeneous_roles() -> None:
    records = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {
                    "id": "sub_batch",
                    "name": "invoke_subagent",
                    "arguments": {
                        "Subagents": [
                            {"Role": "planner", "Prompt": "Plan change"},
                            {"Role": "verifier", "Prompt": "Verify change"},
                        ]
                    },
                }
            ],
        },
        {
            "step_index": 1,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:05Z",
            "tool_call_id": "sub_batch",
            "content": json.dumps(
                {
                    "subagents": [
                        {"conversationId": _CID_1},
                        {"conversationId": _CID_2},
                    ]
                }
            ),
        },
    ]
    events = translate_antigravity_to_atif_events(records, session_id="ag-multi")
    for ev in events:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records, session_id="ag-multi")
    )
    act = (doc.trajectories[0].steps[0].actions or [])[0]
    assert act.canonical and act.canonical.multi and act.canonical.multi.actions
    pairs = [
        (sub.subagent.agent_name, sub.subagent.trajectory_id)
        for sub in act.canonical.multi.actions
        if sub.subagent is not None
    ]
    assert pairs == [("planner", _CID_1), ("verifier", _CID_2)]


def test_companion_blob_without_model_id_keeps_token_usage_and_merges_collision() -> None:
    usage_pb = _varint_field(2, 120) + _varint_field(3, 30) + _varint_field(5, 80)
    cw_inner = _varint_field(4, 256_000)
    cw_pb = _len_field(10, cw_inner)
    chat_meta = _len_field(4, usage_pb) + _len_field(9, cw_pb)
    blob = _len_field(1, chat_meta) + _len_field(2, _varint(1))

    parsed = ag_companion.parse_companion_gen_metadata_blob(blob)
    assert parsed is not None
    assert parsed["model_id"] == ""
    assert parsed["token_usage"]["input_tokens"] == 200
    assert parsed["token_usage"]["output_tokens"] == 30
    assert parsed["context_window"]["context_window_tokens"] == 256_000

    # Collision with model-only record for the same step merges model + token_usage.
    merged_idx = ag_companion.build_step_call_index(
        [{"model_id": "gemini-4-neon", "step_indices": [1]}, parsed]
    )
    assert merged_idx[1]["model_id"] == "gemini-4-neon"
    assert merged_idx[1]["token_usage"]["input_tokens"] == 200

    # End-to-end translation keeps token usage even when companion call has no model_id.
    records = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-10T12:00:00Z",
            "content": "x",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:01Z",
            "content": "done",
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records, session_id="ag-tok", generator_calls=[parsed])
    )
    agent_step = next(s for s in doc.trajectories[0].steps if s.source == "agent")
    assert agent_step.metrics is not None
    assert agent_step.metrics.input_tokens == 200
    assert agent_step.metrics.output_tokens == 30
    traj_model = (
        doc.trajectories[0].trajectory.agent.model if doc.trajectories[0].trajectory.agent else None
    )
    assert traj_model is not None and traj_model.context_window_tokens == 256_000


def test_system_message_does_not_clear_pending_actions_and_orphan_matches_call_id() -> None:
    records = [
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:00Z",
            "tool_calls": [
                {"id": "c_keep", "name": "run_command", "arguments": {"CommandLine": "ls"}}
            ],
        },
        {
            "step_index": 1,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-10-10T12:00:01Z",
            "content": "Background notification arrived",
        },
        {
            "step_index": 2,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "content": "file_a.py\nThe command exited with code 0",
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records, session_id="ag-sys")
    )
    agent_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 1
    act = (agent_steps[0].actions or [])[0]
    assert act.action_id == "c_keep"
    assert act.output_text == "file_a.py"
    assert doc.trajectories[0].trajectory.status == "completed"

    # Out-of-order response with matching call_id beyond old window still claims pending call.
    ooo = [
        {
            "step_index": 5,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "call_id": "ooo-1",
            "content": "early result",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:01Z",
            "tool_calls": [{"id": "ooo-1", "name": "read_file", "arguments": {"path": "x.py"}}],
        },
    ]
    ooo_doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(ooo, session_id="ag-ooo")
    )
    ooo_acts = ooo_doc.trajectories[0].steps[0].actions or []
    assert len(ooo_acts) == 1 and ooo_acts[0].output_text == "early result"

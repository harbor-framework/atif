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

"""Tests for Antigravity companion token dedup, JSONL metrics, and retired model errors."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from atif.adapters.antigravity.metadata import is_serving_error
from atif.adapters.antigravity.runner import translate_antigravity
from atif.v2 import AtifTrajectoriesDocument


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


def _proto_varint_field(field_num: int, value: int) -> bytes:
    return _proto_varint(field_num << 3) + _proto_varint(value)


def _proto_len_field(field_num: int, payload: bytes) -> bytes:
    return _proto_varint((field_num << 3) | 2) + _proto_varint(len(payload)) + payload


def _seed_multimodel_companion_db(db_path: Path) -> None:
    # Call 1 (gemini-4-hydrogen) spans step_indices [1, 2]: token_usage must be credited ONCE.
    usage_1 = (
        _proto_varint_field(2, 500)
        + _proto_varint_field(4, 100)
        + _proto_varint_field(5, 2000)
        + _proto_varint_field(3, 80)
    )
    ctx_win_1 = (
        _proto_varint_field(1, 2600) + _proto_varint_field(2, 1) + _proto_varint_field(4, 1_048_576)
    )
    chat_meta_1 = (
        _proto_len_field(19, b"gemini-4-hydrogen|backend-us-east")
        + _proto_len_field(4, usage_1)
        + _proto_len_field(9, _proto_varint_field(2, 3) + _proto_len_field(10, ctx_win_1))
    )
    gen_meta_1 = _proto_len_field(1, chat_meta_1) + _proto_len_field(
        2, _proto_varint(1) + _proto_varint(2)
    )

    # Call 2 & Call 3 use gemini-4-carbon (2 calls vs 1 -> primary model = gemini-4-carbon).
    chat_meta_2 = _proto_len_field(19, b"gemini-4-carbon") + _proto_len_field(
        9, _proto_len_field(10, _proto_varint_field(4, 2_000_000))
    )
    gen_meta_2 = _proto_len_field(1, chat_meta_2) + _proto_len_field(2, _proto_varint(4))
    gen_meta_3 = _proto_len_field(1, chat_meta_2) + _proto_len_field(2, _proto_varint(5))

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        # Insert out of insertion order by idx to verify ORDER BY idx ASC.
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (3, ?)", (gen_meta_3,))
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (1, ?)", (gen_meta_1,))
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (2, ?)", (gen_meta_2,))
        conn.commit()
    finally:
        conn.close()


def test_antigravity_token_dedup_inclusive_jsonl_multimodel_status_and_metadata(
    tmp_path: Path,
) -> None:
    tid = "99999999-9999-4999-8999-999999999999"
    root = tmp_path / ".gemini" / "antigravity"
    logs_dir = root / "brain" / tid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    conv_dir = root / "conversations"
    conv_dir.mkdir(parents=True)
    _seed_multimodel_companion_db(conv_dir / f"{tid}.db")

    sys_init = (
        "<agent_identity>You are a helpful coding assistant.</agent_identity>\n"
        "<user_information>\nOS: linux.\n"
        "Command Working Directory: /workspace/app\n</user_information>\n"
        "<mcp_servers>\n# docs_server\nEager:\nsearch_docs\n</mcp_servers>\n"
        "<skills>\nAvailable skills:\n"
        "- deploy (/workspace/skills/deploy/SKILL.md): Deploys app.\n</skills>\n"
        "<subagents>\nAvailable subagents:\n- researcher: Explores code.\n</subagents>"
    )
    cid_a = "aaaaaaaa-1111-4111-8111-111111111111"
    cid_b = "bbbbbbbb-2222-4222-8222-222222222222"
    lines = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-10-10T12:00:00Z",
            "content": sys_init,
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:01Z",
            "tool_calls": [
                {
                    "id": "tc-ss",
                    "name": "run_command",
                    "arguments": {
                        "CommandLine": "python3 /workspace/skills/deploy/scripts/check.py"
                    },
                },
                {
                    "id": "tc-sub",
                    "name": "invoke_subagent",
                    "arguments": {
                        "Role": "Audit Worker",
                        "TypeName": "researcher",
                        "Prompt": "Audit",
                    },
                },
            ],
        },
        {
            "step_index": 1,
            "type": "RUN_COMMAND",
            "created_at": "2026-10-10T12:00:01.500Z",
            "tool_call_id": "tc-ss",
            "content": (
                "Created At: 2026-10-10T12:00:01Z\nCompleted At: 2026-10-10T12:00:01.500Z\n"
                "The command exited with code 3.\nOutput:\nCheck failed"
            ),
        },
        {
            "step_index": 1,
            "type": "GENERIC",
            "created_at": "2026-10-10T12:00:01.800Z",
            "tool_call_id": "tc-sub",
            "content": json.dumps(
                {"subagents": [{"conversationId": cid_a}, {"conversationId": cid_b}]}
            ),
        },
        # Step index 2 shares gen_meta_1 with step_index 1 -> MUST NOT double-count 2600 tokens.
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "content": "Continuing after subagents.",
        },
        # Transient SYSTEM error followed by PLANNER_RESPONSE -> retried=True, NOT failed.
        {
            "step_index": 3,
            "source": "SYSTEM",
            "type": "ERROR_MESSAGE",
            "status": "ERROR",
            "created_at": "2026-10-10T12:00:03Z",
            "error": "429 RESOURCE_EXHAUSTED",
        },
        # Uncached JSONL tokens: input_tokens=4304 + cache_read_tokens=119987 -> 124291 inclusive.
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:04Z",
            "input_tokens": 4304,
            "cache_read_tokens": 119987,
            "output_tokens": 120,
            "content": "All checks verified.",
        },
    ]
    transcript = logs_dir / "transcript.jsonl"
    transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(
            transcript.read_text(encoding="utf-8"),
            filename=str(transcript),
            agent_name="antigravity",
            lookup_companion_db=True,
        )
    )
    tws = doc.trajectories[0]
    traj = tws.trajectory
    assert traj.status == "completed"
    assert traj.environments
    assert traj.environments[0].os == "linux"
    assert traj.environments[0].cwd == "/workspace/app"
    assert traj.agent is not None
    assert traj.agent.model is not None
    assert traj.agent.model.name == "gemini-4-carbon"
    assert traj.agent.model.context_window_tokens == 2_000_000
    assert traj.agent.skills is not None and traj.agent.skills[0].name == "deploy"
    assert traj.agent.mcp_servers is not None and traj.agent.mcp_servers[0].name == "docs_server"
    assert traj.agent.subagents is not None and traj.agent.subagents[0].name == "researcher"
    assert traj.extensions is not None and "com.google.antigravity.models" in traj.extensions
    assert traj.extensions["com.google.antigravity.models"]["models"][0]["id"] == "gemini-4-carbon"
    assert traj.extensions["com.google.antigravity.models"]["models"][0]["calls"] == 2
    assert traj.final_metrics is not None
    assert traj.final_metrics.total_input_tokens == 2600 + 124291

    first_agent = next(s for s in tws.steps if s.source == "agent")
    assert first_agent.actions is not None
    ss_act, sub_act = first_agent.actions[0], first_agent.actions[1]
    assert ss_act.canonical is not None and ss_act.canonical.skill_script is not None
    assert ss_act.errored is True
    assert sub_act.canonical is not None and sub_act.canonical.multi is not None
    assert sub_act.canonical.multi.actions is not None
    multi_subs = [a.subagent for a in sub_act.canonical.multi.actions if a.subagent is not None]
    assert [s.trajectory_id for s in multi_subs] == [cid_a, cid_b]
    assert multi_subs[0].agent_name == "Audit Worker"


def test_antigravity_retired_model_serving_error_marks_failed() -> None:
    retired_jsonl = (
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-10-10T12:00:00Z",
                        "content": "Hi",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-10-10T12:00:01Z",
                        "content": (
                            "Model old-preview is no longer available. Please switch to"
                            " gemini-4-carbon."
                        ),
                    }
                ),
            ]
        )
        + "\n"
    )
    retired_doc = AtifTrajectoriesDocument.model_validate(translate_antigravity(retired_jsonl))
    assert retired_doc.trajectories[0].trajectory.status == "failed"


def test_is_serving_error_linear_runtime_on_25kb_inputs() -> None:
    payloads = (
        "a. " * 9_000 + " is no longer available. Please switch to " + "b" * 120 + ".",
        "x" * 26_000,
    )
    for payload in payloads:
        assert len(payload) >= 25_000
        t0 = time.perf_counter()
        assert is_serving_error(payload) is False
        assert (time.perf_counter() - t0) * 1000.0 < 50.0

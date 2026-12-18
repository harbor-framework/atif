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

"""Regression tests for real-corpus Cursor adapter hardening."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.cursor.norm import (
    DEFAULT_MAX_LINE_BYTES,
    _decode_truncated_obj_prefix,
    looks_like_cursor,
)
from atif.adapters.cursor.translator import translate_cursor
from atif.v2 import AtifTrajectoriesDocument

from ._compat import dumps_atif_jsonl, loads_atif_jsonl, validate_trajectories_document_strict


def _jsonl(items: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(x) for x in items) + "\n"


def _roundtrip(raw_doc: Any) -> AtifTrajectoriesDocument:
    parsed = AtifTrajectoriesDocument.model_validate(raw_doc)
    reloaded = loads_atif_jsonl(dumps_atif_jsonl(parsed), strict=True)
    assert isinstance(reloaded, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(reloaded)
    return reloaded


def test_cursor_meta_tools_turn_ended_idless_and_sts_subagent() -> None:
    armand_style = _jsonl(
        [
            {
                "type": "cursor_session_meta",
                "session_id": "cur-meta-9",
                "model": "composer-2.5",
                "cwd": "/ws",
            },
            {
                "type": "cursor_available_tools",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "read_file_v2",
                            "description": "Read",
                            "parameters": {"type": "object"},
                        },
                    }
                ],
            },
            {
                "role": "user",
                "timestamp": "2026-10-10T10:00:00Z",
                "message": {"content": "Check file"},
            },
            {
                "role": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "read_file_v2",
                            "input": {"relativeWorkspacePath": "app.py"},
                        }
                    ]
                },
            },
            {
                "role": "user",
                "message": {"content": [{"type": "tool_result", "content": "print(1)"}]},
            },
            {"role": "assistant", "message": {"content": "Checked."}},
            {"type": "turn_ended", "status": "success"},
        ]
    )
    assert looks_like_cursor(armand_style) is True
    doc = _roundtrip(translate_cursor(armand_style))
    tws = doc.trajectories[0]
    assert tws.trajectory_id == "cur-meta-9"
    assert tws.trajectory.status == "completed"
    assert tws.trajectory.agent is not None and tws.trajectory.agent.tools
    acts = [a for st in tws.steps for a in (st.actions or ())]
    assert len(acts) == 1 and acts[0].output_text == "print(1)"

    sts_sub = _jsonl(
        [
            {
                "type": "session",
                "version": "3",
                "id": "p-root__subagent__c-sub",
                "timestamp": "2026-10-10T10:00:00Z",
                "cwd": "/ws/app",
                "agent": "cursor",
            },
            {
                "type": "message",
                "id": "m1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tool_0",
                            "name": "Read",
                            "input": {"path": "a.py"},
                        }
                    ],
                },
            },
            {
                "type": "message",
                "id": "m2",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tool_0",
                            "name": "Delete",
                            "input": {"path": "b.py"},
                        }
                    ],
                },
            },
        ]
    )
    assert looks_like_cursor(sts_sub) is True
    sub_doc = _roundtrip(translate_cursor(sts_sub))
    sub_tws = sub_doc.trajectories[0]
    assert (
        sub_tws.trajectory.parent_trajectory_id == "p-root"
        and sub_tws.trajectory.parent_reason == "subagent"
    )
    assert [a.action_id for st in sub_tws.steps for a in (st.actions or ())] == [
        "tool_0",
        "tool_0#2",
    ]


def test_cursor_parallel_duplicate_ids_explicit_sid_and_bounded_prefix() -> None:
    parallel = _jsonl(
        [
            {
                "type": "session",
                "version": "3",
                "id": "p-root__subagent__c-2",
                "cwd": "/ws",
                "agent": "cursor",
            },
            {
                "type": "message",
                "id": "a1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tool_0",
                            "name": "Read",
                            "input": {"path": "a.py"},
                        },
                        {
                            "type": "tool_use",
                            "id": "tool_0",
                            "name": "Delete",
                            "input": {"path": "b.py"},
                        },
                    ],
                },
            },
            {
                "type": "message",
                "id": "t1",
                "message": {
                    "role": "tool",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tool_0", "content": "first"},
                        {"type": "tool_result", "tool_use_id": "tool_0", "content": "second"},
                    ],
                },
            },
        ]
    )
    doc = _roundtrip(translate_cursor(parallel, session_id="p-root", filename="plain-uuid.jsonl"))
    tws = doc.trajectories[0]
    assert (tws.trajectory.parent_trajectory_id, tws.trajectory.parent_reason) == (
        "p-root",
        "subagent",
    )
    acts = [a for st in tws.steps for a in (st.actions or ())]
    assert [(a.action_id, a.output_text) for a in acts] == [
        ("tool_0", "first"),
        ("tool_0#2", "second"),
    ]
    oversized = "{\n" + "".join(f'"k{i}": "x",\n' for i in range(DEFAULT_MAX_LINE_BYTES // 10))
    decoded = _decode_truncated_obj_prefix(oversized)
    assert decoded is not None and len(decoded) == 128
    assert looks_like_cursor(oversized) is False

    generic_path_doc = _roundtrip(
        translate_cursor(
            _jsonl(
                [
                    {"type": "cursor_session_meta", "session_id": "stream-sid-42"},
                    {"role": "user", "message": {"content": "Hi"}},
                ]
            ),
            filename="/work/proj-a/transcript.jsonl",
        )
    )
    assert generic_path_doc.trajectories[0].session_id == "stream-sid-42"
    assert generic_path_doc.trajectories[0].trajectory_id == "stream-sid-42"


def test_cursor_sts_v3_idless_tool_result_and_non_sticky_turn_ended() -> None:
    sts_stream = _jsonl(
        [
            {"type": "session", "agent": "cursor", "id": "sts-1"},
            {"role": "user", "message": {"content": "Read two files"}},
            {
                "role": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"path": "a.py"}},
                        {"type": "tool_use", "name": "Read", "input": {"path": "b.py"}},
                    ]
                },
            },
            {
                "type": "message",
                "id": "msg-t1",
                "message": {
                    "role": "tool",
                    "content": [
                        {"type": "tool_result", "content": "r1"},
                        {"type": "tool_result", "content": "r2"},
                    ],
                },
            },
            {"type": "turn_ended", "status": "error"},
            {"role": "user", "message": {"content": "Retry"}},
            {"role": "assistant", "message": {"content": "Recovered"}},
            {"type": "turn_ended", "status": "success"},
        ]
    )
    doc = _roundtrip(translate_cursor(sts_stream, filename="sts-1.jsonl"))
    traj = doc.trajectories[0]
    acts = [a for st in traj.steps for a in (st.actions or ())]
    assert [(a.name, a.output_text) for a in acts] == [("Read", "r1"), ("Read", "r2")]
    assert traj.trajectory.status == "completed"

    after_tool_doc = _roundtrip(
        translate_cursor(
            _jsonl(
                [
                    {"role": "user", "message": {"content": "Run"}},
                    {
                        "role": "assistant",
                        "message": {
                            "content": [
                                {"type": "tool_use", "name": "Read", "input": {"path": "c.py"}}
                            ]
                        },
                    },
                    {
                        "type": "message",
                        "id": "msg-t2",
                        "message": {
                            "role": "tool",
                            "content": [{"type": "tool_result", "content": "ok"}],
                        },
                    },
                    {"type": "turn_ended", "status": "success"},
                ]
            ),
            filename="sts-2.jsonl",
        )
    )
    assert after_tool_doc.trajectories[0].trajectory.status == "completed"

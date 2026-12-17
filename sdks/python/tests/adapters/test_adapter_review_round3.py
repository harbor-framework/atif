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

"""Round-3 review regression tests for Codex, Cursor, and shared skill helpers."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters import detect_mapper
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.canonical_skill_helpers import (
    extract_otel_skill_slug,
    extract_prefixed_skill_tool,
)
from atif.adapters.codex import translate_codex, translate_codex_to_atif_events
from atif.adapters.cursor import blocks as cur_blocks
from atif.adapters.cursor import (
    looks_like_cursor,
    translate_cursor,
    translate_cursor_to_atif_events,
)
from atif.adapters.cursor import norm as cur_norm
from atif.v2 import AtifTrajectoriesDocument, EventRecord

_UUID_1 = "11111111-2222-4333-8444-555555555555"


def test_codex_displaced_action_update_does_not_taint_later_turn_and_branch_ts() -> None:
    rb1_ts = "2026-10-10T11:00:03Z"
    late_out_ts = "2026-10-10T11:00:04Z"
    records: list[dict[str, Any]] = [
        {"timestamp": "2026-10-10T11:00:00Z", "type": "session_meta", "payload": {"id": "cx-rb"}},
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 1"},
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "c1",
                "name": "read_file",
                "arguments": '{"path": "a.py"}',
            },
        },
        {
            "timestamp": rb1_ts,
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": late_out_ts,
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "c1", "output": "late-res"},
        },
        {
            "timestamp": "2026-10-10T11:00:05Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 2"},
        },
        {
            "timestamp": "2026-10-10T11:00:06Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": "2026-10-10T11:00:07Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 3"},
        },
    ]
    evs = translate_codex_to_atif_events(records)
    for ev in evs:
        EventRecord.model_validate(ev)
    standalone_branch = next(e for e in evs if "branch" in e["event"] and "step" not in e["event"])
    assert standalone_branch["event"]["timestamp"] == rb1_ts

    doc = AtifTrajectoriesDocument.model_validate(translate_codex(records))
    trunk = doc.trajectories[0]
    assert [s.message_text for s in trunk.steps] == ["turn 3"]
    assert [a.action_id for s in trunk.steps for a in (s.actions or [])] == []


def test_cursor_empty_tool_result_end_time_refusal_flat_tool_and_ws_image() -> None:
    t1, t2, t3 = "2026-06-01T10:00:00Z", "2026-06-01T10:00:05Z", "2026-06-01T10:00:10Z"
    records: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "timestamp": t1,
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t_empty", "name": "bash", "input": {"cmd": "true"}},
                    {
                        "type": "tool_use",
                        "id": "t_flat",
                        "name": "bash",
                        "input": {"cmd": "echo hi"},
                    },
                ]
            },
        },
        {
            "role": "user",
            "timestamp": t2,
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t_empty",
                        "is_error": False,
                        "content": "",
                    }
                ]
            },
        },
        {"role": "tool", "timestamp": t2, "tool_call_id": "t_flat", "output": "hi"},
        {
            "role": "assistant",
            "timestamp": t3,
            "stop_reason": "refusal",
            "message": {
                "content": [
                    {"type": "text", "text": "Cannot comply"},
                    {"type": "image_url", "image_url": "   "},
                ]
            },
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(translate_cursor(records, filename="cur.jsonl"))
    traj = doc.trajectories[0]
    assert traj.trajectory.status == "failed"
    step0 = traj.steps[0]
    assert step0.end_time == t2
    acts = {a.action_id: a for a in (step0.actions or [])}
    assert acts["t_empty"].end_time == t2
    assert acts["t_flat"].output_text == "hi"
    assert traj.steps[1].stop_reason == "refused"
    assert cur_blocks.extract_cursor_media_part({"type": "image_url", "image_url": "   "}) is None

    # Untimestamped tool_result followed by timestamped message T3 backfills end_time == T3.
    unt_records: list[dict[str, Any]] = [
        {
            "role": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "t_late", "content": ""}]
            },
        },
        {"role": "assistant", "timestamp": t3, "message": {"content": "done"}},
    ]
    unt_evs = translate_cursor_to_atif_events(unt_records, filename="unt.jsonl")
    tr_ev = next(e for e in unt_evs if "action" in e["event"])
    assert tr_ev["event"]["timestamp"] == t3
    assert tr_ev["event"]["action"]["end_time"] == t3


def test_cursor_large_prefix_detection_and_session_id_stem_precedence() -> None:
    big_arr = json.dumps(
        [
            {"role": "user", "message": {"content": "x" * 200}},
            {"role": "assistant", "message": {"content": "y" * 45_000}},
        ],
        indent=2,
    )
    sample_arr = big_arr[:32768]
    assert looks_like_cursor(sample_arr) is True
    assert detect_mapper(sample_arr.encode("utf-8"), filename="t.json") == "cursor"

    big_obj = json.dumps(
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:00Z",
            "message": {"content": "z" * 45_000},
        },
        indent=2,
    )
    assert looks_like_cursor(big_obj[:32768]) is True

    excluded_arr = json.dumps(
        [
            {"sessionId": "cc-1", "type": "user", "message": {"content": "hi"}},
            {"sessionId": "cc-1", "type": "assistant", "message": {"content": "w" * 45_000}},
        ],
        indent=2,
    )
    assert looks_like_cursor(excluded_arr[:32768]) is False
    assert looks_like_cursor("[") is False

    assert (
        cur_norm.derive_cursor_session_id(f"/ws/{_UUID_1}/subagents/worker-1.jsonl") == "worker-1"
    )
    assert (
        cur_norm.derive_cursor_session_id(f"/ws/{_UUID_1}/subagents/worker-2.jsonl") == "worker-2"
    )
    assert cur_norm.derive_cursor_session_id(f"/ws/{_UUID_1}/transcript.jsonl") == _UUID_1
    assert cur_norm.derive_cursor_session_id(f"/ws/{_UUID_1}.jsonl") == _UUID_1


def test_clean_skill_slug_rejects_dot_segments_and_parses_skill_dir() -> None:
    assert extract_otel_skill_slug({"gen_ai.skill.name": "./SKILL.md"}) is None
    assert extract_prefixed_skill_tool("skill:../SKILL.md") is None
    assert extract_otel_skill_slug({"gen_ai.skill.name": ".."}) is None
    assert extract_otel_skill_slug({"gen_ai.skill.name": "skills/deploy/SKILL.md"}) == "deploy"
    ref_canon = canonicalize_action(
        "read_skill_reference",
        {"skill": "./SKILL.md", "path": "skills/deploy/references/guide.md"},
    )
    assert ref_canon == {
        "type": "skill_reference",
        "skill_reference": {"skill_name": "deploy", "path": "skills/deploy/references/guide.md"},
    }
    act_canon = canonicalize_action(
        "load_skill",
        {"path": "./SKILL.md"},
        extra_attrs={"gen_ai.skill.name": "deploy"},
    )
    assert act_canon == {"type": "skill_activate", "skill_activate": {"skill_name": "deploy"}}
    assert canonicalize_action(
        "read_skill_reference",
        {"skill": "skills", "path": "skills/deploy/references/guide.md"},
    ) == {
        "type": "skill_reference",
        "skill_reference": {"skill_name": "deploy", "path": "skills/deploy/references/guide.md"},
    }
    assert canonicalize_action(
        "load_skill",
        {"path": "."},
        extra_attrs={"gen_ai.skill.name": "deploy"},
    ) == {"type": "skill_activate", "skill_activate": {"skill_name": "deploy"}}

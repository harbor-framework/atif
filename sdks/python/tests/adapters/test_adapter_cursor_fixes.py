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

"""Regression tests for Cursor adapter fixes."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.cursor import norm as cur_norm
from atif.adapters.cursor.norm import looks_like_cursor
from atif.adapters.cursor.translator import (
    CursorTranslator,
    translate_cursor,
    translate_cursor_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord

_FILE_UUID = "11111111-2222-4333-8444-555555555555"


def test_cursor_session_ids_json_array_pretty_json_and_malformed_line() -> None:
    assert (
        cur_norm.derive_cursor_session_id(f"/x/agent-transcripts/{_FILE_UUID}/transcript.jsonl")
        == _FILE_UUID
    )
    id_a = cur_norm.derive_cursor_session_id("/work/proj-a/transcript.jsonl")
    id_b = cur_norm.derive_cursor_session_id("/work/proj-b/transcript.jsonl")
    assert id_a != id_b and id_a != "transcript" and "proj-a" in id_a and "proj-b" in id_b
    assert cur_norm.derive_cursor_session_id("/tmp/agent-transcripts/cur-sess-1.jsonl") == (
        "cur-sess-1"
    )

    arr_text = json.dumps(
        [
            {"role": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "hi"}},
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:01Z",
                "message": {"content": "yo"},
            },
        ],
        indent=2,
    )
    assert looks_like_cursor(arr_text) is True
    assert len(translate_cursor_to_atif_events(arr_text, filename="a.json")) == 3
    assert len(CursorTranslator(filename="a.json").translate_text(arr_text)) == 3

    pretty_obj = json.dumps(
        {"role": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "single"}},
        indent=2,
    )
    assert looks_like_cursor(pretty_obj) is True
    assert len(translate_cursor_to_atif_events(pretty_obj, filename="one.json")) == 2

    mixed_jsonl = (
        '{"role":"user","message":{"content":"ok"}}\n'
        "{corrupt line\n"
        '{"role":"assistant","message":{"content":"done"}}\n'
    )
    assert looks_like_cursor(mixed_jsonl) is True
    assert looks_like_cursor("not json\n") is False


def test_cursor_is_error_case_insensitive_media_redacted_roles_empty_output_and_stop() -> None:
    records: list[dict[str, Any]] = [
        {"role": "system", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "Be brief"}},
        {
            "role": "user",
            "timestamp": "2026-06-01T10:00:01Z",
            "message": {
                "content": [
                    {"type": "TEXT", "text": "Inspect image"},
                    {
                        "type": "IMAGE",
                        "source": {"type": "url", "url": "https://example.invalid/pic.png"},
                    },
                    {
                        "type": "DOCUMENT",
                        "source": {"type": "url", "url": "https://example.invalid/spec.pdf"},
                    },
                ]
            },
        },
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:02Z",
            "message": {
                "content": [
                    {"type": "REDACTED_THINKING", "data": "enc-sig-1"},
                    {"type": "Thinking", "thinking": "Checking..."},
                    {"type": "Tool_Use", "id": "t_err", "name": "bash", "input": {"cmd": "x"}},
                    {"type": "TOOL_USE", "id": "t_ok", "name": "bash", "input": {"cmd": "y"}},
                    {
                        "type": "tool_use",
                        "id": "t_role",
                        "name": "read_file",
                        "input": {"path": "a"},
                    },
                ]
            },
        },
        {
            "role": "user",
            "timestamp": "2026-06-01T10:00:03Z",
            "message": {
                "content": [
                    {
                        "type": "TOOL_RESULT",
                        "tool_use_id": "t_err",
                        "is_error": "true",
                        "content": "",
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "t_ok",
                        "is_error": "false",
                        "exit_code": 2,
                        "content": "",
                    },
                ]
            },
        },
        {
            "role": "tool",
            "timestamp": "2026-06-01T10:00:04Z",
            "tool_call_id": "t_role",
            "message": {"content": "from tool role"},
        },
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:05Z",
            "message": {"content": [{"type": "thinking", "thinking": "final thought"}]},
        },
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:06Z",
            "message": {
                "content": [
                    {"type": "Text", "text": "All done."},
                    {"type": "image_url", "image_url": {"url": "https://example.invalid/out.png"}},
                ]
            },
        },
    ]
    evs = translate_cursor_to_atif_events(records, filename="cur-rich.jsonl")
    for ev in evs:
        EventRecord.model_validate(ev)
    tr_by_id = {
        e["event"]["action"]["action_id"]: e["event"]["action"]
        for e in evs
        if "action" in e["event"]
    }
    assert tr_by_id["t_err"]["errored"] is True and "output" not in tr_by_id["t_err"]
    assert tr_by_id["t_ok"]["errored"] is False and "output" not in tr_by_id["t_ok"]
    assert tr_by_id["t_role"]["output"] == [{"text": "from tool role"}]

    doc = AtifTrajectoriesDocument.model_validate(
        translate_cursor(records, filename="cur-rich.jsonl")
    )
    steps = doc.trajectories[0].steps
    assert steps[0].source == "system" and steps[0].message_text == "Be brief"
    user_sources = [p.source.uri for p in (steps[1].content or []) if p.source is not None]
    assert user_sources == ["https://example.invalid/pic.png", "https://example.invalid/spec.pdf"]
    agent_steps = [s for s in steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert agent_steps[0].stop_reason == "tools"
    sigs = [p.reasoning.signature for p in (agent_steps[0].content or []) if p.reasoning]
    assert "enc-sig-1" in sigs
    assert agent_steps[1].stop_reason == "completed"
    assert any(
        p.source and p.source.uri == "https://example.invalid/out.png"
        for p in (agent_steps[1].content or [])
    )


def test_cursor_midsession_system_closes_open_agent_step() -> None:
    records: list[dict[str, Any]] = [
        {"role": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "Start"}},
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:01Z",
            "message": {"content": "First reply"},
        },
        {
            "role": "system",
            "timestamp": "2026-06-01T10:00:02Z",
            "message": {"content": "Context notice"},
        },
        {
            "role": "assistant",
            "timestamp": "2026-06-01T10:00:03Z",
            "message": {"content": "Second reply"},
        },
    ]
    evs = translate_cursor_to_atif_events(records, filename="cur-sys-mid.jsonl")
    for ev in evs:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_cursor(records, filename="cur-sys-mid.jsonl")
    )
    agent_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert [s.stop_reason for s in agent_steps] == ["completed", "completed"]

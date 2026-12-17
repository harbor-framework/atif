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

"""Format-detection and alternate-format translation tests for the Codex adapter."""

from __future__ import annotations

import json
from typing import Any

import pytest

from atif.adapters.codex import looks_like_codex, translate_codex, translate_codex_to_atif_events
from atif.adapters.codex import norm as cx_norm
from atif.adapters.codex import translator as cx_translator
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def test_looks_like_codex_and_normalize_variants() -> None:
    assert not looks_like_codex("")
    assert not looks_like_codex({})
    assert cx_norm.normalize_codex_records("") == ([], False)

    session_doc = {"session": {"id": "cx-doc-1", "timestamp": "2026-10-10T10:00:00Z"}, "items": []}
    assert looks_like_codex(session_doc)
    assert looks_like_codex({"type": "session_meta", "payload": {"id": "cx-1"}})
    assert not looks_like_codex(
        {"model": "claude-3-7-sonnet", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert looks_like_codex({"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]})

    assert looks_like_codex(
        [{"timestamp": "2026-10-10T10:00:00Z", "instructions": "Follow rules", "git": {}}]
    )
    assert looks_like_codex([{"record_type": "state", "val": 1}])
    assert looks_like_codex([{"type": "function_call", "name": "shell"}])
    assert looks_like_codex(
        [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}]
    )

    recs_single, is_chat_single = cx_norm.normalize_codex_records(
        {"type": "turn_context", "timestamp": "2026-10-10T10:00:00Z", "payload": {"model": "o3"}}
    )
    assert not is_chat_single and recs_single[0][1] == "turn_context"

    chat_lines, is_chat_lines = cx_norm.normalize_codex_records(
        [
            {"role": "user", "content": "hi", "created_at": "2026-10-10T10:00:00Z"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "exec", "arguments": "{}"}}],
            },
        ]
    )
    assert is_chat_lines and len(chat_lines) == 2 and chat_lines[0][1] == "chat_msg"


def test_translate_codex_session_items_doc_format() -> None:
    doc = {
        "session": {
            "id": "cx-doc-sess",
            "timestamp": "2026-10-10T10:00:00Z",
            "model": "gpt-5-codex",
        },
        "items": [
            "ignored-non-mapping",
            {
                "type": "message",
                "role": "user",
                "timestamp": "2026-10-10T10:00:01Z",
                "content": [{"type": "input_text", "text": "Check status"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "timestamp": "2026-10-10T10:00:02Z",
                "content": [{"type": "output_text", "text": "All good"}],
            },
        ],
    }
    events = translate_codex_to_atif_events(json.dumps(doc))
    for ev in events:
        EventRecord.model_validate(ev)
    out_doc = AtifTrajectoriesDocument.model_validate(translate_codex(doc))
    assert out_doc.sessions and out_doc.sessions[0].session_id == "cx-doc-sess"
    assert [s.message_text for s in out_doc.trajectories[0].steps] == ["Check status", "All good"]


def test_translate_codex_chat_doc_format() -> None:
    chat_doc: dict[str, Any] = {
        "id": "cx-chat-1",
        "model": "gpt-5-codex",
        "created_at": "2026-10-10T10:00:00Z",
        "messages": [
            {"role": "user", "created_at": "2026-10-10T10:00:01Z", "content": "Run echo"},
            {
                "role": "assistant",
                "created_at": "2026-10-10T10:00:02Z",
                "content": "Running",
                "tool_calls": [
                    "not-a-dict",
                    {
                        "id": "tc-1",
                        "function": {"name": "shell", "arguments": json.dumps({"cmd": "echo hi"})},
                    },
                    {"id": "tc-2", "function": "custom_fn", "arguments": {"x": 1}},
                    {"name": "bad_args_fn", "arguments": "{bad json"},
                    {"name": "scalar_args_fn", "arguments": 123},
                ],
            },
            {"role": "tool", "tool_call_id": "tc-1", "content": "hi\n"},
            {"role": "tool", "tool_call_id": "tc-2", "content": {"ok": True}, "error": True},
            {"role": "assistant", "function_call": {"name": "read_file", "arguments": "{}"}},
            {"role": "function", "name": "read_file", "content": "body"},
            {"role": "assistant", "content": ""},
            {"role": "unknown_role", "content": "ignored"},
        ],
    }
    events = translate_codex_to_atif_events(chat_doc)
    for ev in events:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(chat_doc))
    tws = doc.trajectories[0]
    assert (
        tws.trajectory.agent is not None
        and tws.trajectory.agent.model is not None
        and tws.trajectory.agent.model.name == "gpt-5-codex"
    )
    agent_steps = [s for s in tws.steps if s.source == "agent"]
    assert len(agent_steps) == 3
    assert agent_steps[0].actions is not None and len(agent_steps[0].actions) == 4
    assert agent_steps[0].actions[0].output_text == "hi\n"
    assert agent_steps[0].actions[1].errored is True
    assert agent_steps[1].actions is not None and len(agent_steps[1].actions) == 1
    assert agent_steps[1].actions[0].name == "read_file"
    assert agent_steps[1].actions[0].output_text == "body"
    assert agent_steps[2].stop_reason == "completed"


def test_translate_codex_legacy_rollout_and_event_msg_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cx_translator, "utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    legacy_lines = [
        {
            "id": "cx-legacy-1",
            "timestamp": "2026-10-10T10:00:00Z",
            "instructions": "Be terse",
            "git": {"branch": "dev", "commit": "abc123"},
        },
        {"record_type": "state", "cwd": "/tmp"},
        {
            "type": "message",
            "role": "user",
            "timestamp": "2026-10-10T10:00:01Z",
            "content": [{"type": "input_text", "text": "Inspect x.py"}],
        },
        {"type": "function_call", "name": "read_file", "arguments": '{"path": "x.py"}'},
    ]
    events = translate_codex_to_atif_events("\n".join(json.dumps(x) for x in legacy_lines))
    for ev in events:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(legacy_lines))
    tws = doc.trajectories[0]
    assert doc.sessions and doc.sessions[0].session_id == "cx-legacy-1"
    assert tws.trajectory.environments and tws.trajectory.environments[0].vcs is not None
    assert tws.trajectory.environments[0].vcs.commit == "abc123"
    assert [s.source for s in tws.steps] == ["user", "agent"]

    # Rollout without response_item messages uses event_msg user/agent_reasoning/agent_message.
    legacy_event_rollout = [
        {"type": "session_meta", "payload": {"id": "cx-ev-1"}},
        {"type": "event_msg", "payload": {"type": "user_message", "text": ""}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Summarize"}},
        {"type": "event_msg", "payload": {"type": "agent_reasoning", "message": "Thinking..."}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Done."}},
    ]
    ev_doc = AtifTrajectoriesDocument.model_validate(translate_codex(legacy_event_rollout))
    ev_steps = ev_doc.trajectories[0].steps
    assert [s.source for s in ev_steps] == ["user", "agent"]
    reasoning_parts = [p.reasoning.text for p in ev_steps[1].content if p.reasoning is not None]
    assert reasoning_parts == ["Thinking..."]
    assert ev_steps[1].message_text == "Done."

    # When response_item messages exist, legacy event_msg text records are skipped.
    with_resp = [
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "Modern user"},
        },
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Duplicate legacy"}},
    ]
    modern_doc = AtifTrajectoriesDocument.model_validate(translate_codex(with_resp))
    assert [s.message_text for s in modern_doc.trajectories[0].steps] == ["Modern user"]

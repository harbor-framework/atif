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

"""Regression tests for Codex adapter fixes."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.codex import events as cx_events
from atif.adapters.codex import norm as cx_norm
from atif.adapters.codex.norm import looks_like_codex
from atif.adapters.codex.translator import translate_codex, translate_codex_to_atif_events
from atif.v2 import AtifTrajectoriesDocument, EventRecord

_DIR_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def test_codex_meta_id_precedence_and_model_provider() -> None:
    lines: list[dict[str, Any]] = [
        {
            "timestamp": "2026-10-10T11:00:00Z",
            "type": "session_meta",
            "payload": {"id": "explicit-meta-id", "model_provider": "azure-openai"},
        },
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5-codex"},
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {"type": "reasoning", "summary": [{"text": "plan"}]},
        },
        {
            "timestamp": "2026-10-10T11:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "done"}],
            },
        },
    ]
    doc = AtifTrajectoriesDocument.model_validate(
        translate_codex(lines, filename=f"/tmp/{_DIR_UUID}/rollout.jsonl")
    )
    assert doc.sessions and doc.sessions[0].session_id == "explicit-meta-id"
    tws = doc.trajectories[0]
    assert tws.trajectory.agent and tws.trajectory.agent.model
    assert tws.trajectory.agent.model.provider == "azure-openai"
    assert tws.steps[0].model and tws.steps[0].model.provider == "azure-openai"

    # Without session_meta id, falls back to filename UUID; absent provider defaults to openai.
    no_meta_sid, _, _ = cx_events.resolve_codex_ids(
        [],
        session_id="",
        trajectory_id="",
        filename=f"/tmp/{_DIR_UUID}/rollout.jsonl",
        raw_data="x",
    )
    assert no_meta_sid == _DIR_UUID


def test_codex_rollback_flushed_before_bare_action_and_at_eof() -> None:
    lines_action: list[dict[str, Any]] = [
        {"timestamp": "2026-10-10T11:00:00Z", "type": "session_meta", "payload": {"id": "rb-act"}},
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 1"},
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "wrong answer"},
        },
        {
            "timestamp": "2026-10-10T11:00:03Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": "2026-10-10T11:00:04Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "post_rb_call",
                "name": "read_file",
                "arguments": '{"path": "a.py"}',
            },
        },
    ]
    evs = translate_codex_to_atif_events(lines_action)
    for ev in evs:
        EventRecord.model_validate(ev)
        assert not ("action" in ev["event"] and "branch" in ev["event"])
    branch_idx = next(i for i, e in enumerate(evs) if "branch" in e["event"])
    act_idx = next(i for i, e in enumerate(evs) if "action" in e["event"])
    assert branch_idx == act_idx - 1
    assert evs[branch_idx]["event"]["branch"] == {"reason": "rewind"}

    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines_action))
    assert len(doc.trajectories) == 2
    trunk, displaced = doc.trajectories
    assert [a.action_id for s in trunk.steps for a in (s.actions or [])] == ["post_rb_call"]
    assert [s.message_text for s in displaced.steps] == ["turn 1", "wrong answer"]

    # Rollback at EOF emits a standalone branch event via finalize().
    lines_eof = lines_action[:4]
    eof_evs = translate_codex_to_atif_events(lines_eof)
    for ev in eof_evs:
        EventRecord.model_validate(ev)
    assert eof_evs[-1]["event"].get("branch") == {"reason": "rewind"}
    assert "step" not in eof_evs[-1]["event"] and "action" not in eof_evs[-1]["event"]
    eof_doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines_eof))
    assert len(eof_doc.trajectories) == 2
    assert eof_doc.trajectories[0].steps == []
    assert [s.message_text for s in eof_doc.trajectories[1].steps] == ["turn 1", "wrong answer"]


def test_codex_token_count_dedup_and_distinct_turns_kept() -> None:
    tok_ev: dict[str, Any] = {
        "timestamp": "2026-10-10T11:00:02Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": {"input_tokens": 100, "output_tokens": 25}},
        },
    }
    lines: list[dict[str, Any]] = [
        {"timestamp": "2026-10-10T11:00:00Z", "type": "turn_context", "payload": {"model": "o3"}},
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
        },
        tok_ev,
        tok_ev,
        {
            "timestamp": "2026-10-10T11:00:03Z",
            "type": "event_msg",
            "payload": {"type": "task_complete"},
        },
        tok_ev,
        {
            "timestamp": "2026-10-10T11:00:04Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "next turn"},
        },
        {
            "timestamp": "2026-10-10T11:00:05Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "second reply"},
        },
        tok_ev,
    ]
    evs = translate_codex_to_atif_events(lines)
    metric_evs = [e for e in evs if e["event"].get("step", {}).get("metrics")]
    assert len(metric_evs) == 2

    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines))
    agent_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert (
        doc.trajectories[0].trajectory.agent is not None
        and doc.trajectories[0].trajectory.agent.model is not None
        and doc.trajectories[0].trajectory.agent.model.name == "o3"
    )
    assert agent_steps[1].model is not None and agent_steps[1].model.name == "o3"
    assert doc.trajectories[0].trajectory.final_metrics is not None
    assert doc.trajectories[0].trajectory.final_metrics.total_input_tokens == 200


def test_codex_norm_is_modern_past_10_exit_anchors_envelope_args_and_detection() -> None:
    leading: list[dict[str, Any]] = [{"role": "user", "content": f"m{i}"} for i in range(12)]
    leading.append(
        {
            "type": "session_meta",
            "timestamp": "2026-10-10T11:00:00Z",
            "payload": {"id": "late-mod"},
        }
    )
    recs, is_chat = cx_norm.normalize_codex_records(leading)
    assert is_chat is False and recs[-1][1] == "session_meta" and recs[-1][2]["id"] == "late-mod"

    hdr = (
        "Chunk ID: c1\nWall time: 0.2s\nProcess exited with code 0\n"
        "Output:\nProcess exited with code 9\n"
    )
    assert cx_norm.parse_codex_output_envelope(hdr)[1] == 0
    assert cx_norm.parse_codex_output_envelope("start\nProcess exited with code 2\nend")[1] is None
    assert cx_norm.parse_codex_output_envelope("The docs say Process exited with code 2")[1] is None
    assert cx_norm.parse_codex_output_envelope("out\nExit code: 4")[1] == 4

    raw_api = json.dumps({"success": False, "items": []})
    assert cx_norm.parse_codex_output_envelope(raw_api) == (raw_api, None, None)
    assert cx_norm.parse_codex_output_envelope({"output": "invalid", "success": False})[2] is None
    assert cx_norm.parse_codex_output_envelope(
        {"output": "ok", "metadata": {"duration_seconds": 0.1}, "success": False}
    ) == ("ok", None, False)

    assert cx_norm.extract_tool_call_spec("function_call", {"name": "f", "arguments": ""})[2] == {
        "raw": ""
    }
    assert cx_norm.extract_tool_call_spec("function_call", {"name": "f", "arguments": "  "})[2] == {
        "raw": "  "
    }
    assert cx_norm.extract_tool_call_spec("function_call", {"name": "f"})[2] == {}
    assert cx_norm.extract_tool_call_spec("function_call", {"name": "f", "arguments": []})[2] == {
        "raw": []
    }
    assert cx_norm.extract_tool_call_spec("custom_tool_call", {"input": ""})[2] == {"input": ""}

    assert not looks_like_codex({"messages": [{"role": "user", "content": "hi"}]})
    assert not looks_like_codex(
        {"model": "gemini-4-neon", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert not looks_like_codex(
        {"resourceSpans": [], "messages": [{"role": "user", "content": "hi"}]}
    )
    assert not looks_like_codex(
        [{"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}]
    )

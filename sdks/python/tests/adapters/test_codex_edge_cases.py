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

"""Edge-case unit and rollout translator tests for the Codex adapter."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.codex import events as cx_events
from atif.adapters.codex import norm as cx_norm
from atif.adapters.codex import steps as cx_steps
from atif.adapters.codex import translator as cx_translator
from atif.adapters.codex.translator import translate_codex, translate_codex_to_atif_events
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def test_codex_norm_and_step_helper_edge_cases() -> None:
    env_json = json.dumps({"output": {"a": 1}, "metadata": {"exit_code": 2}, "success": False})
    assert cx_norm.parse_codex_output_envelope(env_json) == ('{"a": 1}', 2, False)
    assert cx_norm.parse_codex_output_envelope("line1\nExit code: 3") == (
        "line1\nExit code: 3",
        3,
        None,
    )
    assert cx_norm.parse_codex_output_envelope("plain out") == ("plain out", None, None)
    assert cx_norm.parse_codex_output_envelope(42) == ("42", None, None)
    assert cx_norm.parse_codex_output_envelope(None) == ("", None, None)

    assert cx_norm.parse_codex_token_usage({"input_tokens": 50, "output_tokens": 10}) == {
        "input_tokens": 50,
        "output_tokens": 10,
    }

    assert cx_norm.extract_codex_message_parts(123, "user") == []
    parts = cx_norm.extract_codex_message_parts(
        [
            "",
            "str-item",
            999,
            {"type": "input_image", "image_url": {"url": "https://example.invalid/a.png"}},
            {"type": "image_url", "url": "https://example.invalid/b.png"},
            {"type": "input_text", "input_text": "prompt"},
            {"type": "output_text", "output_text": "reply"},
        ],
        "user",
    )
    assert parts == [
        {"text": "str-item"},
        {"source": {"media_type": "image/png", "uri": "https://example.invalid/a.png"}},
        {"source": {"media_type": "image/png", "uri": "https://example.invalid/b.png"}},
        {"text": "prompt"},
        {"text": "reply"},
    ]

    assert cx_norm.extract_tool_call_spec(
        "function_call", {"name": "f", "arguments": {"x": 1}}
    ) == ("", "f", {"x": 1})
    assert cx_norm.extract_tool_call_spec("function_call", {"name": "f", "arguments": "{bad"}) == (
        "",
        "f",
        {"raw": "{bad"},
    )
    assert cx_norm.extract_tool_call_spec("custom_tool_call", {"input": 7}) == (
        "",
        "custom_tool",
        {"input": 7},
    )
    assert cx_norm.extract_tool_call_spec("web_search_call", {"action": {"query": "q"}}) == (
        "",
        "web_search_call",
        {"query": "q"},
    )
    assert cx_norm.extract_tool_call_spec("local_shell_call", {}) == ("", "local_shell", {})

    assert cx_events.build_compacted_step("2026-10-10T10:00:00Z", {}, None, None) == {
        "source": "system",
        "compaction": {"trigger": "limit", "boundary": "replace"},
        "start_time": "2026-10-10T10:00:00Z",
        "end_time": "2026-10-10T10:00:00Z",
    }
    assert cx_events.build_event_msg_step("2026-10-10T10:00:00Z", "token_count", {}) is None
    assert (
        cx_events.build_legacy_event_msg_step("2026-10-10T10:00:00Z", "other", {"text": "x"})
        is None
    )

    assert cx_steps.build_reasoning_step("2026-10-10T10:00:00Z", {"content": [""]}, "") is None
    sig_only = cx_steps.build_reasoning_step(
        "2026-10-10T10:00:00Z", {"encrypted_content": "enc-only"}, ""
    )
    assert sig_only is not None and sig_only["content"] == [
        {"reasoning": {"signature": "enc-only"}}
    ]
    str_reason = cx_steps.build_reasoning_step(
        "2026-10-10T10:00:00Z",
        {"summary": [{"text": ""}], "content": "raw thought", "encrypted_content": "sig-2"},
        "o3",
    )
    assert str_reason is not None and str_reason["content"] == [
        {"reasoning": {"text": "raw thought", "signature": "sig-2"}}
    ]
    assert (
        cx_steps.build_response_message_step(
            "2026-10-10T10:00:00Z", {"role": "unknown", "content": "x"}, ""
        )
        is None
    )
    assert (
        cx_steps.build_response_message_step(
            "2026-10-10T10:00:00Z", {"role": "assistant", "content": []}, ""
        )
        is None
    )
    assert (
        cx_steps.build_response_message_step(
            "2026-10-10T10:00:00Z", {"role": "assistant", "content": "hi"}, ""
        )
        is not None
    )


def test_codex_rollout_branch_context_tools_errors_and_rollback_edges() -> None:
    lines: list[dict[str, Any]] = [
        # Start without session_meta so _ensure_init_event + turn_context update paths execute.
        {
            "timestamp": "2026-10-10T11:00:00Z",
            "type": "turn_context",
            "payload": {"model": "o3", "effort": "high", "cwd": "/work"},
        },
        {
            "timestamp": "2026-10-10T11:00:00.100Z",
            "type": "turn_context",
            "payload": {"model": "o3", "effort": "high", "cwd": "/work"},
        },
        # Rolling back before any user turn anchor is a safe no-op.
        {
            "timestamp": "2026-10-10T11:00:00.200Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "<environment_context>env</environment_context>",
            },
        },
        {
            "timestamp": "2026-10-10T11:00:01.100Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "developer", "content": "dev rule"},
        },
        {
            "timestamp": "2026-10-10T11:00:01.200Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": ""},
        },
        {
            "timestamp": "2026-10-10T11:00:01.300Z",
            "type": "response_item",
            "payload": {"type": "reasoning", "content": []},
        },
        {
            "timestamp": "2026-10-10T11:00:01.400Z",
            "type": "response_item",
            "payload": {"type": "unknown_item"},
        },
        # Tool calls: omitted call_id, custom, local_shell, non-canonical, and web_search_call.
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "*** Begin Patch",
            },
        },
        {
            "timestamp": "2026-10-10T11:00:02.100Z",
            "type": "response_item",
            "payload": {
                "type": "local_shell_call",
                "call_id": "sh_1",
                "action": {"command": ["echo", "ok"]},
            },
        },
        {
            "timestamp": "2026-10-10T11:00:02.200Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "fn_plain",
                "name": "custom_mcp",
                "arguments": "{}",
            },
        },
        {
            "timestamp": "2026-10-10T11:00:02.300Z",
            "type": "response_item",
            "payload": {
                "type": "web_search_call",
                "call_id": "ws_1",
                "status": "completed",
                "action": {"query": "atif"},
            },
        },
        # Tool outputs: explicit success, JSON exit_code, empty output, and non-shell exit code.
        {
            "timestamp": "2026-10-10T11:00:03Z",
            "type": "response_item",
            "payload": {"type": "custom_tool_call_output", "success": False, "output": ""},
        },
        {
            "timestamp": "2026-10-10T11:00:03.100Z",
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "sh_1", "output": "ok"},
        },
        {
            "timestamp": "2026-10-10T11:00:03.200Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "fn_plain",
                "output": json.dumps(
                    {"output": "done", "metadata": {"exit_code": 0}, "success": False}
                ),
            },
        },
        # Event messages: task_complete, unknown, compacted without message, turn_aborted, error.
        {
            "timestamp": "2026-10-10T11:00:04Z",
            "type": "event_msg",
            "payload": {"type": "task_complete"},
        },
        {
            "timestamp": "2026-10-10T11:00:04.100Z",
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {}},
        },
        {"timestamp": "2026-10-10T11:00:04.200Z", "type": "compacted", "payload": {}},
        {
            "timestamp": "2026-10-10T11:00:04.300Z",
            "type": "event_msg",
            "payload": {"type": "turn_aborted", "reason": "user cancelled"},
        },
        {
            "timestamp": "2026-10-10T11:00:05Z",
            "type": "event_msg",
            "payload": {"type": "error", "message": "Stream failed"},
        },
        # Late session_meta with empty git + another with forked_from_id & git fields.
        {
            "timestamp": "2026-10-10T11:00:05.500Z",
            "type": "session_meta",
            "payload": {"git": {}},
        },
        {
            "timestamp": "2026-10-10T11:00:06Z",
            "type": "session_meta",
            "payload": {
                "model": "o3",
                "forked_from_id": "cx-parent",
                "git": {"branch": "feat", "commit_hash": "deadbeef"},
            },
        },
    ]

    events = translate_codex_to_atif_events(lines)
    for ev in events:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines))
    tws = doc.trajectories[0]
    assert tws.trajectory.parent_trajectory_id == "cx-parent"
    assert tws.trajectory.parent_reason == "fork"
    assert tws.trajectory.agent is not None and tws.trajectory.agent.model is not None
    assert tws.trajectory.agent.model.reasoning_effort == "high"
    assert any(s.stop_reason == "cancelled" for s in tws.steps)
    assert any(
        s.source == "system"
        and s.stop_reason == "errored"
        and s.error is not None
        and s.error.message == "Stream failed"
        for s in tws.steps
    )

    patch_effort = cx_events.build_codex_trajectory_patch(
        cli_version="",
        model="",
        reasoning_effort="low",
        cwd="",
        git_branch="",
        git_commit="abc",
        forked_from_id="",
    )
    assert patch_effort["agent"]["model"] == {"provider": "openai", "reasoning_effort": "low"}
    assert patch_effort["environments"][0]["vcs"] == {"system": "git", "commit": "abc"}
    patch_branch = cx_events.build_codex_trajectory_patch(
        cli_version="",
        model="",
        reasoning_effort="",
        cwd="",
        git_branch="main",
        git_commit="",
        forked_from_id="",
    )
    assert patch_branch["environments"][0]["vcs"] == {"system": "git", "branch": "main"}

    direct = cx_translator.CodexTranslator(session_id="s", trajectory_id="t")
    assert direct.feed_record("", "unknown_kind", {}) == []


def _item(sec: int, **payload: Any) -> dict[str, Any]:
    return {
        "timestamp": f"2026-12-18T12:00:0{sec}Z",
        "type": "response_item",
        "payload": payload,
    }


def _usage(sec: int, *, last: int, total: int) -> dict[str, Any]:
    info = {
        "last_token_usage": {"input_tokens": last, "output_tokens": 5},
        "total_token_usage": {"input_tokens": total, "output_tokens": 5},
    }
    return {
        "timestamp": f"2026-12-18T12:00:0{sec}Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "info": info},
    }


def test_codex_agent_message_is_a_user_turn_between_model_calls() -> None:
    lines: list[dict[str, Any]] = [
        _item(1, type="message", role="user", content="Is the build green?"),
        # The first model call returns only reasoning, then a subagent reports back.
        _item(2, type="reasoning", encrypted_content="sig-1"),
        _usage(3, last=100, total=100),
        _item(
            4,
            type="agent_message",
            author="/root/tests",
            recipient="/root",
            content=[{"type": "input_text", "text": "All tests pass."}],
        ),
        _item(5, type="message", role="assistant", content="Yes, it is green."),
        _usage(6, last=150, total=250),
    ]
    for ev in translate_codex_to_atif_events(lines):
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines))
    steps = doc.trajectories[0].steps
    assert [s.source for s in steps] == ["user", "agent", "user", "agent"]
    assert steps[2].content is not None and steps[2].content[0].text == "All tests pass."
    # `agent_name` says which agent ran a step, so the sender stays out of it.
    assert [s.agent_name for s in steps] == [None] * 4
    assert steps[2].extensions == {
        "com.openai.codex": {"author": "/root/tests", "recipient": "/root"}
    }
    assert [s.metrics.input_tokens for s in steps if s.metrics is not None] == [100, 150]
    final_metrics = doc.trajectories[0].trajectory.final_metrics
    assert final_metrics is not None and final_metrics.total_input_tokens == 250

    # Rolling back one turn drops the agent message and its reply, not the user's question.
    lines.append(
        {
            "timestamp": "2026-12-18T12:00:07Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        }
    )
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines))
    assert [s.source for s in doc.trajectories[0].steps] == ["user", "agent"]

    # Malformed sender and recipient values are left out.
    ts = "2026-12-18T12:00:04Z"
    bare = cx_steps.build_agent_message_step(ts, {"author": 7, "recipient": None, "content": []})
    assert bare == {"source": "user", "start_time": ts, "end_time": ts}


def test_codex_encrypted_agent_message_in_a_rollout_without_messages() -> None:
    lines: list[dict[str, Any]] = [
        # The legacy copy of the reasoning is ignored, although no `message` item exists.
        {
            "timestamp": "2026-12-18T12:00:01Z",
            "type": "event_msg",
            "payload": {"type": "agent_reasoning", "text": "Waiting for the tests."},
        },
        _item(1, type="reasoning", summary=[{"text": "Waiting for the tests."}]),
        _usage(2, last=100, total=100),
        _item(
            3,
            type="agent_message",
            author="/root/tests",
            recipient="/root",
            content=[{"type": "encrypted_content", "encrypted_content": "opaque"}],
        ),
        _item(4, type="reasoning", encrypted_content="sig-2"),
        _usage(5, last=150, total=250),
    ]
    for ev in translate_codex_to_atif_events(lines):
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(translate_codex(lines))
    steps = doc.trajectories[0].steps
    assert [s.source for s in steps] == ["agent", "user", "agent"]
    assert steps[0].content is not None and len(steps[0].content) == 1
    assert not steps[1].content
    assert [s.metrics.input_tokens for s in steps if s.metrics is not None] == [100, 150]

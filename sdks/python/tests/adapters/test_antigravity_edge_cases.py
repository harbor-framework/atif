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

"""Edge-case, fallback, metrics, and error-path tests for the Antigravity translator."""

from __future__ import annotations

import json
from typing import Any

import pytest

from atif.adapters.antigravity import events as ag_events
from atif.adapters.antigravity import (
    looks_like_antigravity,
    translate_antigravity,
    translate_antigravity_to_atif_events,
)
from atif.adapters.antigravity import translator as ag_translator
from atif.v2 import AtifTrajectoriesDocument, EventRecord

_CHILD_TID = "33333333-3333-4333-8333-333333333333"


def test_looks_like_antigravity_and_cid_resolution() -> None:
    assert not looks_like_antigravity(b"\xff\xfe")
    assert not looks_like_antigravity([{"foo": "bar"}])
    assert looks_like_antigravity({"source": "MODEL", "content": "hi"})
    assert looks_like_antigravity(["not-a-mapping", {"thinking": "plan"}])

    cid_from_rec = ag_events.resolve_antigravity_cid(
        [{"conversationId": "conv-from-rec"}],
        session_id="",
        trajectory_id="",
        filename="plain.jsonl",
        raw_data="x",
    )
    assert cid_from_rec == "conv-from-rec"

    cid_fallback = ag_events.resolve_antigravity_cid(
        [{"type": "USER_INPUT"}],
        session_id="",
        trajectory_id="",
        filename="plain.jsonl",
        raw_data="seed-payload",
    )
    assert cid_fallback.startswith("ag-")


def test_extract_entry_metrics_gemini_minimal_and_prenormalized() -> None:
    assert ag_events.extract_entry_metrics({"content": "no usage"}) is None

    gemini_minimal = ag_events.extract_entry_metrics(
        {"usage": {"promptTokenCount": 40, "candidatesTokenCount": 12}}
    )
    assert gemini_minimal == {"input_tokens": 40, "output_tokens": 12}

    prenormalized = ag_events.extract_entry_metrics(
        {
            "token_usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "cache_read_tokens": 30,
                "cache_write_tokens": 5,
                "reasoning_tokens": 9,
            }
        }
    )
    assert prenormalized == {
        "input_tokens": 35,
        "output_tokens": 9,
        "cache_read_tokens": 30,
        "cache_write_tokens": 5,
        "reasoning_tokens": 9,
    }

    min_counts = ag_events.extract_entry_metrics({"inputTokenCount": 7, "outputTokenCount": 3})
    assert min_counts == {"input_tokens": 7, "output_tokens": 3}


def test_antigravity_summary_only_user_empty_user_checkpoint_and_ephemeral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ag_translator, "utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    calls = [
        {
            "model_id": "companion-flash",
            "step_indices": [3],
            "context_window": {"context_window_tokens": 128_000},
            "token_usage": {"input_tokens": 55, "output_tokens": 11},
        }
    ]
    records: list[dict[str, Any]] = [
        {"step_index": 0, "type": "EPHEMERAL_MESSAGE", "content": "ignored"},
        {"step_index": 1, "source": "SYSTEM_SDK", "content": "ignored sdk"},
        {
            "step_index": 2,
            "type": "USER_INPUT",
            "content": "<CONTEXT_SUMMARY>Prior work.</CONTEXT_SUMMARY>",
        },
        {
            "step_index": 3,
            "type": "CHECKPOINT",
            "content": "Compacted checkpoint",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "content": "",
        },
        {
            "step_index": 5,
            "type": "USER_INPUT",
            "content": "---\nname: yaml-agent\n---\nActual prompt",
        },
    ]

    events = translate_antigravity_to_atif_events(records, generator_calls=calls)
    for ev in events:
        EventRecord.model_validate(ev)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(records, generator_calls=calls)
    )
    tws = doc.trajectories[0]
    assert any(
        isinstance(ev.get("event", {}).get("trajectory"), dict)
        and ev["event"]["trajectory"].get("agent", {}).get("name") == "yaml-agent"
        for ev in events
    )

    # Step 2 summary emits compaction without a user step; step 4 emits an empty user step.
    user_texts = [s.message_text for s in tws.steps if s.source == "user"]
    assert user_texts == ["", "---\nname: yaml-agent\n---\nActual prompt"]
    checkpoints = [s for s in tws.steps if s.source == "system" and s.compaction is not None]
    assert len(checkpoints) == 2
    assert checkpoints[1].metrics is not None
    assert checkpoints[1].metrics.input_tokens == 55


def test_antigravity_tool_matching_orphans_inline_results_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ag_translator, "utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    calls = [
        {
            "model_id": "companion-pro",
            "step_indices": [4],
            "context_window": {"context_window_tokens": 0},
        },
        {
            "model_id": "companion-pro",
            "step_indices": [7],
            "context_window": {"context_window_tokens": 500_000},
            "token_usage": {"input_tokens": 90, "output_tokens": 20},
        },
    ]
    records: list[dict[str, Any]] = [
        # Orphan TOOL_OUTPUT_TYPES entry before any pending tool call (sets init agent & model).
        {
            "step_index": 0,
            "type": "RUN_COMMAND",
            "agent_name": "custom-ag",
            "model": "gemini-init",
            "call_id": "orphan-1",
            "name": "run_command",
            "content": (
                "Created At: 2026-10-10T12:00:00Z\nThe command exited with code 2\nOutput: fail"
            ),
        },
        # Planner with two pending actions.
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "Calling two tools",
            "tool_calls": [
                "not-a-dict",
                {"id": "call_a", "name": "read_file", "arguments": {"path": "a.py"}},
                {"id": "call_b", "name": "run_command", "arguments": {"CommandLine": "ls"}},
            ],
        },
        # CONVERSATION_HISTORY must not clear pending actions.
        {"step_index": 2, "type": "CONVERSATION_HISTORY", "content": ""},
        # Match call_b by call_id (skipping call_a) with error exit code 2.
        {
            "step_index": 3,
            "type": "TOOL_RESPONSE",
            "call_id": "call_b",
            "content": "The command exited with code 2\nOutput: missing",
        },
        # Second planner batch tests matching by tool name and FIFO fallback.
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "call_c", "name": "tool_one", "arguments": {}},
                {"id": "call_d", "name": "tool_two", "arguments": {}},
            ],
        },
        {"step_index": 5, "type": "TOOL_RESPONSE", "name": "tool_two", "content": ""},
        {
            "step_index": 6,
            "type": "TOOL_RESPONSE",
            "call_id": "missing-cid",
            "name": "unmatched",
            "content": "fifo output",
        },
        # Companion backfill + inline tool results + invoke_subagent with and without /brain/ CID.
        {
            "step_index": 7,
            "type": "PLANNER_RESPONSE",
            "content": "",
            "tool_calls": [
                {"id": "sub_ok", "name": "invoke_subagent", "arguments": {"prompt": "hi"}},
                {"id": "sub_no_cid", "name": "invoke_subagent", "arguments": {"prompt": "empty"}},
                {"id": "inl_str", "name": "custom_x", "arguments": {}, "result": "ok"},
                {"id": "inl_map", "name": "custom_y", "arguments": {}, "result": {"k": 1}},
                {"id": "inl_lst", "name": "custom_z", "arguments": {}, "result": [1, 2]},
            ],
        },
        {"step_index": 8, "type": "TOOL_RESPONSE", "call_id": "sub_no_cid", "content": "no uuid"},
        {
            "step_index": 9,
            "type": "TOOL_RESPONSE",
            "call_id": "sub_ok",
            "content": f"Log under /brain/{_CHILD_TID}/notes.md",
        },
        # System error (error field without content) + planner error without model/content.
        {"step_index": 10, "type": "ERROR_MESSAGE", "content": "", "error": "disk full"},
        {
            "step_index": 11,
            "type": "PLANNER_RESPONSE",
            "status": "ERROR",
            "error": "rate limited",
        },
    ]

    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(json.dumps(records), generator_calls=calls)
    )
    tws = doc.trajectories[0]
    traj = tws.trajectory
    assert traj.agent is not None and traj.agent.name == "custom-ag"
    assert traj.agent.model is not None and traj.agent.model.name == "gemini-init"

    sys_errs = [
        s
        for s in tws.steps
        if s.source == "system" and s.error is not None and s.error.message == "disk full"
    ]
    assert len(sys_errs) == 1

    agent_steps = [s for s in tws.steps if s.source == "agent"]
    assert agent_steps[2].model is not None
    assert agent_steps[2].model.context_window_tokens == 500_000
    assert agent_steps[2].metrics is not None and agent_steps[2].metrics.input_tokens == 90
    assert agent_steps[2].actions is not None
    sub_acts = {a.action_id: a for a in agent_steps[2].actions}
    assert sub_acts["sub_ok"].canonical is not None and sub_acts["sub_ok"].canonical.subagent
    assert sub_acts["sub_ok"].canonical.subagent.trajectory_id == _CHILD_TID
    assert sub_acts["sub_no_cid"].canonical is not None
    assert sub_acts["sub_no_cid"].canonical.subagent is not None
    assert sub_acts["sub_no_cid"].canonical.subagent.trajectory_id is None
    assert agent_steps[-1].stop_reason == "errored"
    assert agent_steps[-1].error is not None and agent_steps[-1].error.message == "rate limited"

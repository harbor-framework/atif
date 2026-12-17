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

"""Edge-case, subagent, media, and error-path tests for the Claude Code translator."""

from __future__ import annotations

from typing import Any, cast

import pytest

from atif.adapters.claude_code import translate_claude_code, translate_claude_code_to_atif_events
from atif.adapters.claude_code import translator as cc_translator
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def test_claude_code_skipped_entries_late_model_media_errors_and_interrupted_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cc_translator, "utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    entries: list[Any] = [
        "non-dict-ignored",
        {
            "type": "summary",
            "uuid": "sum-1",
            "summary": "Diagnose build failure",
            "cwd": "/repo",
            "gitBranch": "main",
            "version": "1.2.0",
            "message": {"model": "<synthetic>"},
        },
        # Root compact boundary without preTokens or parent.
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "sys-root-cmp",
            "content": "Context compacted.",
            "compactMetadata": {"trigger": "manual"},
        },
        # Multi-hop skipped entries (progress + isMeta + sidechain + unknown parent).
        {"type": "progress", "uuid": "skip-1", "parentUuid": "missing-parent"},
        {
            "type": "user",
            "uuid": "skip-2",
            "parentUuid": "skip-1",
            "isMeta": True,
            "message": {"content": "meta"},
        },
        {
            "type": "user",
            "uuid": "skip-3",
            "parentUuid": "skip-1",
            "isSidechain": True,
            "message": {"content": "side"},
        },
        {"type": "custom_unknown", "uuid": "skip-4", "parentUuid": "sys-root-cmp"},
        {
            "type": "user",
            "uuid": "skip-empty-u",
            "parentUuid": "skip-2",
            "message": {"content": "   "},
        },
        {
            "type": "assistant",
            "uuid": "skip-empty-a",
            "parentUuid": "skip-empty-u",
            "message": {"content": []},
        },
        {
            "type": "system",
            "subtype": "info",
            "level": "info",
            "uuid": "skip-sys",
            "parentUuid": "skip-4",
        },
        # Command prefix user entry becomes system step + mixed list user entry with media.
        {
            "type": "user",
            "uuid": "u-cmd",
            "parentUuid": "skip-sys",
            "message": {"content": "<command-name>/help</command-name>"},
        },
        {
            "type": "user",
            "uuid": "u-media",
            "parentUuid": "u-cmd",
            "message": {
                "content": [
                    "raw-item",
                    {
                        "type": "image",
                        "source": {"type": "url", "url": "https://example.invalid/in.png"},
                    },
                    {"type": "text", "text": "Inspect this"},
                ]
            },
        },
        # Late model discovery + rich assistant blocks + Bash call interrupted by user.
        {
            "type": "assistant",
            "uuid": "a-rich",
            "parentUuid": "u-media",
            "message": {
                "id": "msg_rich",
                "model": "claude-opus-4-6",
                "stop_reason": "tool_use",
                "content": [
                    "raw-str-block",
                    {"type": "thinking", "thinking": "hmmm", "signature": "sig-1"},
                    {"type": "redacted_thinking", "data": "enc-1"},
                    {"type": "text", "text": ""},
                    {
                        "type": "document",
                        "source": {"type": "url", "url": "https://example.invalid/d.pdf"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tu_bash",
                        "name": "Bash",
                        "input": {"command": "rm -rf /tmp/x"},
                    },
                    {"type": "tool_use", "id": "tu_custom", "name": "mcp_tool", "input": "bad"},
                ],
                "usage": {"input_tokens": 12, "output_tokens": 8},
            },
        },
        {
            "type": "user",
            "uuid": "u-res",
            "parentUuid": "a-rich",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_bash",
                        "is_error": True,
                        "content": "Request interrupted by user",
                    },
                    {"type": "tool_result", "tool_use_id": "tu_custom", "content": ""},
                ]
            },
        },
        # Top-level tool_result, plain-str assistant, metrics-only assistant, API & system error.
        {
            "type": "tool_result",
            "uuid": "tr-top",
            "parentUuid": "u-res",
            "tool_use_id": "tu_orphan",
            "content": "ok",
        },
        {
            "type": "assistant",
            "uuid": "a-str",
            "parentUuid": "tr-top",
            "message": {"content": "Plain text"},
        },
        {
            "type": "assistant",
            "uuid": "a-met",
            "parentUuid": "a-str",
            "message": {"usage": {"input_tokens": 2, "output_tokens": 1}},
        },
        {
            "type": "assistant",
            "uuid": "a-err",
            "parentUuid": "a-met",
            "isApiErrorMessage": True,
            "message": {"content": [{"type": "text", "text": "Overloaded"}]},
        },
        {
            "type": "system",
            "level": "error",
            "uuid": "sys-err",
            "parentUuid": "a-err",
            "message": {"code": 500},
        },
        {
            "type": "system",
            "level": "error",
            "uuid": "sys-empty-err",
            "parentUuid": "sys-err",
            "message": "",
        },
    ]

    events = translate_claude_code_to_atif_events(entries, session_id="cc-edge-1")
    for ev in events:
        EventRecord.model_validate(ev)
    assert any(
        ev.get("event", {}).get("trajectory", {}).get("agent", {}).get("model", {}).get("name")
        == "claude-opus-4-6"
        for ev in events
    )

    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-edge-1")
    )
    tws = doc.trajectories[0]
    assert tws.trajectory.title == "Diagnose build failure"
    assert tws.trajectory.environments and tws.trajectory.environments[0].vcs is not None
    assert tws.trajectory.environments[0].vcs.branch == "main"

    rich_agent = next(s for s in tws.steps if s.source == "agent" and s.actions)
    assert rich_agent.actions is not None
    bash_act = rich_agent.actions[0]
    assert bash_act.errored is False
    assert bash_act.approval is not None and bash_act.approval.decision == "rejected"
    assert bash_act.canonical is not None and bash_act.canonical.shell_command is not None
    assert bash_act.canonical.shell_command.exit_code is None

    assert any(
        s.source == "agent"
        and s.stop_reason == "errored"
        and s.error is not None
        and s.error.message == "Overloaded"
        for s in tws.steps
    )
    assert any(
        s.source == "system"
        and s.stop_reason == "errored"
        and s.error is not None
        and s.error.message == '{"code": 500}'
        for s in tws.steps
    )


def test_claude_code_subagent_init_metadata_on_first_entry() -> None:
    doc = {
        "sessionId": "parent-sess-9",
        "cwd": "/sub",
        "gitBranch": "sub-branch",
        "version": "2.0.1",
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "type": "user",
                "uuid": "su-1",
                "sessionId": "parent-sess-9",
                "isSidechain": True,
                "timestamp": "2026-10-10T10:00:00Z",
                "message": {"role": "user", "content": "Run subagent task"},
            }
        ],
    }
    doc_out = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(doc, filename="/logs/agent-worker1.jsonl")
    )
    tws = doc_out.trajectories[0]
    assert tws.trajectory_id == "parent-sess-9#sub-worker1"
    assert tws.trajectory.parent_trajectory_id == "parent-sess-9"
    assert tws.trajectory.parent_reason == "subagent"
    assert tws.trajectory.agent is not None and tws.trajectory.agent.version == "2.0.1"
    assert (
        tws.trajectory.agent.model is not None
        and tws.trajectory.agent.model.name == "claude-sonnet-4-6"
    )

    direct = cc_translator.ClaudeCodeTranslator(session_id="s", trajectory_id="t")
    assert direct.feed(cast(Any, "non-mapping")) == []

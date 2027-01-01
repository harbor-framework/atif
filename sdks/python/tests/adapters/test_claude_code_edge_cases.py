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

import atif
from atif.adapters.claude_code import translator as cc_translator
from atif.adapters.claude_code.events import build_compact_boundary_step
from atif.adapters.claude_code.translator import (
    translate_claude_code,
    translate_claude_code_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord

from ._compat import validate_events_strict


def test_claude_code_skipped_entries_late_model_media_errors_and_interrupted_tool() -> None:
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


_SUMMARY_TEXT = (
    "This session is being continued from a previous conversation. Summary: read foo.py."
)


def _compaction_turn(n: int, parent: str | None, minute: int) -> list[dict[str, Any]]:
    """One user prompt and one assistant reply before a compaction."""
    return [
        {
            "type": "user",
            "uuid": f"u{n}",
            "parentUuid": parent,
            "sessionId": "cc-cmp-1",
            "timestamp": f"2026-12-01T10:{minute:02d}:00Z",
            "message": {"role": "user", "content": f"prompt {n}"},
        },
        {
            "type": "assistant",
            "uuid": f"a{n}",
            "parentUuid": f"u{n}",
            "sessionId": "cc-cmp-1",
            "timestamp": f"2026-12-01T10:{minute:02d}:02Z",
            "message": {
                "id": f"msg_{n}",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": f"reply {n}"}],
            },
        },
    ]


def _compact_boundary(
    uuid: str, logical_parent: str, minute: int, **metadata: Any
) -> dict[str, Any]:
    """A `compact_boundary` record as Claude Code writes it, with the fixed marker text."""
    return {
        "type": "system",
        "subtype": "compact_boundary",
        "uuid": uuid,
        "parentUuid": None,
        "logicalParentUuid": logical_parent,
        "sessionId": "cc-cmp-1",
        "timestamp": f"2026-12-01T10:{minute:02d}:30Z",
        "content": "Conversation compacted",
        "compactMetadata": {"trigger": "auto", "preTokens": 167000, "postTokens": 4200} | metadata,
    }


def _compact_summary(uuid: str, parent: str | None, minute: int) -> dict[str, Any]:
    """The summary record. Claude Code stamps the summary earlier than the boundary record."""
    return {
        "type": "user",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": "cc-cmp-1",
        "timestamp": f"2026-12-01T10:{minute:02d}:10Z",
        "isCompactSummary": True,
        "isVisibleInTranscriptOnly": True,
        "message": {"role": "user", "content": _SUMMARY_TEXT},
    }


def _attachment(uuid: str, parent: str, minute: int) -> dict[str, Any]:
    return {
        "type": "attachment",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": "cc-cmp-1",
        "timestamp": f"2026-12-01T10:{minute:02d}:30Z",
        "attachment": {"type": "todo_reminder"},
    }


def _translate_compaction(
    entries: list[dict[str, Any]], *, time_warnings: int = 0
) -> AtifTrajectoriesDocument:
    validate_events_strict(translate_claude_code_to_atif_events(entries, session_id="cc-cmp-1"))
    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-cmp-1")
    )
    findings = atif.validate_bytes(atif.dumps(doc))
    assert [f.rule_id for f in findings] == ["chronology-inversion"] * time_warnings
    return doc


@pytest.mark.parametrize("attachments", [0, 3], ids=["adjacent", "attachments-between"])
def test_claude_code_compaction_boundary_and_summary_make_one_step(attachments: int) -> None:
    between = [
        _attachment(f"at{i}", "c1" if i == 0 else f"at{i - 1}", 5) for i in range(attachments)
    ]
    summary_parent = between[-1]["uuid"] if between else "c1"
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5),
        *between,
        _compact_summary("s1", summary_parent, 5),
        {**_compaction_turn(2, "s1", 6)[1], "parentUuid": "s1"},
    ]
    steps = _translate_compaction(entries).trajectories[0].steps
    assert [s.source for s in steps] == ["user", "agent", "system", "agent"]

    step = steps[2]
    assert step.event_ids == ["c1", "s1"]
    comp = step.compaction
    assert comp is not None
    assert (comp.trigger, comp.boundary) == ("limit", "replace")
    assert (comp.tokens_before, comp.tokens_after) == (167000, 4200)
    assert comp.summary == _SUMMARY_TEXT
    assert (comp.event_id_end, comp.step_id_end) == ("a1", 2)
    # The marker text of the boundary record is neither the summary nor step content.
    assert [part.text for part in step.content] == [_SUMMARY_TEXT]
    # The step keeps the boundary time, not the earlier time of the summary record.
    assert step.start_time == step.end_time == "2026-12-01T10:05:30Z"


def test_claude_code_manual_compaction_keeps_its_trigger() -> None:
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5, trigger="manual"),
        _compact_summary("s1", "c1", 5),
    ]
    comp_steps = [s for s in _translate_compaction(entries).trajectories[0].steps if s.compaction]
    assert len(comp_steps) == 1
    assert comp_steps[0].compaction is not None
    assert comp_steps[0].compaction.trigger == "manual"
    assert comp_steps[0].compaction.summary == _SUMMARY_TEXT


@pytest.mark.parametrize(
    "between",
    [
        {"type": "user", "message": {"role": "user", "content": "[Request interrupted by user]"}},
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "late"}],
            },
        },
    ],
    ids=["interrupt-marker", "late-tool-result"],
)
def test_claude_code_compaction_folds_across_records_that_open_no_step(
    between: dict[str, Any],
) -> None:
    turn = _compaction_turn(1, None, 0)
    turn[1]["message"]["content"] = [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]
    turn[1]["message"]["stop_reason"] = "tool_use"
    entries = [
        *turn,
        _compact_boundary("c1", "a1", 5, trigger="manual"),
        {
            **between,
            "uuid": "x1",
            "parentUuid": "c1",
            "sessionId": "cc-cmp-1",
            "timestamp": "2026-12-01T10:05:31Z",
        },
        _compact_summary("s1", "x1", 5),
    ]
    comp_steps = [s for s in _translate_compaction(entries).trajectories[0].steps if s.compaction]
    assert len(comp_steps) == 1
    step = comp_steps[0]
    assert step.event_ids[0] == "c1" and step.event_ids[-1] == "s1"
    assert step.compaction is not None
    assert step.compaction.trigger == "manual"
    assert step.start_time == step.end_time == "2026-12-01T10:05:30Z"


def test_claude_code_compaction_summary_that_cannot_fold_keeps_the_trigger() -> None:
    # A result for an unknown tool call opens an agent step in front of the summary step.
    summary = _compact_summary("s1", "c1", 5)
    summary["message"]["content"] = [
        {"type": "tool_result", "tool_use_id": "t-unknown", "content": "out"},
        {"type": "text", "text": _SUMMARY_TEXT},
    ]
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5, trigger="manual"),
        summary,
    ]
    # That agent step takes the earlier time of the summary record: one time-order warning.
    steps = _translate_compaction(entries, time_warnings=1).trajectories[0].steps
    comp_steps = [s for s in steps if s.compaction]
    assert [s.event_ids for s in comp_steps] == [["c1"], ["s1"]]
    comp = comp_steps[1].compaction
    assert comp is not None
    assert (comp.trigger, comp.boundary, comp.summary) == ("manual", "replace", _SUMMARY_TEXT)
    assert comp_steps[1].start_time == "2026-12-01T10:05:10Z"


def test_claude_code_two_compactions_make_two_steps() -> None:
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5),
        _compact_summary("s1", "c1", 5),
        *_compaction_turn(2, "s1", 6),
        _compact_boundary("c2", "a2", 9, preTokens=90000, postTokens=3000),
        _compact_summary("s2", "c2", 9),
    ]
    comp_steps = [s for s in _translate_compaction(entries).trajectories[0].steps if s.compaction]
    assert [s.event_ids for s in comp_steps] == [["c1", "s1"], ["c2", "s2"]]
    tokens = [
        (s.compaction.tokens_before, s.compaction.tokens_after) for s in comp_steps if s.compaction
    ]
    assert tokens == [(167000, 4200), (90000, 3000)]


def test_claude_code_compaction_boundary_without_summary_stays_alone() -> None:
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5),
        *_compaction_turn(2, "c1", 6),
    ]
    steps = _translate_compaction(entries).trajectories[0].steps
    assert [s.source for s in steps] == ["user", "agent", "system", "user", "agent"]

    boundary, prompt = steps[2], steps[3]
    assert boundary.event_ids == ["c1"]
    assert boundary.compaction is not None
    assert boundary.compaction.summary is None
    assert (boundary.compaction.tokens_before, boundary.compaction.tokens_after) == (167000, 4200)
    assert not boundary.content
    # A normal prompt after a boundary becomes a separate user step.
    assert prompt.compaction is None
    assert [part.text for part in prompt.content] == ["prompt 2"]
    assert prompt.start_time == "2026-12-01T10:06:00Z"


def test_claude_code_compaction_summary_without_boundary_is_a_full_step() -> None:
    # The first compaction used up the boundary, so the later summary stands alone.
    entries = [
        *_compaction_turn(1, None, 0),
        _compact_boundary("c1", "a1", 5, trigger="manual"),
        _compact_summary("s1", "c1", 5),
        *_compaction_turn(2, "s1", 6),
        _compact_summary("s2", "a2", 9),
    ]
    comp_steps = [s for s in _translate_compaction(entries).trajectories[0].steps if s.compaction]
    assert [s.event_ids for s in comp_steps] == [["c1", "s1"], ["s2"]]
    step = comp_steps[1]
    assert step.compaction is not None
    assert (step.compaction.trigger, step.compaction.boundary) == ("limit", "replace")
    assert step.compaction.summary == _SUMMARY_TEXT
    assert step.compaction.tokens_after is None
    assert step.start_time == step.end_time == "2026-12-01T10:09:10Z"


def test_claude_code_compaction_summary_on_another_branch_is_not_folded() -> None:
    # The parent of the summary is an earlier record, so the summary opens a separate branch.
    entries = [
        *_compaction_turn(1, None, 0),
        *_compaction_turn(2, "a1", 2),
        _compact_boundary("c1", "a2", 5),
        _compact_summary("s1", "a1", 5),
    ]
    doc = _translate_compaction(entries)
    comp_steps = [s for tws in doc.trajectories for s in tws.steps if s.compaction]
    assert sorted(s.event_ids for s in comp_steps) == [["c1"], ["s1"]]
    summary_step = next(s for s in comp_steps if s.event_ids == ["s1"])
    assert summary_step.compaction is not None
    assert summary_step.compaction.trigger == "limit"
    assert summary_step.start_time == "2026-12-01T10:05:10Z"


def test_claude_code_compaction_tokens_after_guards_invalid_values() -> None:
    def tokens_after(value: Any) -> Any:
        step = build_compact_boundary_step(
            {"content": "Conversation compacted", "compactMetadata": {"postTokens": value}},
            "2026-12-01T10:05:30Z",
            end_event_id=None,
        )
        assert "summary" not in step["compaction"] and "content" not in step
        return step["compaction"].get("tokens_after")

    assert tokens_after(-10) is None
    assert tokens_after("oops") is None
    assert tokens_after(None) is None
    assert tokens_after(0) == 0
    assert tokens_after(4200) == 4200

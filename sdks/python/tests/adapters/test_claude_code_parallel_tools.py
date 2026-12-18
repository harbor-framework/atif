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

"""Regression tests for Claude Code parallel tool-result branching and manage_task stop."""

from __future__ import annotations

from typing import Any

from atif.adapters._common import canonicalize_action
from atif.adapters.claude_code.translator import (
    translate_claude_code,
    translate_claude_code_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def _t(s: int) -> str:
    return f"2026-10-26T10:00:0{s}Z"


def _e(
    uuid: str,
    parent: str | None,
    role: str,
    content: Any,
    *,
    ts: str,
    msg_id: str | None = None,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": role, "content": content}
    if msg_id is not None:
        msg["id"] = msg_id
    if stop_reason is not None:
        msg["stop_reason"] = stop_reason
    return {
        "type": role,
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": ts,
        "sessionId": "cc-par",
        "message": msg,
    }


def _tu(tid: str, file_path: str) -> list[dict[str, Any]]:
    return [{"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": file_path}}]


def _tr(tid: str, content: str, extra_text: str | None = None) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [{"type": "tool_result", "tool_use_id": tid, "content": content}]
    if extra_text is not None:
        blocks.append({"type": "text", "text": extra_text})
    return blocks


def _txt(text: str) -> list[dict[str, str]]:
    return [{"type": "text", "text": text}]


def test_parallel_tool_results_do_not_create_spurious_rewind_branch() -> None:
    entries = [
        _e("u1", None, "user", "Check a and b.", ts=_t(0)),
        _e("a1-txt", "u1", "assistant", _txt("Checking."), ts=_t(1), msg_id="msg_1"),
        _e("a1-t1", "a1-txt", "assistant", _tu("tu_1", "a.py"), ts=_t(2), msg_id="msg_1"),
        _e(
            "a1-t2",
            "a1-t1",
            "assistant",
            _tu("tu_2", "b.py"),
            ts=_t(3),
            msg_id="msg_1",
            stop_reason="tool_use",
        ),
        # Each tool_result links back to its own tool_use entry (Claude Code parallel pattern).
        _e("tr-1", "a1-t1", "user", _tr("tu_1", "A"), ts=_t(4)),
        _e("tr-2", "a1-t2", "user", _tr("tu_2", "B"), ts=_t(5)),
        _e(
            "a2",
            "tr-2",
            "assistant",
            _txt("Both done."),
            ts=_t(6),
            msg_id="msg_2",
            stop_reason="end_turn",
        ),
    ]
    events = translate_claude_code_to_atif_events(entries, session_id="cc-par")
    assert all("branch" not in ev.get("event", {}) for ev in events)
    for ev in events:
        if ev.get("type") == "event":
            EventRecord.model_validate(ev)

    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-par")
    )
    assert len(doc.trajectories) == 1
    tws = doc.trajectories[0]
    assert tws.trajectory.status == "completed"
    assert [(s.step_id, s.source, len(s.actions or [])) for s in tws.steps] == [
        (1, "user", 0),
        (2, "agent", 2),
        (3, "agent", 0),
    ]
    outputs = {a.action_id: a.output[0].text for a in (tws.steps[1].actions or []) if a.output}
    assert outputs == {"tu_1": "A", "tu_2": "B"}


def test_late_displaced_tool_result_does_not_branch_or_hijack_trunk() -> None:
    entries = [
        _e("u1", None, "user", "First prompt.", ts=_t(0)),
        _e(
            "a1",
            "u1",
            "assistant",
            [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "sleep 5"}}],
            ts=_t(1),
            msg_id="msg_1",
            stop_reason="tool_use",
        ),
        # Real rewind back to u1 before tu_1 returns.
        _e("u2", "u1", "user", "Second prompt.", ts=_t(2)),
        # Late tool_result from displaced a1 must stay on the displaced branch.
        _e(
            "tr-late",
            "a1",
            "user",
            [{"type": "tool_result", "tool_use_id": "tu_1", "content": "late"}],
            ts=_t(3),
        ),
        # Continuation off u2 remains on the winning trunk without another branch.
        _e(
            "a2",
            "u2",
            "assistant",
            _txt("Second answer."),
            ts=_t(4),
            msg_id="msg_2",
            stop_reason="end_turn",
        ),
    ]
    events = translate_claude_code_to_atif_events(entries, session_id="cc-late")
    branch_ids = [ev["event"]["event_id"] for ev in events if "branch" in ev.get("event", {})]
    assert branch_ids == ["u2"]

    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-late")
    )
    assert len(doc.trajectories) == 2
    main, displaced = doc.trajectories
    assert [s.source for s in main.steps] == ["user", "user", "agent"]
    assert displaced.trajectory.parent_reason == "retry"
    assert displaced.trajectory.parent_step_id == 1
    assert len(displaced.steps) == 1
    assert displaced.steps[0].actions and displaced.steps[0].actions[0].output
    assert displaced.steps[0].actions[0].output[0].text == "late"


def test_interleaved_tool_result_between_same_response_chunks_does_not_branch() -> None:
    entries = [
        _e("u1", None, "user", "Run two tools.", ts=_t(0)),
        _e("a1-t1", "u1", "assistant", _tu("tu_1", "a.py"), ts=_t(1), msg_id="msg_1"),
        _e("tr-1", "a1-t1", "user", _tr("tu_1", "A"), ts=_t(2)),
        _e(
            "a1-t2",
            "a1-t1",
            "assistant",
            _tu("tu_2", "b.py"),
            ts=_t(3),
            msg_id="msg_1",
            stop_reason="tool_use",
        ),
        _e("tr-2", "a1-t2", "user", _tr("tu_2", "B"), ts=_t(4)),
        _e(
            "a2",
            "tr-1",
            "assistant",
            [{"type": "text", "text": "Done."}],
            ts=_t(5),
            msg_id="msg_2",
            stop_reason="end_turn",
        ),
    ]
    events = translate_claude_code_to_atif_events(entries, session_id="cc-inter")
    assert all("branch" not in ev.get("event", {}) for ev in events)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-inter")
    )
    assert len(doc.trajectories) == 1
    assert len(doc.trajectories[0].steps) == 3
    assert len(doc.trajectories[0].steps[1].actions or []) == 2


def test_mixed_tool_result_text_and_interrupt_do_not_branch() -> None:
    entries = [
        _e("u1", None, "user", "Check a and b.", ts=_t(0)),
        _e("a1-t1", "u1", "assistant", _tu("tu_1", "a.py"), ts=_t(1), msg_id="msg_1"),
        _e(
            "a1-t2",
            "a1-t1",
            "assistant",
            _tu("tu_2", "b.py"),
            ts=_t(2),
            msg_id="msg_1",
            stop_reason="tool_use",
        ),
        _e(
            "tr-1",
            "a1-t1",
            "user",
            _tr("tu_1", "A", "[Request interrupted by user for tool use]"),
            ts=_t(3),
        ),
        _e("tr-2", "a1-t2", "user", _tr("tu_2", "B", "Stop there."), ts=_t(4)),
        _e(
            "a2",
            "tr-2",
            "assistant",
            [{"type": "text", "text": "Stopped."}],
            ts=_t(5),
            msg_id="msg_2",
            stop_reason="end_turn",
        ),
    ]
    events = translate_claude_code_to_atif_events(entries, session_id="cc-mix")
    assert all("branch" not in ev.get("event", {}) for ev in events)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-mix")
    )
    assert len(doc.trajectories) == 1
    outputs = {
        a.action_id: a.output[0].text
        for s in doc.trajectories[0].steps
        for a in (s.actions or [])
        if a.output
    }
    assert outputs == {"tu_1": "A", "tu_2": "B"}


def test_parallel_tool_results_without_response_id_do_not_branch() -> None:
    entries = [
        _e("u1", None, "user", "Run two tools.", ts=_t(0)),
        _e("a1-t1", "u1", "assistant", _tu("tu_1", "a.py"), ts=_t(1)),
        _e("a1-t2", "a1-t1", "assistant", _tu("tu_2", "b.py"), ts=_t(2), stop_reason="tool_use"),
        _e("tr-1", "a1-t1", "user", _tr("tu_1", "A"), ts=_t(3)),
        _e("tr-2", "a1-t2", "user", _tr("tu_2", "B"), ts=_t(4)),
        _e(
            "a2",
            "tr-1",
            "assistant",
            [{"type": "text", "text": "Done."}],
            ts=_t(5),
            stop_reason="end_turn",
        ),
    ]
    events = translate_claude_code_to_atif_events(entries, session_id="cc-noid")
    assert all("branch" not in ev.get("event", {}) for ev in events)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(entries, session_id="cc-noid")
    )
    assert len(doc.trajectories) == 1
    assert {
        a.action_id: a.output[0].text
        for a in (doc.trajectories[0].steps[1].actions or [])
        if a.output
    } == {"tu_1": "A", "tu_2": "B"}


def test_no_id_rewind_after_tool_result_still_branches() -> None:
    base = [
        _e("u1", None, "user", "Go", ts=_t(0)),
        _e("a1", "u1", "assistant", _tu("tu_1", "a.py"), ts=_t(1)),
        _e("tr1", "a1", "user", _tr("tu_1", "A"), ts=_t(2)),
    ]
    ans1 = _e("a2", "tr1", "assistant", _txt("Ans1"), ts=_t(3), stop_reason="end_turn")
    cases = [
        [*base, ans1, _e("u2", "tr1", "user", "Rewind!", ts=_t(4))],
        [
            *base,
            ans1,
            _e("a2b", "tr1", "assistant", _txt("Ans2"), ts=_t(4), stop_reason="end_turn"),
        ],
        [
            *base,
            _e("a2", "tr1", "assistant", _tu("tu_2", "b.py"), ts=_t(3)),
            _e("a1r", "a1", "assistant", _txt("Retry"), ts=_t(4)),
        ],
    ]
    for entries in cases:
        doc = AtifTrajectoriesDocument.model_validate(
            translate_claude_code(entries, session_id="cc-rw")
        )
        assert len(doc.trajectories) == 2


def test_manage_task_stop_maps_to_task_stop() -> None:
    for verb in ("kill", "stop", "cancel"):
        canon = canonicalize_action("manage_task", {"action": verb, "task_id": "t-1"})
        assert canon == {"type": "task_stop", "task_stop": {"task_id": "t-1"}}

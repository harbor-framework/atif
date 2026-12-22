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

"""Tests for the Hermes session adapter."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters._common.events import consolidate_events
from atif.adapters.hermes.translator import translate_hermes_to_atif_events
from atif.v2.documents import TrajectoryWithSteps


def _session(*messages: dict[str, Any]) -> dict[str, Any]:
    """Return a made-up exported session holding ``messages``."""
    return {"id": "demo-session", "started_at": 1798000000.0, "messages": list(messages)}


def _message(row_id: int, role: str, content: str, **fields: Any) -> dict[str, Any]:
    return {
        "id": row_id,
        "role": role,
        "content": content,
        "timestamp": 1798000000.0 + row_id,
        **fields,
    }


def _convert(*messages: dict[str, Any]) -> TrajectoryWithSteps:
    return consolidate_events(translate_hermes_to_atif_events(_session(*messages)), bundle=False)


def _source_and_text(trajectory: TrajectoryWithSteps) -> list[tuple[str, list[str | None]]]:
    return [(step.source, [part.text for part in step.content]) for step in trajectory.steps]


def test_user_and_assistant_text_become_one_step_each() -> None:
    trajectory = _convert(
        _message(1, "user", "look at a.txt"),
        _message(2, "assistant", "I read it."),
    )

    assert _source_and_text(trajectory) == [
        ("user", ["look at a.txt"]),
        ("agent", ["I read it."]),
    ]


def test_back_to_back_assistant_messages_stay_separate_steps() -> None:
    trajectory = _convert(
        _message(1, "assistant", "First reply."),
        _message(2, "assistant", "Second reply."),
    )

    assert _source_and_text(trajectory) == [
        ("agent", ["First reply."]),
        ("agent", ["Second reply."]),
    ]


def test_tool_call_and_its_output_become_one_action() -> None:
    call = {
        "id": "call_7",
        "type": "function",
        "function": {"name": "terminal", "arguments": '{"command": "ls"}'},
    }
    trajectory = _convert(
        _message(6, "assistant", "", tool_calls=[call]),
        _message(7, "tool", "a.txt", tool_call_id="call_7"),
        _message(8, "assistant", "Fixed with B."),
    )

    assert len(trajectory.steps) == 2
    [action] = trajectory.steps[0].actions
    assert action.action_id == "call_7"
    assert action.name == "terminal"
    assert action.arguments == {"command": "ls"}
    assert action.output_text == "a.txt"
    assert trajectory.steps[1].actions == []


def test_archived_output_wins_over_its_trimmed_copy() -> None:
    call = {
        "id": "call_7",
        "type": "function",
        "function": {"name": "terminal", "arguments": '{"command": "ls"}'},
    }
    trajectory = _convert(
        _message(6, "assistant", "", tool_calls=[call], active=1, compacted=0),
        _message(7, "tool", "[output trimmed]", tool_call_id="call_7", active=1, compacted=0),
        _message(8, "assistant", "I see three files.", active=1, compacted=0),
        _message(12, "tool", "a.txt, b.txt, c.txt", tool_call_id="call_7", active=0, compacted=1),
    )

    assert len(trajectory.steps) == 2
    [action] = trajectory.steps[0].actions
    assert action.output_text == "a.txt, b.txt, c.txt"


def test_reasoning_goes_on_the_step_and_not_on_the_action() -> None:
    call = {
        "id": "call_7",
        "type": "function",
        "function": {"name": "terminal", "arguments": '{"command": "ls"}'},
    }
    trajectory = _convert(
        _message(6, "assistant", "", reasoning="I'll list the files first.", tool_calls=[call]),
        _message(7, "tool", "a.txt", tool_call_id="call_7"),
    )

    [step] = trajectory.steps
    [reasoning] = [part.reasoning for part in step.content if part.reasoning]
    assert reasoning.text == "I'll list the files first."
    assert [action.action_id for action in step.actions] == ["call_7"]


def test_reasoning_comes_before_the_text_of_its_message() -> None:
    trajectory = _convert(_message(8, "assistant", "Fixed with B.", reasoning="Check B."))

    [step] = trajectory.steps
    assert [part.type for part in step.content] == ["reasoning", "text"]


def test_message_with_only_reasoning_is_kept() -> None:
    trajectory = _convert(_message(9, "assistant", "", reasoning="B is safer than A."))

    [step] = trajectory.steps
    [part] = step.content
    assert part.reasoning is not None
    assert part.reasoning.text == "B is safer than A."


def test_token_totals_count_cache_once_and_reasoning_once() -> None:
    session = {
        **_session(_message(1, "user", "look at a.txt")),
        "input_tokens": 50,
        "cache_read_tokens": 400,
        "cache_write_tokens": 30,
        "output_tokens": 100,
        "reasoning_tokens": 40,
    }
    trajectory = consolidate_events(translate_hermes_to_atif_events(session), bundle=False)

    metrics = trajectory.trajectory.final_metrics
    assert metrics is not None
    assert metrics.total_input_tokens == 480
    assert metrics.total_cache_read_tokens == 400
    assert metrics.total_cache_write_tokens == 30
    assert metrics.total_output_tokens == 100
    assert metrics.total_reasoning_tokens == 40


def test_session_without_recorded_usage_has_no_token_totals() -> None:
    session = {
        **_session(_message(1, "user", "look at a.txt")),
        "input_tokens": 0,
        "output_tokens": 0,
    }
    [header, _] = translate_hermes_to_atif_events(session)

    assert "final_metrics" not in header["event"]["trajectory"]


@pytest.mark.parametrize(
    ("status", "stored", "cost", "cost_source"),
    [
        ("estimated", 0.40, 0.40, "estimated"),
        ("estimated", 0.0, 0.0, "estimated"),  # a free model
        ("included", 0.0, 0.0, "included"),  # covered by a subscription
        ("unknown", 0.0, None, None),
    ],
)
def test_cost_is_left_out_only_when_unknown(
    status: str, stored: float, cost: float | None, cost_source: str | None
) -> None:
    session = {
        **_session(_message(1, "user", "look at a.txt")),
        "input_tokens": 50,
        "estimated_cost_usd": stored,
        "cost_status": status,
    }
    trajectory = consolidate_events(translate_hermes_to_atif_events(session), bundle=False)

    metrics = trajectory.trajectory.final_metrics
    assert metrics is not None
    assert metrics.total_input_tokens == 50
    assert metrics.total_cost_usd == cost
    assert metrics.cost_source == cost_source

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

import io
import json
from typing import Any, BinaryIO, cast

import pytest

from atif import adapters
from atif.adapters._common.events import consolidate_events
from atif.adapters.hermes import HermesAdapter
from atif.adapters.hermes.translator import translate_hermes_to_atif_events
from atif.adapters.protocol import ConvertOptions
from atif.adapters.streams import PrefixedBinaryIO
from atif.v2.documents import TrajectoryWithSteps
from atif.v2.models import ContentPart

_LIST_FILES = {
    "id": "call_7",
    "type": "function",
    "function": {"name": "terminal", "arguments": '{"command": "ls"}'},
}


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
    trajectory = _convert(
        _message(6, "assistant", "", tool_calls=[_LIST_FILES]),
        _message(7, "tool", "a.txt", tool_call_id="call_7"),
        _message(8, "assistant", "There is one file."),
    )

    assert len(trajectory.steps) == 2
    [action] = trajectory.steps[0].actions
    assert action.action_id == "call_7"
    assert action.name == "terminal"
    assert action.arguments == {"command": "ls"}
    assert action.output_text == "a.txt"
    assert trajectory.steps[1].actions == []


def test_output_without_its_call_keeps_the_tool_name() -> None:
    trajectory = _convert(
        _message(1, "user", "list the files"),
        _message(7, "tool", "a.txt", tool_call_id="call_7", tool_name="terminal"),
    )

    [action] = trajectory.steps[-1].actions
    assert (action.name, action.output_text) == ("terminal", "a.txt")


def test_archived_output_wins_over_its_trimmed_copy() -> None:
    trajectory = _convert(
        _message(6, "assistant", "", tool_calls=[_LIST_FILES], active=1, compacted=0),
        _message(7, "tool", "[output trimmed]", tool_call_id="call_7", active=1, compacted=0),
        _message(8, "assistant", "I see three files.", active=1, compacted=0),
        _message(12, "tool", "a.txt, b.txt, c.txt", tool_call_id="call_7", active=0, compacted=1),
    )

    assert len(trajectory.steps) == 2
    [action] = trajectory.steps[0].actions
    assert action.output_text == "a.txt, b.txt, c.txt"


def _undone(row_id: int, role: str, content: str) -> dict[str, Any]:
    return _message(row_id, role, content, active=0, compacted=0)


def _texts_by_trajectory(*messages: dict[str, Any]) -> list[list[str | None]]:
    """Return each trajectory's step texts, the main conversation first."""
    document = consolidate_events(translate_hermes_to_atif_events(_session(*messages)))
    return [
        [part.text for step in trajectory.steps for part in step.content]
        for trajectory in document.trajectories
    ]


def test_undone_rows_leave_the_main_conversation() -> None:
    main, *discarded = _texts_by_trajectory(
        _message(1, "user", "look at a.txt", active=1),
        _message(2, "assistant", "I read it.", active=1),
        _undone(3, "user", "fix it with A"),
        _undone(4, "assistant", "Done with A."),
        _message(5, "user", "fix it with B instead", active=1),
        _message(6, "assistant", "Fixed with B.", active=1),
    )

    assert main == ["look at a.txt", "I read it.", "fix it with B instead", "Fixed with B."]
    assert len(discarded) == 1
    assert discarded[0][-2:] == ["fix it with A", "Done with A."]


def test_older_copy_of_a_kept_message_is_not_a_rewind() -> None:
    time = {"timestamp": 1798000100.0}
    older = {"active": 0, "compacted": 0}
    document = consolidate_events(
        translate_hermes_to_atif_events(
            _session(
                {**_message(3, "assistant", "Listing.", tool_calls=[_LIST_FILES], **older), **time},
                _message(4, "tool", "a.txt, b.txt, c.txt", tool_call_id="call_7", **older),
                {
                    **_message(20, "assistant", "Listing.", tool_calls=[_LIST_FILES], active=1),
                    **time,
                },
                _message(21, "tool", "[output trimmed]", tool_call_id="call_7", active=1),
            )
        )
    )

    [trajectory] = document.trajectories
    [step] = trajectory.steps
    [action] = step.actions
    assert action.output_text == "a.txt, b.txt, c.txt"


def test_older_copy_with_other_text_is_matched_by_its_message_uid() -> None:
    shared = {"timestamp": 1798000100.0, "message_uid": "uid-1"}

    assert _texts_by_trajectory(
        {**_undone(3, "assistant", "Listing the files."), **shared},
        {**_message(20, "assistant", "[text trimmed]", active=1), **shared},
    ) == [["[text trimmed]"]]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"message_uid": "uid-1"}, {"message_uid": "uid-2", "content": "On it."}),
        ({}, {}),
    ],
    ids=["same text, different message_uid", "different text, no message_uid"],
)
def test_messages_sharing_a_timestamp_are_all_kept(
    first: dict[str, Any], second: dict[str, Any]
) -> None:
    time = {"timestamp": 1798000100.0}
    rows = [
        {**_message(1, "assistant", "On it."), **time, **first},
        {**_message(2, "assistant", "I read a.txt."), **time, **second},
    ]

    assert _texts_by_trajectory(*rows) == [[row["content"] for row in rows]]


def test_only_the_first_row_after_a_rewind_has_a_branch() -> None:
    events = translate_hermes_to_atif_events(
        _session(
            _message(2, "assistant", "I read it.", active=1),
            _undone(3, "user", "fix it with A"),
            _message(5, "user", "fix it with B instead", active=1),
            _message(6, "assistant", "Fixed with B.", active=1),
        )
    )

    branches = {e["event"]["event_id"]: e["event"].get("branch") for e in events}
    assert {event_id: branch for event_id, branch in branches.items() if branch} == {
        "hermes-rewind-5": {"reason": "rewind", "after_event_id": "hermes-message-2"}
    }


def _outputs_by_trajectory(*messages: dict[str, Any]) -> list[list[str | None]]:
    """Return each trajectory's tool outputs, the main conversation first."""
    document = consolidate_events(translate_hermes_to_atif_events(_session(*messages)))
    return [
        [action.output_text for step in trajectory.steps for action in step.actions]
        for trajectory in document.trajectories
    ]


def test_undone_output_without_its_call_leaves_the_main_conversation() -> None:
    output = {"tool_call_id": "call_7", "tool_name": "terminal"}

    main, discarded = _outputs_by_trajectory(
        _message(1, "user", "list the files", active=1),
        {**_undone(2, "tool", "a.txt"), **output},
        _message(3, "user", "list b instead", active=1),
    )

    assert (main, discarded) == ([], ["a.txt"])


def test_kept_output_after_a_rewind_stays_in_the_main_conversation() -> None:
    output = {"tool_call_id": "call_7", "tool_name": "terminal"}
    rows = [
        _message(1, "user", "list the files", active=1),
        _undone(2, "assistant", "Which folder?"),
        _message(3, "tool", "a.txt", active=1, **output),
    ]

    assert _outputs_by_trajectory(*rows) == [["a.txt"], []]
    assert _texts_by_trajectory(*rows)[1] == ["Which folder?"]


def test_rewind_at_the_start_or_end_of_a_session() -> None:
    kept = _message(2, "user", "start over", active=1)

    assert _texts_by_trajectory(_undone(1, "user", "never mind"), kept)[0] == ["start over"]
    assert _texts_by_trajectory(kept, _undone(3, "assistant", "Sure."))[0] == ["start over"]


def test_archived_rows_stay_in_the_main_conversation() -> None:
    texts = _texts_by_trajectory(
        _message(1, "user", "look at a.txt", active=0, compacted=1),
        _message(2, "assistant", "I read it.", active=1, compacted=0),
    )

    assert texts == [["look at a.txt", "I read it."]]


_SUMMARY_END = (
    "\n\n--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
)


def test_each_summary_replaces_what_the_model_could_see() -> None:
    archived = {"active": 0, "compacted": 1}
    summary = {"_compressed_summary": 1}
    trajectory = _convert(
        _message(1, "user", "look at a.txt", **archived),
        _message(2, "assistant", "I read it.", **archived),
        _message(4, "assistant", "Read a.txt." + _SUMMARY_END, **archived, **summary),
        _message(5, "user", "fix it", **archived),
        _message(6, "assistant", "Fixed.", **archived),
        _message(7, "user", "Read and fixed a.txt." + _SUMMARY_END, active=1, **summary),
        _message(8, "user", "thanks", active=1),
    )

    ranges = [
        (step.step_id, step.source, c.boundary, c.summary, c.step_id_start, c.step_id_end)
        for step in trajectory.steps
        if (c := step.compaction)
    ]
    assert ranges == [
        (3, "system", "replace", "Read a.txt.", 1, 2),
        (6, "system", "replace", "Read and fixed a.txt.", 3, 5),
    ]
    assert len(trajectory.steps) == 7


def test_message_archived_twice_appears_once_before_its_summary() -> None:
    archived = {"active": 0, "compacted": 1}
    first = _message(1, "user", "look at a.txt", **archived)
    trajectory = _convert(
        first,
        _message(2, "assistant", "I read it.", **archived),
        {**first, "id": 3},
        {**first, "id": 4, "content": "Read a.txt." + _SUMMARY_END, "_compressed_summary": 1},
    )

    assert _source_and_text(trajectory) == [
        ("user", ["look at a.txt"]),
        ("agent", ["I read it."]),
        ("system", ["Read a.txt."]),
    ]
    compaction = trajectory.steps[2].compaction
    assert compaction is not None
    assert (compaction.step_id_start, compaction.step_id_end) == (1, 2)


def test_tool_call_stored_with_a_summary_stays_with_the_agent() -> None:
    trajectory = _convert(
        _message(1, "user", "list the files"),
        _message(
            2,
            "assistant",
            "Asked to list." + _SUMMARY_END,
            tool_calls=[_LIST_FILES],
            _compressed_summary=1,
        ),
        _message(3, "tool", "a.txt", tool_call_id="call_7"),
    )

    _, compaction, agent = trajectory.steps
    assert (compaction.source, compaction.actions) == ("system", [])
    assert (agent.source, [part.type for part in agent.content]) == ("agent", ["action"])
    assert [(a.action_id, a.output_text) for a in agent.actions] == [("call_7", "a.txt")]


@pytest.mark.parametrize(
    "stored",
    [
        "[PRIOR CONTEXT — for reference only; not a new message]\nfix it\n\n"
        "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\n\nRead a.txt." + _SUMMARY_END,
        "Read a.txt." + _SUMMARY_END + "\n\nfix it",
    ],
    ids=["message before the summary", "message after the summary"],
)
def test_message_text_stored_with_a_summary_keeps_its_own_step(stored: str) -> None:
    trajectory = _convert(_message(5, "user", stored, _compressed_summary=1))

    assert _source_and_text(trajectory) == [("system", ["Read a.txt."]), ("user", ["fix it"])]


_IMAGE_URI = "data:image/jpeg;base64,AAAA"
_IMAGE = {"type": "image_url", "image_url": {"url": _IMAGE_URI}}


def _parts(content: list[ContentPart]) -> list[Any]:
    """Return the text, image address or data of each part, in order."""
    return [part.text or (part.source and part.source.uri) or part.data for part in content]


def test_message_with_an_image_keeps_its_parts_in_order() -> None:
    audio = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}
    parts = [{"type": "text", "text": "look at this"}, _IMAGE, audio]

    [step] = _convert({**_message(1, "user", ""), "content": parts}).steps

    assert [part.type for part in step.content] == ["text", "image", "data"]
    assert _parts(step.content) == ["look at this", _IMAGE_URI, audio]
    assert step.content[1].source is not None
    assert step.content[1].source.media_type == "image/jpeg"


def test_tool_output_with_an_image_keeps_it() -> None:
    parts = [{"type": "text", "text": "Took a screenshot."}, _IMAGE]
    trajectory = _convert(
        _message(6, "assistant", "", tool_calls=[_LIST_FILES]),
        {**_message(7, "tool", "", tool_call_id="call_7"), "content": parts},
    )

    [action] = trajectory.steps[0].actions
    assert _parts(action.output or []) == ["Took a screenshot.", _IMAGE_URI]


def test_copy_with_the_image_wins_over_the_copy_without_it() -> None:
    parts = [{"type": "text", "text": "look at this"}, _IMAGE]
    uid = {"message_uid": "uid-1"}
    trajectory = _convert(
        _message(1, "user", "look at this\n[screenshot]", active=0, compacted=1, **uid),
        {**_message(9, "user", "", active=1, **uid), "content": parts},
    )

    [step] = trajectory.steps
    assert _parts(step.content) == ["look at this", _IMAGE_URI]


@pytest.mark.parametrize(
    "stored",
    [
        [
            {"type": "text", "text": "[PRIOR CONTEXT — for reference only; not a new message]\n"},
            {"type": "text", "text": "fix it"},
            _IMAGE,
            {
                "type": "text",
                "text": "\n\n[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\n\nRead a.txt.",
            },
        ],
        [
            {"type": "text", "text": "Read a.txt." + _SUMMARY_END + "\n\n"},
            {"type": "text", "text": "fix it"},
            _IMAGE,
        ],
    ],
    ids=["message before the summary", "message after the summary"],
)
def test_image_stored_with_a_summary_stays_with_its_own_message(
    stored: list[dict[str, Any]],
) -> None:
    summary, own = _convert(
        {**_message(5, "user", "", _compressed_summary=1), "content": stored}
    ).steps

    assert (summary.source, _parts(summary.content)) == ("system", ["Read a.txt."])
    assert (own.source, _parts(own.content)) == ("user", ["fix it", _IMAGE_URI])


def test_reasoning_goes_on_the_step_and_not_on_the_action() -> None:
    trajectory = _convert(
        _message(
            6, "assistant", "", reasoning="I'll list the files first.", tool_calls=[_LIST_FILES]
        ),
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


@pytest.mark.parametrize(
    ("normalize", "expected"),
    [
        (True, ["ls", None]),
        (False, [None, None]),
    ],
)
def test_known_tools_get_a_canonical_action_unless_turned_off(
    normalize: bool, expected: list[str | None]
) -> None:
    calls = [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
        for call_id, name, arguments in [
            ("call_7", "terminal", '{"command": "ls"}'),
            ("call_8", "clarify", '{"question": "Which folder?"}'),
        ]
    ]
    export = json.dumps(_session(_message(1, "assistant", "", tool_calls=calls)))

    document = adapters.load_bytes(
        export, from_format="hermes", options=ConvertOptions(normalize=normalize)
    )

    canonical = [action.canonical for action in document.trajectories[0].steps[0].actions]
    commands = [c.shell_command.command if c and c.shell_command else None for c in canonical]
    assert commands == expected
    assert canonical[1] is None


def test_each_line_of_an_export_becomes_its_own_trajectory() -> None:
    export = "\n".join(
        json.dumps({**_session(_message(1, "user", text)), "id": session_id})
        for session_id, text in [("first", "hello"), ("second", "goodbye")]
    )

    document = adapters.load_bytes(export, from_format="hermes")

    assert [(t.trajectory_id, t.steps[0].content[0].text) for t in document.trajectories] == [
        ("first", "hello"),
        ("second", "goodbye"),
    ]


def test_fallback_model_and_version_reach_every_session_without_its_own() -> None:
    export = "\n".join(
        json.dumps({**_session(_message(1, "user", "hello")), "id": session_id, "model": model})
        for session_id, model in [("first", None), ("second", None), ("third", "recorded-model")]
    )

    document = adapters.load_bytes(
        export,
        from_format="hermes",
        options=ConvertOptions(model="fallback-model", agent_version="9.9"),
    )

    agents = [bundle.trajectory.agent for bundle in document.trajectories]
    assert [(agent.model and agent.model.name, agent.version) for agent in agents] == [
        ("fallback-model", "9.9"),
        ("fallback-model", "9.9"),
        ("recorded-model", "9.9"),
    ]


@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        (
            {"model": "openai/gpt-5.5", "billing_provider": "nous"},
            {"name": "openai/gpt-5.5", "provider": "nous"},
        ),
        ({"model": "openai/gpt-5.5", "billing_provider": None}, {"name": "openai/gpt-5.5"}),
        ({"model": None}, None),
    ],
)
def test_session_model_goes_on_the_agent(
    columns: dict[str, Any], expected: dict[str, str] | None
) -> None:
    header, *_ = translate_hermes_to_atif_events({**_session(_message(1, "user", "hi")), **columns})

    assert header["event"]["trajectory"]["agent"].get("model") == expected


@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        (
            {"cwd": "/work/app/src", "git_repo_root": "/work/app", "git_branch": "fix-a"},
            [
                {
                    "cwd": "/work/app/src",
                    "vcs": {"system": "git", "root_dir": "/work/app", "branch": "fix-a"},
                }
            ],
        ),
        ({"cwd": "/work/notes", "git_repo_root": None, "git_branch": ""}, [{"cwd": "/work/notes"}]),
        ({"cwd": None}, None),
    ],
    ids=["folder in a git repository", "folder only", "no folder saved"],
)
def test_working_folder_and_git_details_go_on_the_environment(
    columns: dict[str, Any], expected: list[dict[str, Any]] | None
) -> None:
    session = {**_session(_message(1, "user", "hi")), **columns}
    header, *_ = translate_hermes_to_atif_events(session)

    assert header["event"]["trajectory"].get("environments") == expected
    consolidate_events(translate_hermes_to_atif_events(session), bundle=False)


def _delegation(row_id: int, call_id: str) -> list[dict[str, Any]]:
    """Return a made-up ``delegate_task`` call and its output, which names subagent ``sa-1``."""
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "delegate_task", "arguments": "{}"},
    }
    output = json.dumps({"status": "dispatched", "subagent_ids": ["sa-1"]})
    return [
        _message(row_id, "assistant", "", tool_calls=[call]),
        _message(row_id + 1, "tool", output, tool_call_id=call_id, tool_name="delegate_task"),
    ]


@pytest.mark.parametrize(
    ("saved_id", "expected_call"),
    [({"_subagent_id": "sa-1"}, "call_5"), ({}, None)],
    ids=["subagent ID saved", "no subagent ID saved"],
)
def test_subagent_links_to_its_parent_and_the_call_that_started_it(
    saved_id: dict[str, str], expected_call: str | None
) -> None:
    child = {
        **_session(_message(1, "user", "count the files")),
        "id": "child",
        "parent_session_id": "parent",
        "model_config": json.dumps({"_delegate_from": "parent", **saved_id}),
    }
    parent = {
        **_session(
            _message(4, "user", "ask a helper"),
            *_delegation(5, "call_5"),
            *_delegation(8, "call_8"),
        ),
        "id": "parent",
    }

    document = adapters.load_bytes(
        "\n".join(json.dumps(session) for session in (child, parent)), from_format="hermes"
    )

    links = {
        t.trajectory_id: (
            t.trajectory.parent_trajectory_id,
            t.trajectory.parent_reason,
            t.trajectory.parent_action_id,
        )
        for t in document.trajectories
    }
    assert links == {
        "child": ("parent", "subagent", expected_call),
        "parent": (None, None, None),
    }


def test_a_file_is_converted_one_session_at_a_time() -> None:
    first, second = (
        json.dumps({**_session(_message(1, "user", "hello")), "id": session_id}).encode() + b"\n"
        for session_id in ("first", "second")
    )
    file = io.BytesIO(b"earlier bytes" + first + second)
    file.seek(len(b"earlier bytes"))

    events = HermesAdapter().iter_events(file)
    next(events)

    assert file.readline() == second


def test_a_pipe_gives_the_same_events_as_a_file() -> None:
    child = {
        **_session(_message(1, "user", "count the files")),
        "id": "child",
        "parent_session_id": "parent",
        "model_config": json.dumps({"_delegate_from": "parent", "_subagent_id": "sa-1"}),
    }
    parent = {**_session(*_delegation(5, "call_5")), "id": "parent"}
    export = "\n".join(json.dumps(session) for session in (child, parent)).encode()
    adapter = HermesAdapter()

    from_file = list(adapter.iter_events(io.BytesIO(export)))
    # This stream cannot go back to its start, like a pipe.
    from_pipe = list(adapter.iter_events(cast(BinaryIO, PrefixedBinaryIO(b"", io.BytesIO(export)))))

    assert from_file[0]["event"]["trajectory"]["parent_action_id"] == "call_5"
    assert from_pipe == from_file

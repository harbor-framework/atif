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

"""Unit and integration tests for the mini-swe-agent adapter."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import adapters
from atif.adapters.mini_swe_agent import MiniSweAgentAdapter
from atif.adapters.mini_swe_agent.parser import (
    derive_session_id,
    is_supported_format,
    looks_like_mini_swe_agent,
)
from atif.adapters.mini_swe_agent.translator import (
    translate_mini_swe_agent,
    translate_mini_swe_agent_to_atif_events,
)
from atif.errors import UnsupportedFormatError
from atif.v2 import AtifTrajectoriesDocument, TrajectoryWithSteps

from ._compat import validate_events_strict, validate_trajectories_document_strict

FIXTURES = Path(__file__).parent / "fixtures"
T0 = 1793361600.0  # 2026-10-30T12:00:00Z


def _doc(messages: list[dict[str, Any]], **info: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_stats": {"instance_cost": 0.0, "api_calls": 0},
        "config": {
            "model": {"model_name": "openai/gpt-test", "model_kwargs": {}},
            "environment": {"cwd": "/work"},
        },
        "mini_version": "3.1.0",
    }
    base.update(info)
    prefix = [{"role": "system", "content": "Be useful."}, {"role": "user", "content": "Do it."}]
    return {"info": base, "messages": prefix + messages, "trajectory_format": "mini-swe-agent-1.1"}


def _call(call_id: str, command: str) -> dict[str, Any]:
    arguments = json.dumps({"command": command})
    return {"id": call_id, "type": "function", "function": {"name": "bash", "arguments": arguments}}


def _assistant(
    calls: list[dict[str, Any]],
    *,
    at: float,
    content: str = "",
    finish: str = "tool_calls",
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    response = {
        "id": f"gen-{at}",
        "model": "openai/gpt-test-2026",
        "choices": [{"finish_reason": finish, "index": 0}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": calls or None,
        "extra": {"response": response, "timestamp": T0 + at, **extra},
    }


def _tool(
    call_id: str, *, at: float, returncode: int = 0, output: str = "", exception: str = ""
) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps({"returncode": returncode, "output": output}),
        "extra": {
            "raw_output": output,
            "returncode": returncode,
            "timestamp": T0 + at,
            "exception_info": exception,
        },
    }


def _exit(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "role": "exit",
        "content": extra.get("exception_str", ""),
        "extra": {"exit_status": status, "submission": "", **extra},
    }


def _load(doc: dict[str, Any], **kwargs: Any) -> TrajectoryWithSteps:
    events = translate_mini_swe_agent_to_atif_events(doc, session_id="s1", **kwargs)
    validate_events_strict(events)
    bundle = translate_mini_swe_agent(doc, session_id="s1", **kwargs)
    assert isinstance(bundle, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(bundle)
    return bundle.trajectories[0]


def test_detection_and_exclusions() -> None:
    doc = _doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2)])
    pretty = json.dumps(doc, indent=2)
    assert looks_like_mini_swe_agent(pretty) is True
    assert looks_like_mini_swe_agent(("\ufeff" + json.dumps(doc) + "\n").encode()) is True
    # A prefix of a document larger than the detection window still has the version marker.
    assert looks_like_mini_swe_agent(pretty[: pretty.index('"messages"')]) is True
    assert adapters.detect_adapter_bytes(pretty) == "mini-swe-agent"

    # A document that does not declare the format is not claimed, so only one adapter
    # matches it.
    undeclared = json.dumps({k: v for k, v in doc.items() if k != "trajectory_format"})
    assert looks_like_mini_swe_agent(undeclared) is False
    assert adapters.detect_adapter_bytes(undeclared) == "codex"

    # A plain OpenAI chat transcript stays with the Codex adapter.
    chat = json.dumps({"model": "gpt-test", "messages": doc["messages"]})
    assert looks_like_mini_swe_agent(chat) is False
    assert adapters.detect_adapter_bytes(chat) == "codex"

    # ATIF documents made from a mini-swe-agent run are never claimed again.
    events = translate_mini_swe_agent_to_atif_events(doc, session_id="s1")
    atif_events = "\n".join(json.dumps(ev) for ev in events) + "\n"
    assert '"mini_version"' not in atif_events
    assert looks_like_mini_swe_agent(atif_events) is False
    assert looks_like_mini_swe_agent('{"type":"meta","meta":{"mini_version":"3.1.0"}}\n{') is False

    for raw in ("", "not json\n", "[]", '{"messages": []}', '{"info": {"mini_version": 3}}'):
        assert looks_like_mini_swe_agent(raw) is False


def test_format_1_log_is_detected_and_refused() -> None:
    """A mini-swe-agent 1.x log keeps each command in the text; a conversion would lose it."""
    doc = {
        "info": {"mini_version": "1.17.2", "exit_status": "Submitted"},
        "messages": [
            {"role": "system", "content": "Be useful."},
            {"role": "user", "content": "Do it."},
            {"role": "assistant", "content": "THOUGHT: list.\n\n```bash\nls\n```"},
            {"role": "user", "content": "<returncode>0</returncode>\n<output>\na.py\n</output>"},
        ],
        "trajectory_format": "mini-swe-agent-1",
    }
    raw = json.dumps(doc, indent=2).encode()
    assert adapters.detect_adapter_bytes(raw) == "mini-swe-agent"
    with pytest.raises(UnsupportedFormatError, match="format 'mini-swe-agent-1' is not supported"):
        translate_mini_swe_agent_to_atif_events(raw)
    with pytest.raises(UnsupportedFormatError, match="mini-swe-agent 2.0 and later"):
        adapters.convert_stream(io.BytesIO(raw), io.BytesIO(), from_format="mini-swe-agent")
    assert MiniSweAgentAdapter.supported_versions == ">=2.0"


@pytest.mark.parametrize(
    ("name", "supported"),
    [
        ("mini-swe-agent-1.1", True),
        ("mini-swe-agent-1.2", True),
        ("mini-swe-agent-1", False),
        ("mini-swe-agent-1.0", False),
        ("mini-swe-agent-2", False),
        ("mini-swe-agent", False),
        (None, False),
    ],
)
def test_supported_trajectory_formats(name: str | None, supported: bool) -> None:
    assert is_supported_format(name) is supported


def test_other_adapter_fixtures_are_not_claimed() -> None:
    for path in sorted(FIXTURES.glob("*/*.jsonl")):
        expected = path.parent.name == "mini_swe_agent" and ".expected." not in path.name
        assert looks_like_mini_swe_agent(path.read_bytes()) is expected, path


def test_tool_call_form_pairs_results_times_and_metrics() -> None:
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 30},
        "completion_tokens_details": {"reasoning_tokens": 8},
    }
    turn = _assistant(
        [_call("c1", "pytest -q"), _call("c2", "ls")], at=1, content="Run.", usage=usage, cost=0.25
    )
    doc = _doc(
        [
            turn,
            # Results arrive in a different order than the calls.
            _tool("c2", at=2, output="a.py\n"),
            _tool("c1", at=5, returncode=1, output="1 failed\n"),
            _exit("Submitted"),
        ],
        exit_status="Submitted",
    )
    traj = _load(doc)
    assert traj.trajectory.status == "completed"
    assert traj.trajectory.agent.version == "3.1.0"
    assert traj.trajectory.agent.model is not None
    assert traj.trajectory.agent.model.name == "openai/gpt-test"
    assert [s.source for s in traj.steps] == ["system", "user", "agent"]

    step = traj.steps[2]
    assert step.model is not None and step.model.name == "openai/gpt-test-2026"
    assert step.stop_reason == "tools"
    assert [p.type for p in step.content] == ["text", "action", "action"]
    assert step.metrics is not None
    assert step.metrics.input_tokens == 100
    assert step.metrics.cache_read_tokens == 60
    assert step.metrics.cache_write_tokens == 30
    assert step.metrics.output_tokens == 20
    assert step.metrics.reasoning_tokens == 8
    assert step.metrics.cost_usd == 0.25
    assert step.metrics.response_id == "gen-1"

    failed, listed = step.actions
    assert (failed.action_id, listed.action_id) == ("c1", "c2")
    assert failed.start_time == listed.start_time == "2026-10-30T12:00:01Z"
    assert failed.end_time == "2026-10-30T12:00:05Z"
    assert listed.end_time == "2026-10-30T12:00:02Z"
    assert failed.errored is True
    assert failed.error is not None
    assert (failed.error.code, failed.error.message) == ("tool_error", "1 failed")
    assert listed.errored is False
    assert failed.canonical is not None and failed.canonical.shell_command is not None
    assert failed.canonical.shell_command.exit_code == 1
    assert failed.canonical.shell_command.cwd == "/work"
    assert listed.output[0].text == '{"returncode": 0, "output": "a.py\\n"}'


def test_cached_count_above_input_count_keeps_inclusive_invariant() -> None:
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 4,
        "cache_read_input_tokens": 50,
        "completion_tokens_details": {"reasoning_tokens": 9},
    }
    traj = _load(_doc([_assistant([], at=1, content="Done.", finish="stop", usage=usage)]))
    metrics = traj.steps[2].metrics
    assert metrics is not None
    assert (metrics.input_tokens, metrics.cache_read_tokens) == (50, 50)
    assert (metrics.output_tokens, metrics.reasoning_tokens) == (9, 9)


def test_text_form_pairs_results_by_position() -> None:
    def _text_turn(at: float, command: str) -> dict[str, Any]:
        text = f"THOUGHT: go.\n\n```mswea_bash_command\n{command}\n```"
        turn = _assistant([], at=at, content=text, finish="stop")
        turn["extra"]["actions"] = [{"command": command}]
        return turn

    observation = {
        "role": "user",
        "content": "<returncode>0</returncode>\n<output>\nhi\n</output>",
        "extra": {"raw_output": "hi\n", "returncode": 0, "timestamp": T0 + 2, "exception_info": ""},
    }
    submit = _text_turn(3, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT")
    doc = _doc([_text_turn(1, "echo hi"), observation, submit, _exit("Submitted")])
    traj = _load(doc)
    assert [s.source for s in traj.steps] == ["system", "user", "agent", "agent"]
    first = traj.steps[2].actions[0]
    assert first.action_id == "msa-call-2-1"
    assert (first.name, first.arguments) == ("bash", {"command": "echo hi"})
    assert first.output[0].text == "<returncode>0</returncode>\n<output>\nhi\n</output>"
    assert first.end_time == "2026-10-30T12:00:02Z"
    # A parsed command makes the turn a tool turn although the provider said "stop".
    assert traj.steps[2].stop_reason == "tools"
    # The text form records no result for the submit command.
    last = traj.steps[3].actions[0]
    assert last.action_id == "msa-call-4-1" and last.output == [] and last.end_time is None
    assert traj.trajectory.status == "completed"

    # A result belongs to the latest turn: a command that never ran does not take it.
    rejection = {
        "role": "user",
        "content": "Commands not executed. The user rejected your commands.",
        "extra": {"interrupt_type": "UserRejection"},
    }
    traj = _load(
        _doc([_text_turn(1, "rm -rf build"), rejection, _text_turn(1.5, "ls"), observation])
    )
    never_ran, ran = traj.steps[2].actions[0], traj.steps[4].actions[0]
    assert never_ran.arguments == {"command": "rm -rf build"} and never_ran.output == []
    assert ran.arguments == {"command": "ls"}
    assert ran.output[0].text == "<returncode>0</returncode>\n<output>\nhi\n</output>"


def test_responses_form_keeps_output_order_reasoning_and_status() -> None:
    def _response(at: float, call_id: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": f"resp-{call_id}",
            "object": "response",
            "model": "openai/gpt-test",
            "status": "completed",
            "output": [
                {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Plan the command."}],
                    "encrypted_content": "enc-1",
                },
                {"type": "function_call", "call_id": call_id, "name": "bash", "arguments": "{}"},
                {"type": "message", "content": [{"type": "output_text", "text": "Running."}]},
            ],
            "usage": {
                "input_tokens": 30,
                "output_tokens": 12,
                "input_tokens_details": {"cached_tokens": 10},
                "output_tokens_details": {"reasoning_tokens": 4},
            },
            "extra": {"actions": [], "cost": 0.5, "timestamp": T0 + at},
            **fields,
        }

    result = {
        "type": "function_call_output",
        "call_id": "c1",
        "output": '{"returncode": 0, "output": "ok"}',
        "extra": {"raw_output": "ok", "returncode": 0, "timestamp": T0 + 2, "exception_info": ""},
    }
    cut_off = _response(
        3, "c2", status="incomplete", incomplete_details={"reason": "max_output_tokens"}
    )
    traj = _load(_doc([_response(1, "c1"), result, cut_off]))
    step = traj.steps[2]
    assert [p.type for p in step.content] == ["reasoning", "action", "text"]
    reasoning = step.content[0].reasoning
    assert reasoning is not None
    assert (reasoning.text, reasoning.summarized, reasoning.signature) == (
        "Plan the command.",
        True,
        "enc-1",
    )
    assert step.actions[0].action_id == "c1"
    assert step.actions[0].output[0].text == '{"returncode": 0, "output": "ok"}'
    assert step.metrics is not None
    assert (step.metrics.input_tokens, step.metrics.cache_read_tokens) == (30, 10)
    assert (step.metrics.output_tokens, step.metrics.reasoning_tokens) == (12, 4)
    assert step.metrics.response_id == "resp-c1"
    assert step.model is None  # same as the configured model
    assert step.stop_reason == "tools"
    assert traj.steps[3].stop_reason == "max_tokens"

    # Full reasoning text wins over the summary and is not marked as summarized.
    full = _response(1, "c1")
    full["output"][0]["content"] = [{"type": "reasoning_text", "text": "List, then read."}]
    reasoning = _load(_doc([full])).steps[2].content[0].reasoning
    assert reasoning is not None
    assert (reasoning.text, reasoning.summarized) == ("List, then read.", None)


def test_responses_form_format_error_keeps_the_rejected_turn() -> None:
    rejected = {
        "id": "resp-bad",
        "object": "response",
        "status": "completed",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Done."}]},
            {"type": "function_call", "call_id": "c9", "name": "python", "arguments": "{}"},
        ],
        "usage": {"input_tokens": 40, "output_tokens": 6},
    }
    error = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "Unknown tool 'python'."}],
        "extra": {"interrupt_type": "FormatError", "cost": 0.125, "response": rejected},
    }
    traj = _load(_doc([error]))
    turn = traj.steps[2]
    assert [p.type for p in turn.content] == ["text", "action"]
    assert turn.stop_reason == "errored"
    assert turn.metrics is not None
    assert (turn.metrics.input_tokens, turn.metrics.cost_usd) == (40, 0.125)
    assert (turn.actions[0].name, turn.actions[0].errored) == ("python", True)
    assert traj.steps[3].source == "system"
    assert traj.steps[3].content[0].text == "Unknown tool 'python'."


@pytest.mark.parametrize(
    ("finish", "expected"),
    [("length", "max_tokens"), ("content_filter", "refused"), ("tool_calls", "tools")],
)
def test_explicit_stop_reason_is_not_masked_by_tool_calls(finish: str, expected: str) -> None:
    doc = _doc([_assistant([_call("c1", "ls")], at=1, finish=finish), _tool("c1", at=2)])
    assert _load(doc).steps[2].stop_reason == expected


def test_format_error_keeps_the_rejected_turn_and_its_cost() -> None:
    rejected = {
        "id": "gen-bad",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "All done.",
                    "tool_calls": [_call("c9", "rm -rf build")],
                },
            }
        ],
        "usage": {"prompt_tokens": 40, "completion_tokens": 6},
    }
    error = {
        "role": "user",
        "content": "Unknown tool 'python'.",
        "extra": {"interrupt_type": "FormatError", "cost": 0.125, "response": rejected},
    }
    text_error = {
        "role": "user",
        "content": "Expected exactly 1 action, found 0.",
        "extra": {"interrupt_type": "FormatError", "model_response": "No command here."},
    }
    unreadable = {
        "role": "user",
        "content": "Format error.",
        "extra": {
            "interrupt_type": "FormatError",
            "cost": 0.5,
            "response": "<ModelResponse object>",
        },
    }
    traj = _load(_doc([error, text_error, unreadable, _exit("RepeatedFormatError")]))
    assert [s.source for s in traj.steps] == [
        "system",
        "user",
        "agent",
        "system",
        "agent",
        "system",
        "agent",
        "system",
    ]
    # mini-swe-agent saves the text form of a response that it cannot serialize. The turn
    # and its cost are kept.
    saved_as_text = traj.steps[6]
    assert saved_as_text.content[0].text == "<ModelResponse object>"
    assert saved_as_text.metrics is not None and saved_as_text.metrics.cost_usd == 0.5
    turn = traj.steps[2]
    assert turn.stop_reason == "errored"
    assert turn.error is not None
    assert (turn.error.code, turn.error.message) == ("format_error", "Unknown tool 'python'.")
    assert turn.content[0].text == "All done."
    assert turn.metrics is not None
    assert (turn.metrics.input_tokens, turn.metrics.cost_usd) == (40, 0.125)
    # The call was never run: it is closed in the same step and waits for no result.
    action = turn.actions[0]
    assert action.errored is True and action.end_time == action.start_time
    assert action.error is not None and action.error.code == "format_error"
    assert traj.steps[3].content[0].text == "Unknown tool 'python'."
    assert traj.steps[4].content[0].text == "No command here."
    assert traj.trajectory.status == "failed"
    assert traj.trajectory.error is not None
    assert traj.trajectory.error.code == "RepeatedFormatError"


def test_format_error_reads_model_response_when_the_response_has_no_message() -> None:
    error = {
        "role": "user",
        "content": "Expected exactly 1 action, found 0.",
        "extra": {
            "interrupt_type": "FormatError",
            "cost": 0.25,
            "response": {"id": "gen-empty", "usage": {"prompt_tokens": 30, "completion_tokens": 4}},
            "model_response": "No command here.",
        },
    }
    turn = _load(_doc([error])).steps[2]
    assert (turn.source, turn.stop_reason) == ("agent", "errored")
    assert turn.content[0].text == "No command here."
    assert turn.metrics is not None
    assert (turn.metrics.input_tokens, turn.metrics.cost_usd) == (30, 0.25)


def test_refusal_text_is_kept_and_sets_the_stop_reason() -> None:
    refused = {
        "id": "gen-refused",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": None, "refusal": "I cannot help."},
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 4},
    }
    error = {
        "role": "user",
        "content": "No tool calls found in the response.",
        "extra": {"interrupt_type": "FormatError", "response": refused},
    }
    turn = _load(_doc([error])).steps[2]
    assert turn.content[0].text == "I cannot help."
    assert turn.stop_reason == "refused"
    assert turn.error is not None and turn.error.code == "format_error"

    # The Responses API carries a refusal as a content part of a message item.
    response = {
        "object": "response",
        "id": "resp-refused",
        "output": [
            {"type": "message", "content": [{"type": "refusal", "refusal": "I cannot help."}]}
        ],
        "extra": {"timestamp": T0 + 1},
    }
    turn = _load(_doc([response])).steps[2]
    assert (turn.content[0].text, turn.stop_reason) == ("I cannot help.", "refused")

    # A turn whose calls ran did not stop on a refusal.
    mixed = _assistant([_call("c1", "ls")], at=1)
    mixed["refusal"] = "I should not."
    turn = _load(_doc([mixed, _tool("c1", at=2)])).steps[2]
    assert (turn.stop_reason, turn.content[0].text) == ("tools", "I should not.")


def test_compaction_step_carries_range_summary_and_metrics() -> None:
    summary_call = {
        "role": "assistant",
        "content": " Tests pass. ",
        "extra": {
            "response": {"id": "gen-sum", "usage": {"prompt_tokens": 900, "completion_tokens": 7}},
            "cost": 0.5,
            "timestamp": T0 + 9,
        },
    }
    compaction = {
        "role": "user",
        "content": "[Context compaction] <summary>Tests pass.</summary>",
        "extra": {
            "compaction": {
                "replaced_messages": [2, 4],
                "request": {"role": "user", "content": "Summarize."},
                "response": summary_call,
            }
        },
    }
    doc = _doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2), compaction])
    events = translate_mini_swe_agent_to_atif_events(doc, session_id="s1")
    step_event = events[-1]["event"]
    assert step_event["timestamp"] == "2026-10-30T12:00:09Z"
    assert step_event["step"]["compaction"] == {
        "trigger": "limit",
        "boundary": "replace",
        "summary": "Tests pass.",
        "event_id_start": "msa-a-4",
        "event_id_end": "msa-tr-5",
    }
    step = _load(doc).steps[3]
    assert step.source == "system"
    assert step.compaction is not None
    assert (step.compaction.step_id_start, step.compaction.step_id_end) == (3, 3)
    assert step.metrics is not None
    assert (step.metrics.input_tokens, step.metrics.cost_usd) == (900, 0.5)

    # A corrupt range is cut to the messages before the compaction message, not walked.
    compaction["extra"]["compaction"]["replaced_messages"] = [-7, 10**6]
    events = translate_mini_swe_agent_to_atif_events(doc, session_id="s1")
    clamped = events[-1]["event"]["step"]["compaction"]
    assert (clamped["event_id_start"], clamped["event_id_end"]) == ("msa-s-2", "msa-tr-5")


@pytest.mark.parametrize(
    ("exit_status", "status", "error_code"),
    [
        ("Submitted", "completed", None),
        ("ContextWindowExceededError", "context_limit", None),
        ("TimeExceeded", "failed", "TimeExceeded"),
        ("AuthenticationError", "failed", "AuthenticationError"),
    ],
)
def test_exit_status_sets_trajectory_status(
    exit_status: str, status: str, error_code: str | None
) -> None:
    exit_message = _exit(exit_status, exception_str="no credentials", traceback="File x.py")
    traj = _load(_doc([exit_message], exit_status=exit_status))
    assert traj.trajectory.status == status
    if error_code is None:
        assert traj.trajectory.error is None
    else:
        assert traj.trajectory.error is not None
        assert traj.trajectory.error.code == error_code
        assert traj.trajectory.error.message == "no credentials"
    events = translate_mini_swe_agent_to_atif_events(_doc([exit_message]), session_id="s1")
    assert "File x.py" not in json.dumps(events)


def test_limits_exceeded_is_max_steps_only_at_the_step_limit() -> None:
    def _trajectory(step_limit: int, api_calls: int) -> Any:
        doc = _doc(
            [_exit("LimitsExceeded")],
            exit_status="LimitsExceeded",
            model_stats={"instance_cost": 3.0, "api_calls": api_calls},
        )
        doc["info"]["config"]["agent"] = {"step_limit": step_limit, "cost_limit": 3.0}
        return _load(doc).trajectory

    at_step_limit = _trajectory(5, 5)
    assert at_step_limit.status == "max_steps" and at_step_limit.error is None
    # Without a step limit, the cost limit ended the run. No status names a cost limit.
    at_cost_limit = _trajectory(0, 5)
    assert at_cost_limit.status == "failed"
    assert at_cost_limit.error is not None and at_cost_limit.error.code == "LimitsExceeded"
    assert _trajectory(9, 5).status == "failed"


def test_log_without_exit_status_stays_running() -> None:
    # mini-swe-agent saves after every step. A non-zero exit code is a normal observation.
    turn = _assistant([_call("c1", "grep -q x f")], at=1)
    unfinished = _load(_doc([turn, _tool("c1", at=2, returncode=1, output="")]))
    assert unfinished.trajectory.status == "running"
    assert unfinished.trajectory.error is None
    assert unfinished.steps[2].actions[0].errored is True

    # ``info.exit_status`` is used when the ``exit`` message is missing.
    assert _load(_doc([turn], exit_status="Submitted")).trajectory.status == "completed"


def test_unexecuted_placeholder_and_raised_command() -> None:
    timeout = _tool("c1", at=2, returncode=-1, exception="Command 'sleep 9' timed out")
    timeout["extra"]["exception_type"] = "TimeoutExpired"
    doc = _doc(
        [
            _assistant([_call("c1", "sleep 9"), _call("c2", "echo SUBMIT")], at=1),
            timeout,
            _tool("c2", at=2, returncode=-1, exception="action was not executed"),
            _exit("Submitted"),
        ]
    )
    raised, skipped = _load(doc).steps[2].actions
    assert raised.errored is True
    assert raised.error is not None
    assert (raised.error.code, raised.error.message) == (
        "TimeoutExpired",
        "Command 'sleep 9' timed out",
    )
    # -1 is a placeholder in both cases, never a process exit code.
    assert raised.canonical is not None and raised.canonical.shell_command is not None
    assert raised.canonical.shell_command.exit_code is None
    assert skipped.errored is None and skipped.error is None
    assert skipped.canonical is not None and skipped.canonical.shell_command is not None
    assert skipped.canonical.shell_command.exit_code is None
    assert skipped.output and skipped.end_time == "2026-10-30T12:00:02Z"

    # A return code beyond 32 bits marks a failure and is not copied as an exit code.
    huge = _tool("c1", at=2, returncode=2**31, output="boom")
    action = _load(_doc([_assistant([_call("c1", "sleep 9")], at=1), huge])).steps[2].actions[0]
    assert action.errored is True
    assert action.canonical is not None and action.canonical.shell_command is not None
    assert action.canonical.shell_command.exit_code is None

    padded = _tool("c1", at=2, returncode=-1, exception="  Command 'sleep 9' timed out\n")
    doc = _doc([_assistant([_call("c1", "sleep 9")], at=1), padded])
    error = _load(doc).steps[2].actions[0].error
    assert error is not None and error.message == "Command 'sleep 9' timed out"


def test_exit_event_takes_the_time_of_the_exit_message() -> None:
    turn = [_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2)]
    timed = _exit("Submitted")
    timed["extra"]["timestamp"] = T0 + 7
    events = translate_mini_swe_agent_to_atif_events(_doc([*turn, timed]), session_id="s1")
    assert events[-1]["event"]["timestamp"] == "2026-10-30T12:00:07Z"
    # An exit message without a time keeps the time of the last message.
    events = translate_mini_swe_agent_to_atif_events(
        _doc([*turn, _exit("Submitted")]), session_id="s1"
    )
    assert events[-1]["event"]["timestamp"] == "2026-10-30T12:00:02Z"


def test_orphan_result_and_reused_call_ids() -> None:
    doc = _doc(
        [
            _assistant([_call("c1", "ls")], at=1),
            _tool("c1", at=2, output="first"),
            _assistant([_call("c1", "pwd")], at=3),
            _tool("c1", at=4, output="second"),
            _tool("lost", at=5, output="late"),
        ]
    )
    traj = _load(doc)
    first, second = traj.steps[2].actions[0], traj.steps[3].actions[0]
    assert (first.action_id, first.output[0].text) == ("c1", '{"returncode": 0, "output": "first"}')
    assert second.action_id == "c1#4-1"
    assert second.arguments == {"command": "pwd"}
    assert second.output[0].text == '{"returncode": 0, "output": "second"}'
    orphan = traj.steps[4].actions[0]
    assert (orphan.action_id, orphan.name) == ("lost", "bash")
    assert orphan.output[0].text == '{"returncode": 0, "output": "late"}'

    # A text-form result with no command before it is kept as well.
    stray = {"role": "user", "content": "out", "extra": {"raw_output": "out", "returncode": 0}}
    lone = _load(_doc([stray])).steps[2].actions[0]
    assert (lone.action_id, lone.name, lone.output[0].text) == ("msa-orphan-2", "bash", "out")


def test_reused_call_id_pairs_with_the_latest_turn() -> None:
    # The first turn's call gets no result, and the next turn reuses its ID.
    doc = _doc(
        [
            _assistant([_call("c1", "ls")], at=1),
            _assistant([_call("c1", "pwd")], at=2),
            _tool("c1", at=3, output="second"),
        ]
    )
    traj = _load(doc)
    unanswered, answered = traj.steps[2].actions[0], traj.steps[3].actions[0]
    assert unanswered.action_id == "c1" and not unanswered.output
    assert (answered.action_id, answered.arguments) == ("c1#3-1", {"command": "pwd"})
    assert answered.output[0].text == '{"returncode": 0, "output": "second"}'

    # A call ID that no later turn reuses still pairs with its own call.
    doc = _doc(
        [
            _assistant([_call("c1", "ls")], at=1),
            _assistant([_call("c2", "pwd")], at=2),
            _tool("c1", at=3, output="first"),
            _tool("c2", at=4, output="second"),
        ]
    )
    traj = _load(doc)
    first, second = traj.steps[2].actions[0], traj.steps[3].actions[0]
    assert first.output[0].text == '{"returncode": 0, "output": "first"}'
    assert second.output[0].text == '{"returncode": 0, "output": "second"}'


def test_repeated_response_id_does_not_merge_model_calls() -> None:
    turns: list[dict[str, Any]] = []
    for n in range(3):
        turn = _assistant([_call(f"c{n}", "ls")], at=2 * n + 1, cost=0.01)
        turn["extra"]["response"]["id"] = "chatcmpl-constant"
        turns += [turn, _tool(f"c{n}", at=2 * n + 2)]
    traj = _load(_doc(turns))
    agent_steps = [s for s in traj.steps if s.source == "agent"]
    assert len(agent_steps) == 3
    assert [s.metrics.response_id for s in agent_steps if s.metrics] == [
        "chatcmpl-constant",
        None,
        None,
    ]
    assert sum(s.metrics.cost_usd or 0.0 for s in agent_steps if s.metrics) == pytest.approx(0.03)


@pytest.mark.parametrize("name", ["minimal", "textbased", "responses_api", "rich_session"])
def test_golden_totals_equal_the_totals_of_the_run(name: str) -> None:
    folder = FIXTURES / "mini_swe_agent"
    stats = json.loads((folder / f"{name}.jsonl").read_text())["info"]["model_stats"]
    steps = atif.load_trajectories(folder / f"{name}.expected.atif.jsonl").trajectories[0].steps
    billed = [s.metrics for s in steps if s.metrics is not None]
    assert len(billed) == stats["api_calls"]
    assert sum(m.cost_usd or 0.0 for m in billed) == pytest.approx(stats["instance_cost"])


def test_media_in_messages_and_tool_output_stays_structured() -> None:
    png = "data:image/png;base64,iVBORw0KGgo="
    result = _tool("c1", at=2)
    result["content"] = [
        {"type": "text", "text": "chart written"},
        {"type": "image_url", "image_url": {"url": png}},
    ]
    doc = _doc([_assistant([_call("c1", "cat chart.png")], at=1), result])
    doc["messages"][1]["content"] = [
        {"type": "text", "text": "Read this."},
        {"type": "image_url", "image_url": {"url": "https://example.com/a.jpg"}},
        {"type": "input_image", "image_url": png},
    ]
    traj = _load(doc)
    user_image = traj.steps[1].content[1]
    assert user_image.type == "image" and user_image.source is not None
    assert user_image.source.uri == "https://example.com/a.jpg"
    responses_image = traj.steps[1].content[2]
    assert responses_image.type == "image" and responses_image.source is not None
    assert (responses_image.source.uri, responses_image.source.media_type) == (png, "image/png")
    output = traj.steps[2].actions[0].output
    assert [p.type for p in output] == ["text", "image"]
    assert output[1].source is not None
    assert (output[1].source.uri, output[1].source.media_type) == (png, "image/png")


def test_reasoning_forms_and_provider_prefix_of_the_model() -> None:
    thinking = _assistant([_call("c1", "ls")], at=1)
    thinking["thinking_blocks"] = [
        {"type": "thinking", "thinking": "Look first.", "signature": "sg"}
    ]
    thinking["reasoning_content"] = "Look first."
    fallback = _assistant([_call("c2", "ls")], at=3)
    fallback["reasoning_content"] = "Then read."
    # The configured model carries a provider prefix that the provider's answer drops.
    fallback["extra"]["response"]["model"] = "gpt-test"
    # mini-swe-agent's OpenRouter model class keeps the provider's own key, ``reasoning``.
    openrouter = _assistant([_call("c3", "ls")], at=5)
    openrouter["reasoning"] = "Check again."
    openrouter["reasoning_content"] = "  "
    messages = [thinking, _tool("c1", at=2), fallback, _tool("c2", at=4), openrouter]
    traj = _load(_doc([*messages, _tool("c3", at=6)]))
    first, second = traj.steps[2], traj.steps[3]
    assert traj.steps[4].content[0].reasoning is not None
    assert traj.steps[4].content[0].reasoning.text == "Check again."

    # A redacted thinking block has no text; its opaque data is the signature.
    redacted = _assistant([_call("c4", "ls")], at=7)
    redacted["thinking_blocks"] = [{"type": "redacted_thinking", "data": "ENCRYPTED"}]
    step = _load(_doc([redacted, _tool("c4", at=8)])).steps[2]
    assert step.content[0].reasoning is not None
    assert (step.content[0].reasoning.text, step.content[0].reasoning.signature) == (
        None,
        "ENCRYPTED",
    )
    # Reasoning text beside a redacted block is kept as well.
    redacted["reasoning_content"] = "Visible part."
    step = _load(_doc([redacted, _tool("c4", at=8)])).steps[2]
    assert [p.reasoning.text for p in step.content if p.reasoning] == [None, "Visible part."]
    assert [p.type for p in first.content] == ["reasoning", "action"]
    assert first.content[0].reasoning is not None
    assert (first.content[0].reasoning.text, first.content[0].reasoning.signature) == (
        "Look first.",
        "sg",
    )
    assert first.model is not None and first.model.name == "openai/gpt-test-2026"
    assert second.content[0].reasoning is not None
    assert second.content[0].reasoning.text == "Then read."
    assert second.model is None


def test_human_command_and_interruption_are_user_steps() -> None:
    command = {
        "role": "user",
        "content": "User command: \n```bash\nls\n```",
        "extra": {"actions": [{"command": "ls"}]},
    }
    output = {
        "role": "user",
        "content": "<returncode>0</returncode>",
        "extra": {"raw_output": "a.py", "returncode": 0, "timestamp": T0 + 1, "exception_info": ""},
    }
    interruption = {
        "role": "user",
        "content": "Interrupted by user: stop",
        "extra": {"interrupt_type": "UserInterruption"},
    }
    traj = _load(_doc([command, output, interruption]))
    assert [s.source for s in traj.steps] == ["system", "user", "user", "user"]
    action = traj.steps[2].actions[0]
    assert (action.name, action.arguments, action.errored) == ("bash", {"command": "ls"}, False)
    assert action.output[0].text == "<returncode>0</returncode>"
    assert traj.steps[3].content[0].text == "Interrupted by user: stop"


def test_session_ids_and_output_are_deterministic() -> None:
    doc = _doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2)])
    raw = json.dumps(doc, indent=2)
    assert derive_session_id(explicit_id=" given ", filename="x.traj.json") == "given"
    assert derive_session_id(filename="runs/django__django-1.traj.json") == "django__django-1"
    assert derive_session_id(filename="C:\\runs\\case-7.trajectory.json") == "case-7"
    # Names that every run shares do not identify a session: the start of the run does.
    generic = derive_session_id(filename="agent/mini-swe-agent.trajectory.json", document=doc)
    assert generic == derive_session_id(filename="last_mini_run.traj.json", document=doc)
    assert generic.startswith("mini-swe-agent-") and len(generic) == len("mini-swe-agent-") + 12
    # mini-swe-agent saves after every step: the ID stays the same while the log grows.
    grown = _doc([*doc["messages"][2:], _assistant([_call("c2", "pwd")], at=3), _exit("Submitted")])
    assert generic == derive_session_id(filename="last_mini_run.traj.json", document=grown)
    # Another run of the same task starts with another first model turn.
    rerun = _doc([_assistant([_call("c1", "ls")], at=60), _tool("c1", at=61)])
    assert generic != derive_session_id(filename="last_mini_run.traj.json", document=rerun)

    first = translate_mini_swe_agent_to_atif_events(raw, filename="last_mini_run.traj.json")
    second = translate_mini_swe_agent_to_atif_events(raw.encode(), filename="other/traj.json")
    assert first == second
    assert first[0]["session_id"] == first[0]["trajectory_id"] == generic

    # A parsed document gets the same ID as its text.
    parsed = translate_mini_swe_agent_to_atif_events(doc)[0]["session_id"]
    assert parsed == translate_mini_swe_agent_to_atif_events(json.loads(raw))[0]["session_id"]
    assert parsed == generic
    other = _doc([_assistant([_call("c1", "pwd")], at=1)])
    assert parsed != translate_mini_swe_agent_to_atif_events(other)[0]["session_id"]
    assert parsed.startswith("mini-swe-agent-") and not parsed.endswith("e3b0c44298fc")

    # Messages without a time reuse the first observed time; a log with none uses the epoch.
    assert {ev["event"]["timestamp"] for ev in first[:3]} == {"2026-10-30T12:00:01Z"}
    untimed = translate_mini_swe_agent_to_atif_events(_doc([_exit("ValueError")]), session_id="s")
    assert {ev["event"]["timestamp"] for ev in untimed} == {"1970-01-01T00:00:00Z"}


def test_configuration_values_are_not_copied() -> None:
    doc = _doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2)])
    doc["info"]["config"]["model"]["model_kwargs"] = {
        "api_key": "PLACEHOLDER-CREDENTIAL",
        "extra_headers": {"X-Session-ID": "PLACEHOLDER-HEADER"},
    }
    doc["info"]["config"]["environment"]["env"] = {"TOKEN": "PLACEHOLDER-ENV"}
    dumped = json.dumps(translate_mini_swe_agent_to_atif_events(doc, session_id="s1"))
    assert "PLACEHOLDER" not in dumped


def test_non_document_input_yields_no_events() -> None:
    for raw in ("", "not json", "[1, 2]", '{"messages": "x"}', '{"role": "user"}\n{"role": "x"}'):
        assert translate_mini_swe_agent_to_atif_events(raw) == []
    for mapping in ({}, {"info": {"mini_version": "3.1.0"}, "messages": []}):
        assert translate_mini_swe_agent_to_atif_events(mapping) == []
    header_only = translate_mini_swe_agent_to_atif_events(
        {"trajectory_format": "mini-swe-agent-1.1", "messages": [None, "x", {"role": "unknown"}]},
        session_id="s1",
    )
    assert [ev["event"]["event_id"] for ev in header_only] == ["msa-hdr-1"]
    validate_events_strict(header_only)


def test_session_store_discovers_trajectory_files(tmp_path: Path) -> None:
    doc = json.dumps(_doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2)]), indent=2)
    (tmp_path / "case-1").mkdir()
    (tmp_path / "sessions").mkdir()
    named = tmp_path / "case-1" / "case-1.traj.json"
    harbor = tmp_path / "sessions" / "mini-swe-agent.traj.json"
    # ``*.trajectory.json`` is also the name of an ATIF v1 export, so the store skips it.
    other = tmp_path / "case-2.trajectory.json"
    for path in (named, harbor, other, tmp_path / "notes.json", tmp_path / "case-1.atif.jsonl"):
        path.write_text(doc, encoding="utf-8")

    refs = adapters.discover_sessions("mini-swe-agent", roots=(tmp_path,))
    assert {ref.path for ref in refs} == {named, harbor}
    # Each ref carries the session ID that its conversion emits: the run name, or a hash of
    # the content for a file name that every run shares.
    ids = {ref.path: ref.session_id for ref in refs if ref.path is not None}
    assert ids[named] == "case-1"
    assert ids[harbor] == derive_session_id(filename=harbor.name, document=json.loads(doc))
    assert ids[harbor].startswith("mini-swe-agent-")
    for path, session_id in ids.items():
        assert adapters.load(path).trajectories[0].session_id == session_id
        by_id = adapters.load_session("mini-swe-agent", session_id, location=tmp_path)
        assert by_id.trajectories[0].session_id == session_id
    # A later save of the same run keeps the ID of its ref, and the session still converts
    # through the store's own import path.
    more = _doc([_assistant([_call("c1", "ls")], at=1), _tool("c1", at=2), _exit("Submitted")])
    harbor.write_text(json.dumps(more, indent=2), encoding="utf-8")
    with MiniSweAgentAdapter().open(tmp_path) as session:
        later = {ref.path: ref for ref in session.discover()}
        assert later[harbor].session_id == ids[harbor]
        buffer = io.BytesIO()
        import_session: Any = getattr(session, "import_session")  # noqa: B009
        import_session(later[harbor], buffer)
        assert ids[harbor].encode() in buffer.getvalue()

    out = tmp_path / "out.atif.jsonl"
    result = adapters.convert(harbor, out, from_format="mini-swe-agent")
    assert result.records_written > 0
    loaded = adapters.load(named)
    assert loaded.trajectories[0].session_id == "case-1"
    # A file that the store skips still converts when it is named.
    assert adapters.load(other).trajectories[0].session_id == "case-2"
    assert loaded.meta.extensions == adapters.adapter_meta_extensions("mini-swe-agent")
    assert adapters.get_adapter("mini-swe-agent").info.capabilities == ("import", "store")

    buffer = io.BytesIO()
    written = MiniSweAgentAdapter().import_stream(io.BytesIO(doc.encode()), buffer)
    assert written.records_written > 0
    assert atif.validate_bytes(buffer.getvalue()) == []

    stripped = list(adapters.iter_events(named, options=adapters.ConvertOptions(normalize=False)))
    assert stripped and not any("canonical" in json.dumps(ev) for ev in stripped)


def test_translator_imports_without_pydantic() -> None:
    fixture = FIXTURES / "mini_swe_agent" / "minimal.jsonl"
    code = (
        "import sys\n"
        "from atif.adapters.mini_swe_agent.translator import "
        "translate_mini_swe_agent_to_atif_events as t\n"
        f"events = t(open({str(fixture)!r}, 'rb').read(), filename='minimal.jsonl')\n"
        "assert len(events) > 5 and events[0]['session_id'] == 'minimal'\n"
        "assert 'pydantic' not in sys.modules, 'pydantic was eagerly imported'\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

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

"""Linear-time parsing security hardening and parser boundary tests for Antigravity."""

from __future__ import annotations

import re
from typing import Any

import pytest

from atif.adapters._common._helpers import UUID_FULL_RE
from atif.adapters.antigravity import parser as ag_parser
from atif.adapters.antigravity.runner import translate_antigravity_to_atif_events

_TID = "12345678-1234-4123-8123-123456789abc"
_PARENT = "11111111-1111-4111-8111-111111111111"
_ONE_MB = 1024 * 1024

# Reference copies of the pre-hardening patterns, used only as oracles on small benign inputs.
_OLD_SUBAGENT_PARENT_MESSAGE_RE = re.compile(
    r"\[Message\][^\n]*?\bsender=([^\s\]]+)[^\n]*?\bcontent=([\s\S]*?)"
    r"(?:</SYSTEM_MESSAGE>|\Z)"
)
_OLD_SESSION_TAG_INLINE_RE = re.compile(
    r"(?m)^\s*\[Current session:\s*([^\]\s][^\]\r\n]{0,255})\]\s*$"
)


def _system_message_events(content: str) -> list[dict[str, Any]]:
    record = {
        "step_index": 0,
        "type": "SYSTEM_MESSAGE",
        "created_at": "2026-10-10T12:00:00Z",
        "content": content,
    }
    return translate_antigravity_to_atif_events([record], trajectory_id=_TID)


def _parent_ids(events: list[dict[str, Any]]) -> list[str]:
    return [
        str(ev["event"]["trajectory"]["parent_trajectory_id"])
        for ev in events
        if isinstance(ev.get("event", {}).get("trajectory"), dict)
        and ev["event"]["trajectory"].get("parent_trajectory_id")
    ]


def _agent_names(events: list[dict[str, Any]]) -> list[str]:
    return [
        str(ev["event"]["trajectory"]["agent"]["name"])
        for ev in events
        if isinstance(ev.get("event", {}).get("trajectory"), dict)
        and "agent" in ev["event"]["trajectory"]
    ]


# ---------------------------------------------------------------------------
# Linear-time `[Message]` and session-tag parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        "[Message] timestamp=x " + "[Message] sender=" * (_ONE_MB // 17),
        "[Message] timestamp=x sender=" + "a" * _ONE_MB,
        "[Message] timestamp=x sender=" + "a " * (_ONE_MB // 2),
        "[Message] timestamp=x " + "sender=a content" * (_ONE_MB // 16),
    ],
    ids=["repeated-marker", "long-sender", "spaced-sender", "no-content-equals"],
)
def test_subagent_message_parse_is_bounded_on_adversarial_input(content: str) -> None:
    assert len(content) >= _ONE_MB - 64
    events = _system_message_events(content)
    assert _parent_ids(events) == []
    # A valid [Message] appended past the scan window must not be discovered.
    events_with_tail = _system_message_events(
        f"{content}\n[Message] timestamp=t sender={_PARENT} content=tail"
    )
    assert _parent_ids(events_with_tail) == []


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(c, id=f"case{i}")
        for i, c in enumerate(
            [
                (
                    f"[Message] timestamp=2026-10-10T12:00:00Z sender={_PARENT} "
                    "priority=P content=Do task"
                ),
                (
                    f"[Message] timestamp=t sender={_PARENT} "
                    "content=multi\nline\n</SYSTEM_MESSAGE> tail"
                ),
                f"[Message] timestamp=t sender={_PARENT}] content=x",
                f"[Message] timestamp=t content=x sender={_PARENT}",
                f"[Message] timestamp=t sender={_PARENT}\ncontent=x",
                f"[Message] timestamp=t\n[Message] sender={_PARENT} content=x",
                f"[Message] timestamp=t sender=x-content=y [Message] sender={_PARENT} content=z",
                f"[Message] timestamp=t xsender={_PARENT} content=x",
                f"[Message] timestamp=t sender={_PARENT} xcontent=x",
                f"prefix [Message] timestamp=t sender={_PARENT}-content=x",
                "[Message] timestamp=t sender= content=x",
                "[Message] timestamp=t no sender here",
            ]
        )
    ],
)
def test_subagent_sender_parse_matches_previous_regex(content: str) -> None:
    old = _OLD_SUBAGENT_PARENT_MESSAGE_RE.search(content)
    expected = old.group(1).strip() if old else ""
    expected_parents = [expected] if UUID_FULL_RE.fullmatch(expected) else []
    new = ag_parser.find_subagent_parent_sender(content)
    # The old regex could backtrack into a sender token (`<uuid>-content=`); such
    # senders are never valid UUIDs, so only valid-UUID senders must match exactly.
    if expected_parents:
        assert new == expected
    else:
        assert not UUID_FULL_RE.fullmatch(new)
    assert _parent_ids(_system_message_events(content)) == expected_parents


def test_subagent_sender_scan_is_capped() -> None:
    message = f"[Message] timestamp=t sender={_PARENT} content=x"
    near = " " * 100 + message
    far = " " * ag_parser.SUBAGENT_MESSAGE_SCAN_MAX_CHARS + message
    assert ag_parser.find_subagent_parent_sender(near) == _PARENT
    assert ag_parser.find_subagent_parent_sender(far) == ""
    assert ag_parser.find_subagent_parent_sender(far, max_scan_chars=len(far)) == _PARENT


@pytest.mark.parametrize(
    "filler",
    ["\n" * _ONE_MB, " \t\n" * (_ONE_MB // 3), "\n[Current session: " * (_ONE_MB // 19)],
    ids=["newlines", "mixed-whitespace", "unterminated-tags"],
)
def test_session_tag_parse_is_bounded_on_adversarial_input(filler: str) -> None:
    content = f"<CONTEXT_SUMMARY>{filler}x\n  [Current session: tail-agent]\n</CONTEXT_SUMMARY>\nhi"
    record = {"step_index": 0, "type": "USER_INPUT", "content": content}
    events = translate_antigravity_to_atif_events([record], trajectory_id=_TID)
    assert _agent_names(events)[-1] == "tail-agent"
    assert any(
        isinstance(ev.get("event", {}).get("step"), dict) and ev["event"]["step"].get("compaction")
        for ev in events
    )


def test_session_tag_in_context_summary_names_agent() -> None:
    content = "<CONTEXT_SUMMARY>Notes.\r\n  [Current session: tagged]\r\n</CONTEXT_SUMMARY>\nhi"
    record = {"step_index": 0, "type": "USER_INPUT", "content": content}
    events = translate_antigravity_to_atif_events([record], trajectory_id=_TID)
    assert _agent_names(events)[-1] == "tagged"


@pytest.mark.parametrize(
    "summary",
    [
        pytest.param("\n[Current session: researcher]\n", id="lf"),
        pytest.param("Prior work.\r\n[Current session: planner-2]\r\nMore.\r\n", id="crlf"),
        pytest.param("\n   [Current session:   spaced name ]  \nrest", id="spaces"),
        pytest.param("\n\t[Current session: tabbed]\t\n", id="tabs"),
        pytest.param("\n[Current session: a]b]\n", id="trailing-bracket"),
        pytest.param("no tag at all", id="none"),
    ],
)
def test_session_tag_parse_matches_previous_regex(summary: str) -> None:
    old = _OLD_SESSION_TAG_INLINE_RE.search(summary)
    new = ag_parser._SESSION_TAG_INLINE_RE.search(summary)
    assert (new.group(1).strip() if new else "") == (old.group(1).strip() if old else "")


def test_frontmatter_agent_name_validation_and_bounds() -> None:
    valid = "---\n# comment\nname: 'planner/v1'\ntags:\n  - a\n---\nPrompt body"
    assert ag_parser.extract_leading_frontmatter_name(valid) == "planner/v1"

    unclosed = "---\nname: valid-name\nNo closing fence"
    invalid_yaml = "---\nnot valid yaml line\nname: valid-name\n---\nBody"
    bad_chars = "---\nname: bad name with spaces\n---\nBody"
    no_name = "---\ntitle: demo\n---\nBody"
    pushed_past_window = ("x" * 4001) + "\n---\nname: late\n---\n"
    for candidate in (unclosed, invalid_yaml, bad_chars, no_name, pushed_past_window):
        assert ag_parser.extract_leading_frontmatter_name(candidate) == ""


def test_unclosed_context_summary_and_leading_session_headers() -> None:
    unclosed = "<CONTEXT_SUMMARY>still open"
    clean, tag, summaries = ag_parser.parse_user_turn(unclosed)
    assert clean == unclosed
    assert tag == ""
    assert summaries == []

    with_headers = (
        "[From: coord]\n\n[Memory for current session: memo]\n"
        "[Current session: worker-9]\n\nActual task"
    )
    clean_h, tag_h, _ = ag_parser.parse_user_turn(with_headers)
    assert clean_h == "Actual task"
    assert tag_h == "worker-9"


def test_parse_tool_output_headers_exit_codes_and_error_prefixes() -> None:
    created_only = ag_parser.parse_tool_output(
        "Created At: 2026-10-10T12:00:00Z\nThe command exited with code 2.\nOutput: boom"
    )
    assert created_only["errored"] is True
    assert created_only["exit_code"] == 2
    assert created_only["created_at"] == "2026-10-10T12:00:00Z"
    assert created_only["completed_at"] == "2026-10-10T12:00:00Z"
    assert created_only["output"] == "boom"

    no_header_err = ag_parser.parse_tool_output("Encountered error in tool execution")
    assert no_header_err["errored"] is True
    assert no_header_err["exit_code"] is None
    assert no_header_err["created_at"] == ""

    invalid_call = ag_parser.parse_tool_output("Error invalid tool call: missing path")
    assert invalid_call["errored"] is True


def test_normalize_tool_args_subagent_cids_and_media_parts() -> None:
    assert ag_parser.normalize_tool_args(42) == {"input": "42"}
    assert ag_parser.normalize_tool_args(None) == {}
    normalized = ag_parser.normalize_tool_args(
        '{"items": "[1, 2]", "nested": "{\\"k\\": 3}", "q": "\\"ok\\"", "n": 5}'
    )
    assert normalized == {"items": [1, 2], "nested": {"k": 3}, "q": "ok", "n": 5}

    brain_text = f"Saved under /brain/{_PARENT}/notes.md and /brain/{_PARENT}/other.md"
    assert ag_parser.extract_subagent_cids(brain_text) == [_PARENT]

    parts = ag_parser.media_parts(
        {
            "media": [
                "not-a-dict",
                {"mime_type": "image/png", "uri": ""},
                {"media_type": "image/jpeg", "uri": "/tmp/shot.jpg"},
                {"uri": "/tmp/blob.bin"},
            ]
        }
    )
    assert parts == [
        {"source": {"media_type": "image/jpeg", "uri": "/tmp/shot.jpg"}},
        {"source": {"media_type": "application/octet-stream", "uri": "/tmp/blob.bin"}},
    ]

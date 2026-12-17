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

"""Unit and integration tests for the local Cursor coding-agent adapter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from atif import adapters
from atif.adapters.cursor import (
    looks_like_cursor,
    translate_cursor,
    translate_cursor_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord

from ._compat import validate_events_strict, validate_trajectories_document_strict


def _jsonl(records: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(r) for r in records) + "\n"


def test_cursor_format_detection_and_exclusions() -> None:
    sample = _jsonl(
        [
            {"role": "user", "message": {"content": [{"type": "text", "text": "Fix tests"}]}},
            {"role": "assistant", "message": {"content": "Running pytest now."}},
        ]
    )
    assert looks_like_cursor("\ufeff" + sample) is True

    # Excludes OTLP, Claude Code, Codex, and indexed-step lines.
    assert looks_like_cursor('{"resourceSpans":[]}\n') is False
    assert (
        looks_like_cursor(
            '{"sessionId":"s1","type":"user","role":"user","message":{"content":"hi"}}\n'
        )
        is False
    )
    assert (
        looks_like_cursor('{"role":"user","message":{"content":"hi"},"payload":{"x":1}}\n') is False
    )
    assert (
        looks_like_cursor('{"record_type":"state","role":"user","message":{"content":"hi"}}\n')
        is False
    )
    assert looks_like_cursor('{"step_index":0,"role":"user","message":{"content":"hi"}}\n') is False
    assert looks_like_cursor("not json\n") is False


def test_cursor_translation_tools_reasoning_errors_backfill_and_validation() -> None:
    transcript = _jsonl(
        [
            {
                "role": "user",
                "message": {"content": [{"type": "text", "text": "Inspect README and run tests"}]},
            },
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:05Z",
                "model": "claude-sonnet-4-6",
                "message": {
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "Let me read README.md and run pytest.",
                            "signature": "sig-cursor-1",
                        },
                        {"type": "text", "text": "Checking files and running tests."},
                        {
                            "type": "tool_use",
                            "id": "tu_read_1",
                            "name": "read_file",
                            "input": {"path": "README.md"},
                        },
                        {
                            "type": "tool_call",
                            "call_id": "tc_bash_2",
                            "function": {
                                "name": "run_terminal_cmd",
                                "arguments": '{"command":"pytest -q"}',
                            },
                        },
                    ]
                },
            },
            {
                "role": "user",
                "created_at": "2026-06-01T10:00:07Z",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_read_1",
                            "content": [{"type": "text", "text": "# ATIF SDK"}],
                        },
                        {
                            "type": "tool_result",
                            "tool_call_id": "tc_bash_2",
                            "is_error": True,
                            "content": "1 failed in test_app.py",
                        },
                    ]
                },
            },
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:10Z",
                "message": {"content": "Found 1 failing test in test_app.py."},
            },
        ]
    )
    events = translate_cursor_to_atif_events(
        "\ufeff" + transcript, filename="/tmp/agent-transcripts/cur-sess-1.jsonl"
    )
    assert len(events) >= 5
    for ev in events:
        EventRecord.model_validate(ev)
        # Backfilled timestamp from first observed timestamp on earlier events.
        assert ev["event"]["timestamp"] != ""
    validate_events_strict(events)

    # Header event has backfilled model name and timestamp.
    assert events[0]["event"]["timestamp"] == "2026-06-01T10:00:05Z"
    assert events[0]["event"]["trajectory"]["agent"]["model"]["name"] == "claude-sonnet-4-6"

    bundle = translate_cursor(transcript, filename="/tmp/agent-transcripts/cur-sess-1.jsonl")
    doc = AtifTrajectoriesDocument.model_validate(bundle)
    validate_trajectories_document_strict(doc)
    assert len(doc.trajectories) == 1
    tws = doc.trajectories[0]
    assert tws.trajectory_id == "cur-sess-1"
    assert tws.trajectory.agent is not None
    assert tws.trajectory.agent.name == "cursor"
    assert tws.trajectory.agent.model is not None
    assert tws.trajectory.agent.model.name == "claude-sonnet-4-6"

    agent_steps = [s for s in tws.steps if s.source == "agent"]
    assert len(agent_steps) == 2
    assert agent_steps[0].content is not None
    reasoning_parts = [p for p in agent_steps[0].content if p.reasoning is not None]
    assert len(reasoning_parts) == 1
    assert reasoning_parts[0].reasoning is not None
    assert reasoning_parts[0].reasoning.signature == "sig-cursor-1"

    actions = agent_steps[0].actions or []
    assert len(actions) == 2
    assert actions[0].action_id == "tu_read_1"
    assert actions[0].errored is False
    assert actions[0].output_text == "# ATIF SDK"
    assert actions[0].canonical is not None and actions[0].canonical.file_read is not None

    assert actions[1].action_id == "tc_bash_2"
    assert actions[1].errored is True
    assert actions[1].error is not None
    assert actions[1].error.code == "tool_error"
    assert actions[1].error.message is not None
    assert "1 failed" in actions[1].error.message
    assert actions[1].canonical is not None and actions[1].canonical.shell_command is not None


def test_cursor_discovery_and_mapper_detection(tmp_path: Path) -> None:
    proj_dir = tmp_path / "projects" / "my-repo" / "agent-transcripts"
    proj_dir.mkdir(parents=True)
    transcript_path = proj_dir / "11111111-2222-3333-4444-555555555555.jsonl"
    raw_bytes = _jsonl(
        [
            {"role": "user", "message": {"content": "Hello Cursor"}},
            {"role": "assistant", "message": {"content": "Hi there!"}},
        ]
    ).encode("utf-8")
    transcript_path.write_bytes(raw_bytes)

    # Also test direct <root>/agent-transcripts/<id>.jsonl layout.
    direct_dir = tmp_path / "agent-transcripts"
    direct_dir.mkdir()
    direct_path = direct_dir / "direct-session.jsonl"
    direct_path.write_bytes(raw_bytes)

    # Also ignore stray empty files and symlinks.
    (direct_dir / "empty.jsonl").write_bytes(b"")
    (direct_dir / "link.jsonl").symlink_to(direct_path)

    discovered = adapters.discover_sessions("cursor", roots=(tmp_path,))
    paths = {s.path for s in discovered}
    assert paths == {transcript_path, direct_path}
    assert all(s.agent == "cursor" for s in discovered)

    # Flat root fallback when neither projects/ nor agent-transcripts/ exists.
    flat_root = tmp_path / "flat"
    flat_root.mkdir()
    flat_path = flat_root / "solo.jsonl"
    flat_path.write_bytes(raw_bytes)
    assert [s.path for s in adapters.discover_sessions("cursor", roots=(flat_root,))] == [flat_path]

    # Auto-detection and conversion via public registry API.
    assert adapters.detect_mapper(transcript_path) == "cursor"
    assert adapters.detect_mapper(raw_bytes, filename=str(transcript_path)) == "cursor"
    events = adapters.convert_to_events(transcript_path)
    assert len(events) >= 3
    for ev in events:
        EventRecord.model_validate(ev)


def test_cursor_skips_oversized_lines_and_handles_missing_timestamps() -> None:
    huge = _jsonl(
        [
            {"role": "user", "message": {"content": "x" * 2048}},
            {"role": "assistant", "message": {"content": "Short reply"}},
        ]
    )
    events = translate_cursor_to_atif_events(huge, filename="small.jsonl", max_line_bytes=256)
    assert len(events) == 2  # header + assistant step (user line skipped)
    for ev in events:
        EventRecord.model_validate(ev)
        assert ev["event"]["timestamp"] != ""


def test_cursor_empty_assistant_preserves_stop_reason() -> None:
    records = _jsonl(
        [
            {"role": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "Write"}},
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:01Z",
                "message": {"content": [{"type": "text", "text": "Partial answer"}]},
            },
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:02Z",
                "message": {"content": [], "stop_reason": "max_tokens"},
            },
        ]
    )
    events = translate_cursor_to_atif_events(records, filename="trunc.jsonl")
    validate_events_strict(events)
    doc = AtifTrajectoriesDocument.model_validate(translate_cursor(records, filename="trunc.jsonl"))
    validate_trajectories_document_strict(doc)
    agent_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 1
    assert agent_steps[0].stop_reason == "max_tokens"
    assert doc.trajectories[0].trajectory.status != "completed"

    # Standalone stop-only assistant record (no prior open agent step) is also preserved.
    refusal = _jsonl(
        [
            {"role": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "No"}},
            {
                "role": "assistant",
                "timestamp": "2026-06-01T10:00:01Z",
                "message": {"content": [], "stop_reason": "refusal"},
            },
        ]
    )
    ref_events = translate_cursor_to_atif_events(refusal, filename="ref.jsonl")
    validate_events_strict(ref_events)
    ref_doc = AtifTrajectoriesDocument.model_validate(
        translate_cursor(refusal, filename="ref.jsonl")
    )
    validate_trajectories_document_strict(ref_doc)
    assert ref_doc.trajectories[0].steps[-1].stop_reason == "refused"


def test_cursor_nested_tool_message_retains_message_level_id_and_status() -> None:
    records = _jsonl(
        [
            {
                "type": "message",
                "id": "outer-msg-1",
                "timestamp": "2026-06-01T10:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "tc-nested", "name": "bash", "input": {}}
                    ],
                },
            },
            {
                "type": "message",
                "id": "outer-msg-2",
                "timestamp": "2026-06-01T10:00:01Z",
                "message": {
                    "role": "tool",
                    "tool_call_id": "tc-nested",
                    "is_error": True,
                    "content": [{"type": "tool_result", "content": "boom"}],
                },
            },
        ]
    )
    events = translate_cursor_to_atif_events(records, filename="nested.jsonl")
    validate_events_strict(events)
    doc = AtifTrajectoriesDocument.model_validate(
        translate_cursor(records, filename="nested.jsonl")
    )
    validate_trajectories_document_strict(doc)
    act = doc.trajectories[0].steps[0].actions[0]
    assert act.action_id == "tc-nested"
    assert act.errored is True
    assert act.output_text == "boom"


def test_cursor_orphan_tool_results_supply_name_or_fallback() -> None:
    records = _jsonl(
        [
            {
                "role": "tool",
                "timestamp": "2026-06-01T10:00:00Z",
                "message": {
                    "role": "tool",
                    "tool_call_id": "orph-named",
                    "name": "bash",
                    "content": [{"type": "tool_result", "content": "ok"}],
                },
            },
            {
                "role": "user",
                "timestamp": "2026-06-01T10:00:01Z",
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "orph-anon", "content": "x"}]
                },
            },
        ]
    )
    events = translate_cursor_to_atif_events(records, filename="orph.jsonl")
    validate_events_strict(events)
    doc = AtifTrajectoriesDocument.model_validate(translate_cursor(records, filename="orph.jsonl"))
    validate_trajectories_document_strict(doc)
    by_id = {a.action_id: a for s in doc.trajectories[0].steps for a in s.actions}
    assert by_id["orph-named"].name == "bash"
    assert by_id["orph-anon"].name == "tool_output"

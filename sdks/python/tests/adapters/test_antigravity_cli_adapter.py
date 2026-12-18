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

"""Tests for the Antigravity CLI harness adapter and session store."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import adapters
from atif.adapters._common import EPOCH_ISO
from atif.adapters.antigravity_cli.parser import (
    derive_session_id,
    load_step_transcript,
    looks_like_antigravity_cli,
    normalize_agy_timestamp,
    parse_tool_header_timestamps,
    unwrap_user_request,
)
from atif.errors import UnsupportedFormatError
from atif.findings import Severity

FIXTURES = Path(__file__).parent / "fixtures"


def _ndjson(*records: dict[str, Any]) -> str:
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"


def _assert_valid_doc(tmp_path: Path, doc: Any, stem: str) -> None:
    out = tmp_path / f"{stem}.atif.jsonl"
    atif.dump(doc, out)
    errors = [f for f in atif.validate(out) if f.severity == Severity.ERROR]
    assert errors == [], errors


def test_step_transcript_dedup_preserves_distinct_terminal_records() -> None:
    """PENDING snapshots are replaced while distinct terminal records at one index stay."""
    raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:00Z",
            "content": "hello",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "PENDING",
            "created_at": "2026-10-30T10:00:01Z",
            "content": "partial",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:02Z",
            "content": "first done",
        },
        # Exact duplicate terminal snapshot is collapsed.
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:02Z",
            "content": "first done",
        },
        # Distinct terminal record sharing (step_index, type, source) is preserved.
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:03Z",
            "content": "second done",
        },
    )
    loaded = load_step_transcript(raw)
    assert loaded is not None
    assert [r["content"] for r in loaded] == ["hello", "first done", "second done"]


def test_step_transcript_timestamps_backfill_epoch_and_clamping(tmp_path: Path) -> None:
    """Numeric s/ms timestamps, deferred leading backfill, EPOCH_ISO fallback, and clamping."""
    assert normalize_agy_timestamp(1_761_818_400) == "2025-10-30T10:00:00Z"
    assert normalize_agy_timestamp(1_761_818_400_000) == "2025-10-30T10:00:00Z"
    assert normalize_agy_timestamp(True) == ""

    # Leading untimestamped USER_INPUT backfills from the first timestamped step,
    # and an earlier Completed At header is clamped to >= start_time.
    raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "check pwd",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": 1_761_818_405_000,
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pwd"}}],
        },
        {
            "step_index": 2,
            "source": "SYSTEM",
            "type": "RUN_COMMAND",
            "status": "DONE",
            "created_at": 1_761_818_406,
            "exit_code": 0,
            "content": (
                "Created At: 2025-10-30T10:00:04Z\nCompleted At: 2025-10-30T10:00:01Z\n/workspace\n"
            ),
        },
    )
    doc = adapters.load_bytes(raw, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc, "clamped")
    steps = doc.trajectories[0].steps
    assert steps[0].start_time == "2025-10-30T10:00:05Z"
    act = steps[1].actions[0]
    assert act.start_time == "2025-10-30T10:00:05Z"
    assert act.end_time == "2025-10-30T10:00:05Z"
    assert act.output_text == "/workspace"
    assert act.canonical is not None
    assert act.canonical.shell_command is not None
    assert act.canonical.shell_command.exit_code == 0

    # Completely untimestamped transcript deterministically falls back to EPOCH_ISO.
    untimed = _ndjson(
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "hello"},
    )
    a = list(adapters.iter_events_bytes(untimed, from_format="antigravity-cli"))
    b = list(adapters.iter_events_bytes(untimed, from_format="antigravity-cli"))
    assert a == b
    assert all(ev["event"]["timestamp"] == EPOCH_ISO for ev in a)


def test_step_transcript_pairing_metrics_errors_and_options(tmp_path: Path) -> None:
    """Explicit call IDs, duplicate ID dedup, Gemini usage dict, R9 metrics, errors, hints."""
    raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:00Z",
            "content": "Mention <USER_REQUEST> mid-sentence without unwrapping.",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:01Z",
            "usage": {
                "promptTokenCount": 100,
                "toolUsePromptTokenCount": 20,
                "candidatesTokenCount": 30,
                "thoughtsTokenCount": 10,
                "cachedContentTokenCount": 25,
            },
            "tool_calls": [
                {"id": "dup", "name": "view_file", "args": {"AbsolutePath": "a.py"}},
                {"id": "dup", "name": "view_file", "args": {"AbsolutePath": "b.py"}},
            ],
        },
        # Metrics-only planner record patches the prior agent step via R9 without clearing calls.
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:02Z",
            "input_tokens": 100,
            "cache_read_tokens": 25,
            "output_tokens": 40,
        },
        # Out-of-order explicit tool_call_id match to second deduped call, then FIFO for first.
        {
            "step_index": 3,
            "source": "SYSTEM",
            "type": "VIEW_FILE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:03Z",
            "tool_call_id": "dup#2",
            "content": "content of b.py",
        },
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "VIEW_FILE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:04Z",
            "content": "content of a.py",
        },
        # SYSTEM_SDK status line is skipped; standalone ERROR_MESSAGE becomes a system step.
        {
            "step_index": 5,
            "source": "SYSTEM_SDK",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:05Z",
            "content": "internal sdk telemetry",
        },
        {
            "step_index": 6,
            "source": "SYSTEM",
            "type": "ERROR_MESSAGE",
            "status": "ERROR",
            "created_at": "2026-10-30T10:00:06Z",
            "error": {"message": "Rate limit exceeded"},
        },
    )
    opts = adapters.ConvertOptions(model="gemini-4-carbon", agent_version="1.1.2")
    doc = adapters.load_bytes(raw, from_format="antigravity-cli", options=opts)
    _assert_valid_doc(tmp_path, doc, "pairing_and_errors")

    traj = doc.trajectories[0]
    assert traj.trajectory.agent.name == "antigravity-cli"
    assert traj.trajectory.agent.version == "1.1.2"
    assert traj.trajectory.agent.model is not None
    assert traj.trajectory.agent.model.name == "gemini-4-carbon"
    assert traj.trajectory.status == "failed"

    steps = traj.steps
    assert len(steps) == 3
    assert steps[0].message_text == "Mention <USER_REQUEST> mid-sentence without unwrapping."

    acts = {a.action_id: a for a in steps[1].actions}
    assert set(acts) == {"dup", "dup#2"}
    assert acts["dup"].output_text == "content of a.py"
    assert acts["dup#2"].output_text == "content of b.py"
    assert steps[1].metrics is not None
    assert steps[1].metrics.input_tokens == 125
    assert steps[1].metrics.cache_read_tokens == 25
    assert steps[1].metrics.output_tokens == 40

    assert steps[2].source == "system"
    assert steps[2].error is not None
    assert steps[2].error.message == "Rate limit exceeded"

    # normalize=False strips canonical fields via shared stream wrapper.
    raw_doc = adapters.load_bytes(
        raw,
        from_format="antigravity-cli",
        options=adapters.ConvertOptions(normalize=False),
    )
    assert all(a.canonical is None for s in raw_doc.trajectories[0].steps for a in s.actions)


def test_step_transcript_cancelled_and_errored_planner_stop_reasons(tmp_path: Path) -> None:
    """Cancelled and errored planner steps map to valid ATIF v2.0 stop_reason and status."""
    cancelled_raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-10-30T10:00:00Z",
            "content": "start task",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "CANCELLED",
            "created_at": "2026-10-30T10:00:01Z",
            "content": "Stopped by user.",
        },
    )
    c_doc = adapters.load_bytes(cancelled_raw, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, c_doc, "cancelled")
    assert c_doc.trajectories[0].steps[1].stop_reason == "cancelled"
    assert c_doc.trajectories[0].trajectory.status == "cancelled"

    errored_raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "created_at": "2026-10-30T10:00:00Z",
            "content": "start task",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "ERROR",
            "created_at": "2026-10-30T10:00:01Z",
            "error": "Upstream quota exhausted",
        },
    )
    e_doc = adapters.load_bytes(errored_raw, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, e_doc, "errored")
    assert e_doc.trajectories[0].steps[1].stop_reason == "errored"
    assert e_doc.trajectories[0].steps[1].error is not None
    assert e_doc.trajectories[0].steps[1].error.message == "Upstream quota exhausted"
    assert e_doc.trajectories[0].trajectory.status == "failed"


def test_legacy_json_and_event_sourced_jsonl_sessions(tmp_path: Path) -> None:
    """Legacy pre-1.1 single JSON and event-sourced JSONL sessions translate and validate."""
    single_blob = json.dumps(
        {
            "sessionId": "legacy-json-1",
            "messages": [
                {"id": "u1", "type": "user", "timestamp": "2026-10-30T09:00:00Z", "content": "hi"},
                {
                    "id": "g1",
                    "type": "gemini",
                    "timestamp": "2026-10-30T09:00:01Z",
                    "model": "gemini-4-neon",
                    "thoughts": [{"subject": "Plan", "description": "Inspect file"}],
                    "content": "Checking file.",
                    "toolCalls": [
                        {
                            "id": "tc1",
                            "name": "read_file",
                            "args": {"path": "README.md"},
                            "status": "success",
                            "timestamp": "2026-10-30T09:00:02Z",
                            "result": [
                                {
                                    "functionResponse": {
                                        "response": {"output": "# Demo"},
                                        "parts": [
                                            {
                                                "inlineData": {
                                                    "mimeType": "image/png",
                                                    "data": "iVBORw0KGgo=",
                                                }
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                        {
                            "id": "tc2",
                            "name": "write_file",
                            "args": {"path": "out.txt", "content": "ok"},
                            "status": "success",
                            "timestamp": "2026-10-30T09:00:03Z",
                        },
                    ],
                    "tokens": {"input": 50, "output": 15, "cached": 10, "thoughts": 5, "tool": 3},
                },
            ],
        }
    )
    doc_json = adapters.load_bytes(single_blob, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc_json, "legacy_json")
    t_json = doc_json.trajectories[0]
    assert t_json.session_id == "legacy-json-1"
    assert t_json.trajectory.agent.name == "antigravity-cli"
    assert len(t_json.steps) == 2
    assert t_json.steps[1].metrics is not None
    assert t_json.steps[1].metrics.input_tokens == 50
    assert t_json.steps[1].metrics.output_tokens == 23
    assert t_json.steps[1].metrics.cache_read_tokens == 10
    assert t_json.steps[1].metrics.reasoning_tokens == 5
    tc1, tc2 = t_json.steps[1].actions
    assert tc1.output_text == "# Demo"
    assert any(p.type == "image" and p.source is not None for p in tc1.output)
    assert tc2.errored is False

    # Event-sourced JSONL with $set, buffered message_update, and $rewindTo.
    event_sourced = _ndjson(
        {"$set": {"sessionId": "legacy-jsonl-2"}},
        {"id": "u1", "type": "user", "timestamp": "2026-10-30T09:10:00Z", "content": "first"},
        {
            "id": "g1",
            "type": "gemini",
            "timestamp": "2026-10-30T09:10:01Z",
            "model": "gemini-4-neon",
            "content": "wrong draft",
        },
        {"$rewindTo": "g1"},
        # Out-of-order message_update arriving before g2 is emitted.
        {"type": "message_update", "id": "g2", "tokens": {"input": 40, "output": 8}},
        {
            "id": "g2",
            "type": "gemini",
            "timestamp": "2026-10-30T09:10:02Z",
            "model": "gemini-4-neon",
            "content": "rewound answer",
            "tokens": {"cached": 5},
        },
    )
    doc_jsonl = adapters.load_bytes(event_sourced, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc_jsonl, "legacy_jsonl")
    steps = doc_jsonl.trajectories[0].steps
    assert len(steps) == 2
    assert steps[1].message_text == "rewound answer"
    assert steps[1].metrics is not None
    assert steps[1].metrics.input_tokens == 40
    assert steps[1].metrics.cache_read_tokens == 5
    assert steps[1].metrics.output_tokens == 8


def test_detection_non_collision_and_path_gating() -> None:
    """Detection claims AGY step transcripts cleanly and never collides with other harnesses."""
    for rel, expected in (
        ("antigravity_cli/minimal.jsonl", "antigravity-cli"),
        ("antigravity_cli/rich_session.jsonl", "antigravity-cli"),
        ("claude_code/minimal.jsonl", "claude-code"),
        ("codex/minimal.jsonl", "codex"),
        ("cursor_cli/minimal.jsonl", "cursor-cli"),
    ):
        assert adapters.detect_adapter(FIXTURES / rel) == expected

    # Legacy pre-1.1 session is NOT claimed without an .agy / antigravity-cli path hint,
    # avoiding collisions with generic Gemini CLI logs.
    legacy_bytes = json.dumps(
        {
            "sessionId": "s-legacy",
            "messages": [{"type": "user", "content": "hi"}, {"type": "gemini", "content": "ok"}],
        }
    ).encode("utf-8")
    assert not looks_like_antigravity_cli(legacy_bytes)
    assert not looks_like_antigravity_cli(legacy_bytes, filename="/tmp/gemini/session-1.json")
    assert looks_like_antigravity_cli(
        legacy_bytes,
        filename="/home/user/.agy/antigravity-cli/tmp/proj/chats/session-1.json",
    )
    assert (
        adapters.detect_adapter_bytes(
            legacy_bytes,
            filename="/home/user/.agy/antigravity-cli/tmp/proj/chats/session-1.json",
        )
        == "antigravity-cli"
    )

    # Non-log text raises UnsupportedFormatError even when format is explicit.
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes("not an antigravity log", from_format="antigravity-cli"))
    assert list(adapters.iter_events_bytes("", from_format="antigravity-cli")) == []


def test_session_store_discovery_brain_legacy_and_fallback(tmp_path: Path) -> None:
    """SessionStore prefers transcript_full.jsonl, skips symlinks, and scans legacy tmp/."""
    minimal_bytes = (FIXTURES / "antigravity_cli" / "minimal.jsonl").read_bytes()
    uuid_full = "11111111-2222-3333-4444-555555555555"
    uuid_compact = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    root = tmp_path / "antigravity-cli"
    logs_full = root / "brain" / uuid_full / ".system_generated" / "logs"
    logs_full.mkdir(parents=True)
    full_path = logs_full / "transcript_full.jsonl"
    compact_sibling = logs_full / "transcript.jsonl"
    full_path.write_bytes(minimal_bytes)
    compact_sibling.write_bytes(minimal_bytes)

    logs_compact = root / "brain" / uuid_compact / ".system_generated" / "logs"
    logs_compact.mkdir(parents=True)
    compact_only = logs_compact / "transcript.jsonl"
    compact_only.write_bytes(minimal_bytes)

    # Symlinked directory inside brain/ is skipped.
    (root / "brain" / "99999999-9999-9999-9999-999999999999").symlink_to(root / "brain" / uuid_full)

    # Legacy tmp/**/session-*.jsonl is also discovered with embedded sessionId.
    legacy_dir = root / "tmp" / "hash123" / "chats"
    legacy_dir.mkdir(parents=True)
    legacy_file = legacy_dir / "session-2026-10-30.jsonl"
    legacy_file.write_text(
        _ndjson(
            {"$set": {"sessionId": "legacy-sess-99"}},
            {"id": "u1", "type": "user", "timestamp": "2026-10-30T08:00:00Z", "content": "hi"},
            {"id": "g1", "type": "gemini", "timestamp": "2026-10-30T08:00:01Z", "content": "ok"},
        ),
        encoding="utf-8",
    )

    refs = adapters.discover_sessions("antigravity-cli", location=root)
    by_sid = {r.session_id: r for r in refs}
    assert set(by_sid) == {uuid_full, uuid_compact, "legacy-sess-99"}
    assert by_sid[uuid_full].path == full_path
    assert by_sid[uuid_compact].path == compact_only
    assert by_sid["legacy-sess-99"].path == legacy_file

    # Direct brain/ root works identically.
    brain_refs = adapters.discover_sessions("antigravity-cli", location=root / "brain")
    assert {r.session_id for r in brain_refs} == {uuid_full, uuid_compact}

    # Generic fallback directory prefers transcript_full.jsonl over transcript.jsonl.
    custom = tmp_path / "custom_dump"
    custom.mkdir()
    (custom / "transcript_full.jsonl").write_bytes(minimal_bytes)
    (custom / "transcript.jsonl").write_bytes(minimal_bytes)
    (custom / "already.atif.jsonl").write_text('{"type":"meta"}\n', encoding="utf-8")
    custom_refs = adapters.discover_sessions("antigravity-cli", location=custom)
    assert [r.path for r in custom_refs] == [custom / "transcript_full.jsonl"]

    # open_store + load_session + import_session end-to-end.
    doc = adapters.load_session("antigravity-cli", uuid_full, location=root)
    assert doc.trajectories[0].session_id == uuid_full
    assert doc.trajectories[0].trajectory.agent.name == "antigravity-cli"
    _assert_valid_doc(tmp_path, doc, "store_loaded")


def test_default_locations_and_multi_surface_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default store scans CLI, App, IDE, and legacy roots and deduplicates by session ID."""
    assert adapters.AntigravityCliAdapter.default_locations == (
        "~/.gemini/antigravity-cli",
        "~/.gemini/antigravity",
        "~/.gemini/antigravity-ide",
        "~/.agy/antigravity-cli",
    )

    minimal_bytes = (FIXTURES / "antigravity_cli" / "minimal.jsonl").read_bytes()
    cli_root = tmp_path / ".gemini" / "antigravity-cli"
    app_root = tmp_path / ".gemini" / "antigravity"
    ide_root = tmp_path / ".gemini" / "antigravity-ide"

    uid_cli = "11111111-1111-1111-1111-111111111111"
    uid_app = "22222222-2222-2222-2222-222222222222"
    uid_ide = "33333333-3333-3333-3333-333333333333"
    for root, uid in ((cli_root, uid_cli), (app_root, uid_app), (ide_root, uid_ide)):
        logs = root / "brain" / uid / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        (logs / "transcript_full.jsonl").write_bytes(minimal_bytes)
    # Duplicate UUID in app_root is deduplicated in favor of the earlier root (cli_root).
    dup_logs = app_root / "brain" / uid_cli / ".system_generated" / "logs"
    dup_logs.mkdir(parents=True)
    (dup_logs / "transcript.jsonl").write_bytes(minimal_bytes)

    monkeypatch.setattr(
        adapters.AntigravityCliAdapter,
        "default_locations",
        (str(cli_root), str(app_root), str(ide_root)),
    )
    refs = adapters.discover_sessions("antigravity-cli")
    by_sid = {r.session_id: r for r in refs}
    assert set(by_sid) == {uid_cli, uid_app, uid_ide}
    assert by_sid[uid_cli].path == (
        cli_root / "brain" / uid_cli / ".system_generated" / "logs" / "transcript_full.jsonl"
    )


def test_system_and_error_message_edge_cases(tmp_path: Path) -> None:
    """SYSTEM_MESSAGE does not steal pending tool calls; ERROR_MESSAGE with DONE is errored."""
    raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:00Z",
            "content": "run check",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:01Z",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo ok"}}],
        },
        {
            "step_index": 2,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:02Z",
            "content": "background notice",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:03Z",
            "exit_code": 0,
            "content": "ok",
        },
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "ERROR_MESSAGE",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:04Z",
            "content": "stream terminated",
        },
    )
    doc = adapters.load_bytes(raw, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc, "sys_err_edge")
    traj = doc.trajectories[0]
    assert traj.trajectory.status == "failed"
    act = traj.steps[1].actions[0]
    assert act.output_text == "ok"
    assert act.errored is False
    assert traj.steps[2].source == "system"
    assert traj.steps[2].message_text == "background notice"
    assert traj.steps[2].error is None
    assert traj.steps[3].source == "system"
    assert traj.steps[3].error is not None
    assert traj.steps[3].error.message == "stream terminated"


def test_generic_dir_multiple_transcripts_and_multiline_legacy_ids(tmp_path: Path) -> None:
    """Generic dirs keep all transcripts with distinct IDs; multiline legacy JSON reads ID."""
    minimal_bytes = (FIXTURES / "antigravity_cli" / "minimal.jsonl").read_bytes()
    custom = tmp_path / "exports"
    for rel in (
        "run-a/transcript_full.jsonl",
        "run-b/.system_generated/logs/transcript_full.jsonl",
        "x/shared/transcript_full.jsonl",
        "y/shared/transcript_full.jsonl",
    ):
        fp = custom / rel
        fp.parent.mkdir(parents=True)
        fp.write_bytes(minimal_bytes)
    refs = adapters.discover_sessions("antigravity-cli", location=custom)
    assert len(refs) == 4
    sids = {r.session_id for r in refs}
    assert "transcript_full" not in sids
    assert {"run-a", "run-b"} <= sids
    assert len(sids) == 4
    loaded = adapters.load_session("antigravity-cli", "run-a", location=custom)
    assert loaded.trajectories[0].session_id == "run-a"

    # Two identically named multiline legacy JSON files (one > 64 KiB) keep embedded sessionIds.
    legacy_root = tmp_path / "legacy"
    p1 = legacy_root / "tmp" / "proj-a" / "chats" / "session-1.json"
    p2 = legacy_root / "tmp" / "proj-b" / "chats" / "session-1.json"
    p1.parent.mkdir(parents=True)
    p2.parent.mkdir(parents=True)
    p1.write_text(
        json.dumps(
            {
                "sessionId": "embedded-multiline-a",
                "messages": [{"type": "user", "content": "hi"}],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    p2.write_text(
        json.dumps(
            {
                "messages": [{"type": "user", "content": "x" * 70_000}],
                "sessionId": "embedded-multiline-b",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    legacy_refs = adapters.discover_sessions("antigravity-cli", location=legacy_root)
    assert {r.session_id: r.path for r in legacy_refs} == {
        "embedded-multiline-a": p1,
        "embedded-multiline-b": p2,
    }


def test_backfilled_action_start_time_clamps_earlier_header_timestamps(tmp_path: Path) -> None:
    """When tool result backfills an untimestamped call, end_time clamps to emitted start_time."""
    raw = _ndjson(
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "content": "run check",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi"}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-10-30T10:00:10Z",
            "exit_code": 0,
            "content": (
                "Created At: 2026-10-30T10:00:01Z\nCompleted At: 2026-10-30T10:00:02Z\nhi\n"
            ),
        },
        # Untimestamped follow-up step must not move backward to the clamped earlier header.
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "Done.",
        },
    )
    doc = adapters.load_bytes(raw, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc, "backfilled_clamp")
    act = doc.trajectories[0].steps[1].actions[0]
    assert act.start_time == "2026-10-30T10:00:10Z"
    assert act.end_time == "2026-10-30T10:00:10Z"
    assert act.output_text == "hi"
    assert doc.trajectories[0].steps[2].start_time == "2026-10-30T10:00:10Z"


def test_legacy_terminal_tool_failure_marks_trajectory_failed(tmp_path: Path) -> None:
    """A legacy session ending in a failed tool call produces trajectory status 'failed'."""
    failed_legacy = json.dumps(
        {
            "sessionId": "legacy-fail-1",
            "messages": [
                {"id": "u1", "type": "user", "timestamp": "2026-10-30T09:00:00Z", "content": "run"},
                {
                    "id": "g1",
                    "type": "gemini",
                    "timestamp": "2026-10-30T09:00:01Z",
                    "model": "gemini-4-neon",
                    "toolCalls": [
                        {
                            "id": "tc1",
                            "name": "run_shell_command",
                            "args": {"command": "false"},
                            "status": "error",
                            "timestamp": "2026-10-30T09:00:02Z",
                            "result": [
                                {"functionResponse": {"response": {"error": "exit status 1"}}}
                            ],
                        }
                    ],
                },
            ],
        }
    )
    doc = adapters.load_bytes(failed_legacy, from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, doc, "legacy_fail")
    traj = doc.trajectories[0]
    assert traj.trajectory.status == "failed"
    assert traj.steps[1].actions[0].errored is True

    # A subsequent recovery message resets trajectory status to completed.
    recovered = json.loads(failed_legacy)
    recovered["messages"].append(
        {
            "id": "g2",
            "type": "gemini",
            "timestamp": "2026-10-30T09:00:03Z",
            "model": "gemini-4-neon",
            "content": "Recovered after command failure.",
        }
    )
    rec_doc = adapters.load_bytes(json.dumps(recovered), from_format="antigravity-cli")
    _assert_valid_doc(tmp_path, rec_doc, "legacy_recovered")
    assert rec_doc.trajectories[0].trajectory.status == "completed"


def test_parser_helpers() -> None:
    """Helper edge cases for USER_REQUEST unwrapping, tool headers, and session ID derivation."""
    assert unwrap_user_request("<USER_REQUEST>\nFix bug\n</USER_REQUEST>") == "Fix bug"
    assert (
        unwrap_user_request("Fix bug\n<ADDITIONAL_METADATA>\nfoo\n</ADDITIONAL_METADATA>")
        == "Fix bug"
    )
    assert unwrap_user_request("plain text") == "plain text"

    created, completed, body = parse_tool_header_timestamps(
        "Created At: 2026-10-30T10:00:00Z\nCompleted At: 2026-10-30T10:00:02Z\n\noutput line"
    )
    assert created == "2026-10-30T10:00:00Z"
    assert completed == "2026-10-30T10:00:02Z"
    assert body == "output line"

    sid = derive_session_id(
        filename="/home/u/.gemini/antigravity-cli/brain/11111111-2222-3333-4444-555555555555/.system_generated/logs/transcript_full.jsonl"
    )
    assert sid == "11111111-2222-3333-4444-555555555555"
    assert derive_session_id(filename="/tmp/session-abc123.jsonl") == "abc123"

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

"""Tests for the ATIF mapper interface, plugin discovery, and built-in adapters."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import adapters
from atif.errors import UnsupportedFormatError
from atif.findings import Severity

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("agent", "fixture_rel"),
    [
        ("claude-code", "claude_code/minimal.jsonl"),
        ("codex", "codex/minimal.jsonl"),
    ],
)
def test_fixture_roundtrip_and_strict_validation(
    tmp_path: Path, agent: str, fixture_rel: str
) -> None:
    """Fixtures detect cleanly, emit valid ``.atif-e.jsonl``, and consolidate cleanly."""
    fixture = FIXTURES / fixture_rel
    assert adapters.detect_mapper(fixture) == agent

    events = adapters.convert_to_events(fixture)
    assert events

    ev_path = tmp_path / f"{agent}.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)

    ev_findings = atif.validate(ev_path)
    ev_errors = [f for f in ev_findings if f.severity == Severity.ERROR]
    assert ev_errors == [], ev_errors

    doc = adapters.convert(fixture)
    assert len(doc.trajectories) == 1
    assert len(doc.trajectories[0].steps) >= 3

    traj_path = tmp_path / f"{agent}.atif.jsonl"
    atif.dump(doc, traj_path)
    traj_findings = atif.validate(traj_path)
    traj_errors = [f for f in traj_findings if f.severity == Severity.ERROR]
    assert traj_errors == [], traj_errors


def test_plugin_entry_point_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Third-party callables registered under ``atif.mappers`` are discovered and invoked."""

    def _custom_convert(raw_data: Any, *, filename: str = "") -> list[dict[str, Any]]:
        _ = (raw_data, filename)
        return [
            {
                "type": "event",
                "trajectory_id": "t-plugin",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"agent": {"name": "terminus-2"}},
                },
            }
        ]

    class _FakeEP:
        name = "terminus-2"
        value = "example_pkg.mapper:convert"
        dist = None

        def load(self) -> Any:
            return _custom_convert

    monkeypatch.setattr(adapters, "_iter_entry_points", lambda: (_FakeEP(),))
    names = {m.name for m in adapters.list_mappers()}
    assert "terminus-2" in names
    assert "claude-code" in names

    events = adapters.convert_to_events("{}", agent="terminus_2", model="gemini-4-neon")
    assert events[0]["event"]["trajectory"]["agent"]["model"] == {"name": "gemini-4-neon"}


def test_unknown_mapper_and_undetectable_input_raise() -> None:
    with pytest.raises(UnsupportedFormatError):
        adapters.get_mapper("does-not-exist")
    with pytest.raises(UnsupportedFormatError):
        adapters.convert_to_events("not a known harness log")


def test_entry_points_registered_in_package_metadata() -> None:
    eps = {ep.name for ep in metadata.entry_points(group=adapters.ENTRY_POINT_GROUP)}
    assert {"claude-code", "codex"} <= eps


def test_discover_sessions_and_canonical_codex_apply_patch(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    log = proj / "s1.jsonl"
    log.write_text("{}", encoding="utf-8")
    found = adapters.discover_sessions("claude-code", roots=(tmp_path,))
    assert len(found) == 1
    assert found[0].path == log

    from atif.adapters._common.canonical import canonicalize_action

    patch = "*** Begin Patch\n*** Add File: foo.py\n+print(1)\n*** End Patch"
    canon = canonicalize_action("apply_patch", {"input": patch})
    assert canon is not None
    assert canon["type"] == "file_write"
    assert canon["file_write"]["path"] == "foo.py"
    assert canon["file_write"]["operation"] == "create"


def test_skill_script_omits_exit_code_and_streaming_feed() -> None:
    """``skill_script`` complies with ATIF v2.0 schema (no ``exit_code``); ``feed()`` streams."""
    from atif.adapters._common.canonical import canonicalize_action

    canon = canonicalize_action(
        "Bash",
        {"command": "python skills/demo/scripts/run.py --flag"},
        cwd="/workspace",
        exit_code=0,
    )
    assert canon is not None
    assert canon["type"] == "skill_script"
    assert "exit_code" not in canon["skill_script"]

    translator = adapters.ClaudeCodeTranslator(session_id="s-stream", trajectory_id="t-stream")
    out1 = translator.feed(
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-10-30T10:00:00Z",
            "message": {"role": "user", "content": "hello"},
        }
    )
    assert any(ev["event"].get("step", {}).get("source") == "user" for ev in out1)

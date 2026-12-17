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

"""Tests for the standalone ``atif`` CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atif.cli import main

FIXTURES = Path(__file__).parent / "adapters" / "fixtures"


def test_cli_agents_and_schema(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["agents", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} >= {"claude-code", "codex", "cursor"}

    assert main(["agents", "claude-code"]) == 0
    assert "Claude Code" in capsys.readouterr().out

    assert main(["schema", "2.0", "--json"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["schema_version"] == "ATIF-v2.0"


def test_cli_convert_validate_inspect_diff_and_consolidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = FIXTURES / "claude_code" / "minimal.jsonl"
    out_traj = tmp_path / "cc.atif.jsonl"
    assert main(["convert", str(cc), "--events", "-o", str(out_traj)]) == 0
    written = capsys.readouterr().out.strip().splitlines()
    assert len(written) == 2
    ev_path = tmp_path / "cc.atif-e.jsonl"
    assert ev_path.exists() and out_traj.exists()

    assert main(["validate", str(out_traj), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert main(["inspect", str(out_traj), "--json"]) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp["trajectories"][0]["agent"] == "claude-code"

    recons = tmp_path / "recons.atif.jsonl"
    assert main(["consolidate", str(ev_path), "-o", str(recons)]) == 0
    capsys.readouterr()
    assert main(["diff", str(out_traj), str(recons), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []

    # Round-trip v2 -> v1 -> v2
    v1_out = tmp_path / "cc.trajectory.json"
    assert main(["convert", str(out_traj), "--to", "v1", "-o", str(v1_out)]) == 0
    capsys.readouterr()
    assert v1_out.exists()
    v2_back = tmp_path / "cc.back.atif.jsonl"
    assert main(["convert", str(v1_out), "-o", str(v2_back)]) == 0
    capsys.readouterr()
    assert v2_back.exists()

    # Non-event input to consolidate fails cleanly.
    assert main(["consolidate", str(out_traj)]) == 2
    capsys.readouterr()


def test_cli_edge_cases(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["schema", "../../etc"]) == 2
    assert main(["convert", "foo.jsonl", "--latest"]) == 2
    capsys.readouterr()

    # Batch directory preserves nested relative paths so identical filenames do not collide.
    cc_text = (FIXTURES / "claude_code" / "minimal.jsonl").read_text(encoding="utf-8")
    in_dir = tmp_path / "in"
    (in_dir / "a").mkdir(parents=True)
    (in_dir / "b").mkdir(parents=True)
    (in_dir / "a" / "session.jsonl").write_text(cc_text, encoding="utf-8")
    (in_dir / "b" / "session.jsonl").write_text(cc_text, encoding="utf-8")
    out_dir = tmp_path / "out"
    assert main(["convert", str(in_dir), "-o", str(out_dir)]) == 0
    capsys.readouterr()
    assert (out_dir / "a" / "session.atif.jsonl").exists()
    assert (out_dir / "b" / "session.atif.jsonl").exists()

    # Native harness log converted directly to ATIF v1.
    direct_v1 = tmp_path / "direct.trajectory.json"
    assert (
        main(
            [
                "convert",
                str(FIXTURES / "claude_code" / "minimal.jsonl"),
                "--to",
                "v1",
                "-o",
                str(direct_v1),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert direct_v1.exists()

    # Batch --to v1 with shared input/output directory preserves existing .atif.jsonl inputs.
    assert main(["convert", str(out_dir), "--to", "v1", "-o", str(out_dir)]) == 0
    capsys.readouterr()
    assert (out_dir / "a" / "session.trajectory.json").exists()
    assert (out_dir / "b" / "session.trajectory.json").exists()

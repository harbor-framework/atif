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

"""Unit tests for the standalone ``atif`` CLI."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import adapters
from atif.adapters import discovery
from atif.adapters.discovery import DiscoveredSession
from atif.cli import main
from atif.errors import MissingExtraError
from atif.findings import Finding, Severity

FIXTURES = Path(__file__).parent / "adapters" / "fixtures"


def _copy_fixture(tmp_path: Path, rel: str, name: str | None = None) -> Path:
    src = FIXTURES / rel
    dst = tmp_path / (name or src.name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())
    return dst


def test_cli_agents_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["agents"]) == 0
    text = capsys.readouterr().out
    assert "claude-code" in text and "codex" in text and "cursor" in text

    assert main(["agents", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} >= {"claude-code", "codex", "cursor"}

    monkeypatch.setattr(adapters, "existing_log_roots", lambda _name: [])
    assert main(["agents", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code" in out and "detected:  none" in out

    monkeypatch.setattr(adapters, "existing_log_roots", lambda _name: [tmp_path])
    assert main(["agents", "claude-code"]) == 0
    assert str(tmp_path) in capsys.readouterr().out

    assert main(["agents", "claude-code", "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["name"] == "claude-code"
    assert detail["existing_roots"] == [str(tmp_path)]

    assert main(["agents", "no-such-agent"]) == 2
    assert "Unknown mapper" in capsys.readouterr().err

    assert main(["schema"]) == 0
    schema_text = capsys.readouterr().out
    assert "ATIF v2.0" in schema_text

    assert main(["schema", "v2.0", "--json"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["schema_version"] == "ATIF-v2.0"
    assert schema["requested"] == "v2.0"

    # Unknown numeric version has no local spec directory and emits JSON metadata.
    assert main(["schema", "9.9"]) == 0
    missing_schema = json.loads(capsys.readouterr().out)
    assert missing_schema["requested"] == "v9.9"
    assert "schemas" not in missing_schema

    assert main(["schema", "../../etc"]) == 2
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])
    assert exc_info.value.code == 0
    assert f"atif {atif.__version__}" in capsys.readouterr().out


def test_cli_sessions_and_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(adapters, "discover_sessions", lambda *_a, **_kw: [])
    assert main(["sessions"]) == 0
    assert "No local sessions found." in capsys.readouterr().out

    assert main(["sessions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert main(["sessions", "unknown-agent"]) == 2
    capsys.readouterr()

    assert main(["convert", "--latest"]) == 2
    assert "No matching local session" in capsys.readouterr().err

    sample = _copy_fixture(tmp_path, "claude_code/minimal.jsonl")
    found = [DiscoveredSession(agent="claude-code", path=sample, mtime=1_700_000_000.0, size=128)]
    seen_calls: list[tuple[str | None, int | None]] = []

    def fake_discover(agent: str | None = None, *, limit: int | None = None) -> list[Any]:
        seen_calls.append((agent, limit))
        return found

    monkeypatch.setattr(adapters, "discover_sessions", fake_discover)
    assert main(["sessions", "claude_code", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "claude-code" in out and str(sample) in out
    assert seen_calls[-1] == ("claude-code", 5)

    assert main(["sessions", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1 and payload[0]["size"] == 128

    latest_out = tmp_path / "latest.atif.jsonl"
    assert main(["convert", "--latest", "--agent", "claude_code", "-o", str(latest_out)]) == 0
    capsys.readouterr()
    assert latest_out.exists()


def test_cli_convert_formats_and_consolidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl")
    out_traj = tmp_path / "cc.atif.jsonl"
    assert (
        main(
            [
                "convert",
                str(cc),
                "--events",
                "--model",
                "gemini-4-neon",
                "--agent-version",
                "1.2.3",
                "-o",
                str(out_traj),
            ]
        )
        == 0
    )
    written = capsys.readouterr().out.strip().splitlines()
    assert len(written) == 2
    ev_path = tmp_path / "cc.atif-e.jsonl"
    assert ev_path.exists() and out_traj.exists()

    # v2_events -> v2_trajectories via convert (and default output path into directory).
    from_ev = tmp_path / "from_ev"
    from_ev.mkdir()
    assert main(["convert", str(ev_path), "-o", str(from_ev)]) == 0
    capsys.readouterr()
    assert (from_ev / "cc.atif.jsonl").exists()

    # v2_events -> v1 directly.
    ev_v1 = tmp_path / "ev.trajectory.json"
    assert main(["convert", str(ev_path), "--to", "v1", "-o", str(ev_v1)]) == 0
    capsys.readouterr()
    assert ev_v1.exists()

    # v2_trajectories same-path no-op vs new-path copy.
    before_bytes = out_traj.read_bytes()
    assert main(["convert", str(out_traj)]) == 0
    assert Path(capsys.readouterr().out.strip()) == out_traj
    assert out_traj.read_bytes() == before_bytes

    copied = tmp_path / "copied.atif.jsonl"
    assert main(["convert", str(out_traj), "-o", str(copied)]) == 0
    capsys.readouterr()
    assert copied.exists()

    # Round-trip v2 -> v1 -> v2 and v1 -> v1.
    v1_out = tmp_path / "cc.trajectory.json"
    assert main(["convert", str(out_traj), "--to", "v1", "-o", str(v1_out)]) == 0
    capsys.readouterr()
    assert v1_out.exists()

    v1_copy = tmp_path / "cc.v1copy.trajectory.json"
    assert main(["convert", str(v1_out), "--to", "v1", "-o", str(v1_copy)]) == 0
    capsys.readouterr()
    assert v1_copy.exists()

    v2_back = tmp_path / "cc.back.atif.jsonl"
    assert main(["convert", str(v1_out), "-o", str(v2_back)]) == 0
    capsys.readouterr()
    assert v2_back.exists()

    # Consolidate default path and --self-contained.
    ev_copy = tmp_path / "solo.atif-e.jsonl"
    ev_copy.write_bytes(ev_path.read_bytes())
    assert main(["consolidate", str(ev_copy), "--self-contained"]) == 0
    capsys.readouterr()
    assert (tmp_path / "solo.atif.jsonl").exists()

    recons = tmp_path / "recons.atif.jsonl"
    assert main(["consolidate", str(ev_path), "-o", str(recons)]) == 0
    capsys.readouterr()
    assert main(["diff", str(out_traj), str(recons), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []

    # Consolidate rejects non-event and missing files.
    assert main(["consolidate", str(out_traj)]) == 2
    assert main(["consolidate", str(tmp_path / "missing.atif-e.jsonl")]) == 2
    capsys.readouterr()

    # Multi-trajectory v1 output naming (.trajectory.json stem, plain stem, default dir, empty).
    v1_items = atif.downgrade_to_v1(atif.load_trajectories(out_traj))
    assert len(v1_items) == 1
    monkeypatch.setattr(atif, "downgrade_to_v1", lambda _doc: [v1_items[0], v1_items[0]])
    assert (
        main(["convert", str(out_traj), "--to", "v1", "-o", str(tmp_path / "m.trajectory.json")])
        == 0
    )
    capsys.readouterr()
    assert (tmp_path / "m.1.trajectory.json").exists()
    assert (tmp_path / "m.2.trajectory.json").exists()

    assert main(["convert", str(out_traj), "--to", "v1", "-o", str(tmp_path / "plain.json")]) == 0
    capsys.readouterr()
    assert (tmp_path / "plain.1.trajectory.json").exists()

    monkeypatch.setattr(atif, "downgrade_to_v1", lambda _doc: [])
    assert main(["convert", str(out_traj), "--to", "v1"]) == 2
    assert "No trajectories found" in capsys.readouterr().err


def test_cli_batch_gzip_and_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["convert"]) == 2
    assert main(["convert", "foo.jsonl", "--latest"]) == 2
    assert main(["convert", str(tmp_path / "does-not-exist.jsonl")]) == 2
    capsys.readouterr()

    # Batch directory preserves nested relative paths, ignores symlinks/non-ATIF files.
    cc_text = (FIXTURES / "claude_code" / "minimal.jsonl").read_text(encoding="utf-8")
    in_dir = tmp_path / "in"
    (in_dir / "a").mkdir(parents=True)
    (in_dir / "b").mkdir(parents=True)
    (in_dir / "a" / "session.jsonl").write_text(cc_text, encoding="utf-8")
    (in_dir / "b" / "session.jsonl").write_text(cc_text, encoding="utf-8")
    (in_dir / "notes.txt").write_text("ignored", encoding="utf-8")
    (in_dir / "random.gz").write_bytes(gzip.compress(b"ignored"))
    (in_dir / "link.jsonl").symlink_to(in_dir / "a" / "session.jsonl")

    # Existing file passed as -o for batch fails with exit 2.
    blocking_file = tmp_path / "not-a-dir"
    blocking_file.write_text("x", encoding="utf-8")
    assert main(["convert", str(in_dir), "-o", str(blocking_file)]) == 2
    capsys.readouterr()

    out_dir = tmp_path / "out"
    assert main(["convert", str(in_dir), "--events", "-o", str(out_dir)]) == 0
    capsys.readouterr()
    assert (out_dir / "a" / "session.atif.jsonl").exists()
    assert (out_dir / "a" / "session.atif-e.jsonl").exists()
    assert (out_dir / "b" / "session.atif.jsonl").exists()
    assert not (out_dir / "link.atif.jsonl").exists()

    # Batch directory discovers .atif.jsonl.gz and .atif-e.jsonl.gz inputs.
    gz_dir = tmp_path / "gz_in"
    gz_dir.mkdir()
    traj_bytes = (out_dir / "a" / "session.atif.jsonl").read_bytes()
    ev_bytes = (out_dir / "a" / "session.atif-e.jsonl").read_bytes()
    (gz_dir / "one.atif.jsonl.gz").write_bytes(gzip.compress(traj_bytes))
    (gz_dir / "two.atif-e.jsonl.gz").write_bytes(gzip.compress(ev_bytes))
    (gz_dir / "other.tar.gz").write_bytes(gzip.compress(b"ignored"))

    gz_out = tmp_path / "gz_out"
    assert main(["convert", str(gz_dir), "-o", str(gz_out)]) == 0
    capsys.readouterr()
    assert (gz_out / "one.atif.jsonl").exists()
    assert (gz_out / "two.atif.jsonl").exists()
    assert not (gz_out / "other.atif.jsonl").exists()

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
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "s.atif.jsonl").write_bytes(traj_bytes)
    assert main(["convert", str(shared), "--to", "v1", "-o", str(shared)]) == 0
    capsys.readouterr()
    assert (shared / "s.trajectory.json").exists()

    # MissingExtraError surfaces as exit status 2 with the cli extra install hint.
    def raise_missing(*_a: Any, **_kw: Any) -> Any:
        raise MissingExtraError(package="pydantic", extra="pydantic")

    monkeypatch.setattr(adapters, "convert_to_events", raise_missing)
    assert main(["convert", str(in_dir / "a" / "session.jsonl")]) == 2
    missing_err = capsys.readouterr().err
    assert "atif[cli]" in missing_err


def test_cli_batch_skips_stray_files_and_trailing_slash_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cc_text = (FIXTURES / "claude_code" / "minimal.jsonl").read_text(encoding="utf-8")
    in_dir = tmp_path / "mixed"
    in_dir.mkdir()
    stray = in_dir / "settings.json"
    stray.write_text('{"permissions": {"allow": ["Bash"]}}', encoding="utf-8")
    (in_dir / "session.jsonl").write_text(cc_text, encoding="utf-8")

    # Auto-detect batch skips stray settings.json, warns with its filename, and converts session.
    auto_out = tmp_path / "auto_out"
    assert main(["convert", str(in_dir), "-o", str(auto_out)]) == 0
    captured = capsys.readouterr()
    assert (auto_out / "session.atif.jsonl").exists()
    assert not (auto_out / "settings.atif.jsonl").exists()
    assert "settings.json" in captured.err

    # Explicit --agent skips stray settings.json instead of emitting header-only ATIF output.
    for agent_name in ("claude-code", "codex", "cursor"):
        agent_out = tmp_path / f"out_{agent_name}"
        assert (
            main(["convert", str(in_dir), "--agent", agent_name, "--events", "-o", str(agent_out)])
            == 0
        )
        captured = capsys.readouterr()
        assert not (agent_out / "settings.atif.jsonl").exists()
        assert not (agent_out / "settings.atif-e.jsonl").exists()
        assert "settings.json" in captured.err
        if agent_name == "claude-code":
            assert (agent_out / "session.atif.jsonl").exists()

    # Batch with only stray files prints a summary and leaves output dir uncreated.
    stray_only = tmp_path / "stray_only"
    stray_only.mkdir()
    (stray_only / "settings.json").write_text('{"permissions": {}}', encoding="utf-8")
    stray_out = tmp_path / "stray_out"
    assert main(["convert", str(stray_only), "-o", str(stray_out)]) == 0
    stray_err = capsys.readouterr().err
    assert "settings.json" in stray_err
    assert "No convertible sessions found" in stray_err
    assert not stray_out.exists()

    # Empty batch directory exits 0 with a message on stderr.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_out = tmp_path / "empty_out"
    assert main(["convert", str(empty_dir), "-o", str(empty_out)]) == 0
    assert "No matching input files found" in capsys.readouterr().err
    assert not empty_out.exists()

    # Unknown --agent still fails immediately in batch mode, even on an empty dir.
    assert main(["convert", str(empty_dir), "--agent", "no-such-agent", "-o", str(empty_out)]) == 2
    assert "Unknown mapper" in capsys.readouterr().err

    # Single-file unrecognized input still exits 2 and names the file.
    assert main(["convert", str(stray)]) == 2
    single_err = capsys.readouterr().err
    assert "settings.json" in single_err

    # Single-file -o newdir/ with a trailing slash creates a directory and writes inside it.
    new_dir = tmp_path / "newdir"
    assert main(["convert", str(in_dir / "session.jsonl"), "-o", f"{new_dir}/"]) == 0
    capsys.readouterr()
    assert new_dir.is_dir()
    assert (new_dir / "session.atif.jsonl").exists()

    # Single-file -o existing_file/ with a trailing slash exits 2.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert main(["convert", str(in_dir / "session.jsonl"), "-o", f"{blocker}/"]) == 2
    assert "must be a directory" in capsys.readouterr().err

    # --events warns when ignored on already-ATIF inputs (.atif.jsonl and .atif-e.jsonl).
    ev_dir = tmp_path / "with_events"
    assert main(["convert", str(in_dir / "session.jsonl"), "--events", "-o", f"{ev_dir}/"]) == 0
    capsys.readouterr()
    for atif_file in (ev_dir / "session.atif.jsonl", ev_dir / "session.atif-e.jsonl"):
        out_copy = tmp_path / f"re_{atif_file.name.replace('.atif-e', '.atif')}"
        assert main(["convert", str(atif_file), "--events", "-o", str(out_copy)]) == 0
        warn_err = capsys.readouterr().err
        assert "--events is ignored" in warn_err
        assert atif_file.name in warn_err


def test_cli_validate_inspect_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc_min.jsonl")
    cx = _copy_fixture(tmp_path, "codex/minimal.jsonl", "cx_min.jsonl")
    cc_atif = tmp_path / "cc.atif.jsonl"
    cx_atif = tmp_path / "cx.atif.jsonl"
    assert main(["convert", str(cc), "-o", str(cc_atif)]) == 0
    assert main(["convert", str(cx), "-o", str(cx_atif)]) == 0
    capsys.readouterr()

    # Validate OK, JSON, missing, warning (+/- --strict), error.
    assert main(["validate", str(cc_atif)]) == 0
    assert "OK:" in capsys.readouterr().out
    assert main(["validate", str(cc_atif), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["validate", str(tmp_path / "missing.atif.jsonl")]) == 2
    capsys.readouterr()

    warn = Finding(rule_id="W001", severity=Severity.WARNING, message="Minor note", line=3)
    err = Finding(rule_id="E001", severity=Severity.ERROR, message="Broken record", line=None)
    monkeypatch.setattr(atif, "validate", lambda _p: [warn])
    assert main(["validate", str(cc_atif)]) == 0
    assert "WARNING [W001]" in capsys.readouterr().out
    assert main(["validate", str(cc_atif), "--strict"]) == 1
    capsys.readouterr()

    monkeypatch.setattr(atif, "validate", lambda _p: [err])
    assert main(["validate", str(cc_atif)]) == 1
    assert "ERROR [E001]" in capsys.readouterr().out

    # Inspect text, JSON, and missing.
    assert main(["inspect", str(cc_atif)]) == 0
    insp_text = capsys.readouterr().out
    assert "agent=claude-code" in insp_text and "tokens=" in insp_text
    assert main(["inspect", str(cc_atif), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["trajectories"][0]["agent"] == "claude-code"
    assert main(["inspect", str(tmp_path / "missing.atif.jsonl")]) == 2
    capsys.readouterr()

    # Diff missing, identical, added/removed, and modified.
    assert main(["diff", str(tmp_path / "missing.atif.jsonl"), str(cc_atif)]) == 2
    assert main(["diff", str(cc_atif), str(tmp_path / "missing.atif.jsonl")]) == 2
    capsys.readouterr()

    assert main(["diff", str(cc_atif), str(cc_atif)]) == 0
    assert "No summary differences." in capsys.readouterr().out

    assert main(["diff", str(cc_atif), str(cx_atif)]) == 0
    diff_text = capsys.readouterr().out
    assert "+ " in diff_text and "- " in diff_text

    # Modified trajectory (same trajectory_id, different status/steps).
    cc_mod = tmp_path / "cc_mod.atif.jsonl"
    assert (
        main(
            [
                "convert",
                str(FIXTURES / "claude_code" / "streaming_parallel.jsonl"),
                "-o",
                str(cc_mod),
            ]
        )
        == 0
    )
    capsys.readouterr()
    cc_tid = json.loads(cc_atif.read_text(encoding="utf-8").splitlines()[0])["meta"]["manifest"][
        "trajectories"
    ][0]["trajectory_id"]
    mod_tid = json.loads(cc_mod.read_text(encoding="utf-8").splitlines()[0])["meta"]["manifest"][
        "trajectories"
    ][0]["trajectory_id"]
    cc_mod.write_text(cc_mod.read_text(encoding="utf-8").replace(mod_tid, cc_tid), encoding="utf-8")
    assert main(["diff", str(cc_atif), str(cc_mod)]) == 0
    assert "~ " in capsys.readouterr().out


def test_cli_convert_latest_repeated_skips_generated_atif(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = tmp_path / "projects" / "repo"
    native = _copy_fixture(proj, "claude_code/minimal.jsonl", "sess.jsonl")
    monkeypatch.setitem(discovery.DEFAULT_LOG_ROOTS, "claude-code", (str(tmp_path),))

    assert main(["convert", "--latest", "--agent", "claude-code", "--events"]) == 0
    capsys.readouterr()
    out_atif = proj / "sess.atif.jsonl"
    out_ev = proj / "sess.atif-e.jsonl"
    assert out_atif.exists() and out_ev.exists()
    first_steps = len(atif.load_trajectories(out_atif).trajectories[0].steps)
    assert first_steps > 0

    # A second consecutive run selects the native session again instead of the newer ATIF output.
    assert main(["convert", "--latest", "--agent", "claude-code"]) == 0
    capsys.readouterr()
    second_steps = len(atif.load_trajectories(out_atif).trajectories[0].steps)
    assert second_steps == first_steps
    assert [s.path for s in discovery.discover_sessions("claude-code", roots=(tmp_path,))] == [
        native
    ]


def test_cli_batch_excludes_nested_output_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logs = tmp_path / "logs"
    _copy_fixture(logs, "claude_code/minimal.jsonl", "session.jsonl")
    nested_out = logs / "out"

    assert main(["convert", str(logs), "-o", str(nested_out)]) == 0
    capsys.readouterr()
    assert (nested_out / "session.atif.jsonl").exists()

    # Running a second time must not re-ingest logs/out/ into logs/out/out/.
    assert main(["convert", str(logs), "-o", str(nested_out)]) == 0
    capsys.readouterr()
    assert not (nested_out / "out").exists()

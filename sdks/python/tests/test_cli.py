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
from atif.adapters import SessionRef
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

    monkeypatch.setattr(adapters, "existing_locations", lambda _store: [])
    assert main(["agents", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code" in out and "detected:  none" in out

    monkeypatch.setattr(adapters, "existing_locations", lambda _store: [tmp_path])
    assert main(["agents", "claude-code"]) == 0
    assert str(tmp_path) in capsys.readouterr().out

    assert main(["agents", "claude-code", "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["name"] == "claude-code"
    assert detail["existing_roots"] == [str(tmp_path)]

    assert main(["agents", "no-such-agent"]) == 2
    assert "Unknown adapter" in capsys.readouterr().err

    assert main(["schema"]) == 0
    schema_text = capsys.readouterr().out
    assert "ATIF v2.0" in schema_text

    assert main(["schema", "v2.0", "--json"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["schema_version"] == "ATIF-v2.0"
    assert schema["requested"] == "v2.0"

    # Unknown numeric version is rejected instead of emitting a broken GitHub link.
    assert main(["schema", "9.9"]) == 2
    assert "Unknown ATIF schema version" in capsys.readouterr().err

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
    found = [
        SessionRef(
            agent="claude-code",
            session_id=sample.stem,
            path=sample,
            modified_at=1_700_000_000.0,
            size=128,
        )
    ]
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

    monkeypatch.setattr(adapters, "iter_events", raise_missing)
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
        expected_rc = 0 if agent_name == "claude-code" else 1
        assert (
            main(["convert", str(in_dir), "--agent", agent_name, "--events", "-o", str(agent_out)])
            == expected_rc
        )
        captured = capsys.readouterr()
        assert not (agent_out / "settings.atif.jsonl").exists()
        assert not (agent_out / "settings.atif-e.jsonl").exists()
        assert "settings.json" not in captured.err
        if agent_name == "claude-code":
            assert (agent_out / "session.atif.jsonl").exists()

    # Batch with only stray files prints a summary, leaves output dir uncreated, and exits 1.
    stray_only = tmp_path / "stray_only"
    stray_only.mkdir()
    (stray_only / "settings.json").write_text('{"permissions": {}}', encoding="utf-8")
    stray_out = tmp_path / "stray_out"
    assert main(["convert", str(stray_only), "-o", str(stray_out)]) == 1
    stray_err = capsys.readouterr().err
    assert "settings.json" in stray_err
    assert "No convertible sessions found" in stray_err
    assert not stray_out.exists()

    # Empty batch directory exits 1 with a message on stderr.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_out = tmp_path / "empty_out"
    assert main(["convert", str(empty_dir), "-o", str(empty_out)]) == 1
    assert "No matching input files found" in capsys.readouterr().err
    assert not empty_out.exists()

    # Unknown --agent still fails immediately in batch mode, even on an empty dir.
    assert main(["convert", str(empty_dir), "--agent", "no-such-agent", "-o", str(empty_out)]) == 2
    assert "Unknown adapter" in capsys.readouterr().err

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

    # --events writes adapter provenance in both .atif-e.jsonl and .atif.jsonl meta headers,
    # and warns when ignored on already-ATIF inputs.
    ev_dir = tmp_path / "with_events"
    assert main(["convert", str(in_dir / "session.jsonl"), "--events", "-o", f"{ev_dir}/"]) == 0
    capsys.readouterr()
    expected_ext = adapters.adapter_meta_extensions("claude-code")
    for atif_file in (ev_dir / "session.atif.jsonl", ev_dir / "session.atif-e.jsonl"):
        first_meta = json.loads(atif_file.read_text(encoding="utf-8").splitlines()[0])
        assert first_meta["meta"]["extensions"] == expected_ext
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
    assert "No differences." in capsys.readouterr().out

    assert main(["diff", str(cc_atif), str(cx_atif)]) == 1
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
    assert main(["diff", str(cc_atif), str(cc_mod)]) == 1
    assert "~ " in capsys.readouterr().out


def test_cli_convert_latest_writes_to_cwd_and_skips_generated_atif(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home_logs = tmp_path / "home_claude"
    proj = home_logs / "projects" / "repo"
    native = _copy_fixture(proj, "claude_code/minimal.jsonl", "sess.jsonl")
    work_dir = tmp_path / "cwd"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    monkeypatch.setattr(adapters.ClaudeCodeStore, "default_locations", (str(home_logs),))
    monkeypatch.setattr(adapters.CodexStore, "default_locations", ())
    monkeypatch.setattr(adapters.CursorStore, "default_locations", ())
    adapters.reset_registry_cache()

    assert main(["convert", "--latest", "--events"]) == 0
    captured = capsys.readouterr()
    assert "detected adapter: claude-code" in captured.err
    # Outputs land in current working directory, leaving the agent log folder untouched.
    out_atif = work_dir / "sess.atif.jsonl"
    out_ev = work_dir / "sess.atif-e.jsonl"
    assert out_atif.exists() and out_ev.exists()
    assert not (proj / "sess.atif.jsonl").exists()
    assert not (proj / "sess.atif-e.jsonl").exists()
    first_steps = len(atif.load_trajectories(out_atif).trajectories[0].steps)
    assert first_steps > 0

    # A second consecutive run selects the native session again and keeps output identical.
    assert main(["convert", "--latest", "--agent", "claude-code"]) == 0
    capsys.readouterr()
    second_steps = len(atif.load_trajectories(out_atif).trajectories[0].steps)
    assert second_steps == first_steps
    assert [s.path for s in adapters.discover_sessions("claude-code", roots=(home_logs,))] == [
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


def test_cli_review_hardening_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc.jsonl")

    # 1. --events -o foo.atif-e.jsonl preserves events stream and writes foo.atif.jsonl separately.
    ev_out = tmp_path / "foo.atif-e.jsonl"
    assert main(["convert", str(cc), "--events", "-o", str(ev_out)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert str(ev_out) in lines and str(tmp_path / "foo.atif.jsonl") in lines
    assert atif.detect_format(ev_out).kind == "v2_events"
    assert atif.detect_format(tmp_path / "foo.atif.jsonl").kind == "v2_trajectories"

    # 2. Failed consolidation leaves no partial .atif-e.jsonl file on disk.
    partial_out = tmp_path / "no_partial.atif.jsonl"
    with monkeypatch.context() as mp:
        mp.setattr(
            adapters,
            "consolidate_events",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                MissingExtraError(package="pydantic", extra="pydantic")
            ),
        )
        assert main(["convert", str(cc), "--events", "-o", str(partial_out)]) == 2
        capsys.readouterr()
    assert not (tmp_path / "no_partial.atif-e.jsonl").exists()
    assert not partial_out.exists()

    # 3. Heuristic detect_format (schema_version=None) falls back for Cursor STS & stray JSONs.
    sts_obj = tmp_path / "cursor_sts.json"
    sts_obj.write_text(
        json.dumps(
            [
                {"type": "session", "agent": "cursor", "id": "sts-cli-1"},
                {
                    "type": "message",
                    "id": "m1",
                    "timestamp": "2026-06-01T10:00:00Z",
                    "message": {"role": "user", "content": "hello"},
                },
            ]
        ),
        encoding="utf-8",
    )
    sts_out = tmp_path / "sts_out.atif.jsonl"
    assert main(["convert", str(sts_obj), "-o", str(sts_out)]) == 0
    capsys.readouterr()
    assert sts_out.exists()

    # Single-object Cursor JSON with "agent" hits detect_format heuristic (schema_version=None)
    # and falls back cleanly to the Cursor adapter instead of crashing with AtifDecodeError.
    single_sts = tmp_path / "single_sts.json"
    single_sts.write_text(
        json.dumps(
            {
                "type": "message",
                "id": "m1",
                "agent": "cursor",
                "timestamp": "2026-06-01T10:00:00Z",
                "message": {"role": "user", "content": "hello single"},
            }
        ),
        encoding="utf-8",
    )
    single_sts_out = tmp_path / "single_sts.atif.jsonl"
    assert main(["convert", str(single_sts), "-o", str(single_sts_out)]) == 0
    capsys.readouterr()
    assert single_sts_out.exists()
    mix_dir = tmp_path / "mix_heuristic"
    mix_dir.mkdir()
    _copy_fixture(mix_dir, "claude_code/minimal.jsonl", "ok.jsonl")
    (mix_dir / "workflow.json").write_text(
        json.dumps({"agent": "ci-bot", "steps": ["lint", "test"]}), encoding="utf-8"
    )
    mix_out = tmp_path / "mix_out"
    assert main(["convert", str(mix_dir), "-o", str(mix_out)]) == 0
    mix_err = capsys.readouterr().err
    assert (mix_out / "ok.atif.jsonl").exists()
    assert not (mix_out / "workflow.atif.jsonl").exists()
    assert "workflow.json" in mix_err

    # 4. .trajectory.json(.gz) suffix stripping, gzip v1 dump, and same-path guard.
    v1_gz = tmp_path / "sample.trajectory.json.gz"
    assert main(["convert", str(tmp_path / "foo.atif.jsonl"), "--to", "v1", "-o", str(v1_gz)]) == 0
    capsys.readouterr()
    assert v1_gz.read_bytes()[:2] == b"\x1f\x8b"  # actually gzip-compressed via atif.dump

    v1_plain = tmp_path / "sample.trajectory.json"
    assert main(["convert", str(v1_gz), "--to", "v1", "-o", str(v1_plain)]) == 0
    capsys.readouterr()
    orig_bytes = v1_plain.read_bytes()
    # Same-path v1 -> v1 is a no-op without lossy round-trip or overwrite.
    assert main(["convert", str(v1_plain), "--to", "v1", "-o", str(v1_plain)]) == 0
    capsys.readouterr()
    assert v1_plain.read_bytes() == orig_bytes
    # Upgrading sample.trajectory.json -> sample.atif.jsonl strips .trajectory.json cleanly.
    v2_from_v1_dir = tmp_path / "v2_from_v1"
    assert main(["convert", str(v1_plain), "-o", f"{v2_from_v1_dir}/"]) == 0
    capsys.readouterr()
    assert (v2_from_v1_dir / "sample.atif.jsonl").exists()
    # Batch directory discovers .trajectory.json.gz.
    v1_gz_dir = tmp_path / "v1_gz_batch"
    v1_gz_dir.mkdir()
    (v1_gz_dir / "run.trajectory.json.gz").write_bytes(v1_gz.read_bytes())
    v1_gz_out = tmp_path / "v1_gz_out"
    assert main(["convert", str(v1_gz_dir), "-o", str(v1_gz_out)]) == 0
    capsys.readouterr()
    assert (v1_gz_out / "run.atif.jsonl").exists()

    # 5. Negative --limit rejected; schema accepts single V2.0 and rejects vvv2.0.
    assert main(["sessions", "--limit", "-1"]) == 2
    assert "--limit" in capsys.readouterr().err
    assert main(["schema", "V2.0", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["requested"] == "v2.0"
    assert main(["schema", "vvv2.0"]) == 2
    capsys.readouterr()

    # 6. Custom plugin log_roots reported as detected in `atif agents <name>`.
    plugin_root = tmp_path / "custom_plugin_logs"
    plugin_root.mkdir()

    class _CustomAdapter:
        info = adapters.AdapterInfo(
            name="custom-plug",
            label="Custom",
            version="1.2.3",
            source="plugin",
        )

        def detect(self, _raw: bytes, *, filename: str | None = None) -> bool:
            del filename
            return False

        def iter_events(
            self, _stream: Any, *, options: adapters.ConvertOptions | None = None
        ) -> Any:
            del options
            return iter(())

    custom_store = adapters.FilesystemSessionStore.for_adapter(
        _CustomAdapter,  # ty: ignore[invalid-argument-type]
        default_locations=(str(plugin_root),),
    )
    monkeypatch.setattr(adapters, "get_adapter", lambda _name: _CustomAdapter())
    monkeypatch.setattr(adapters, "find_session_store", lambda _name: custom_store)
    assert main(["agents", "custom-plug", "--json"]) == 0
    agent_payload = json.loads(capsys.readouterr().out)
    assert agent_payload["existing_roots"] == [str(plugin_root)]


def test_cli_pr24_review_fixes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Covers PR #24 review findings: collision safety, diff content, batch errors, validate."""
    # 1. Harbor 3-file layout: folder convert keeps richer v2 over events/v1 (preserves canonical).
    session = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "session.jsonl")
    assert main(["convert", str(session), "--events"]) == 0
    init_cap = capsys.readouterr()
    assert "detected adapter: claude-code" in init_cap.err

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    v2_file = agent_dir / "trajectory.atif.jsonl"
    ev_file = agent_dir / "trajectory.atif-e.jsonl"
    v2_file.write_bytes((tmp_path / "session.atif.jsonl").read_bytes())
    ev_file.write_bytes((tmp_path / "session.atif-e.jsonl").read_bytes())

    # trajectory.atif.jsonl --to v1 writes trajectory.json (not trajectory.trajectory.json).
    assert main(["convert", str(v2_file), "--to", "v1"]) == 0
    v1_out_line = Path(capsys.readouterr().out.strip())
    assert v1_out_line == agent_dir / "trajectory.json"
    assert v1_out_line.exists()

    orig_v2_bytes = v2_file.read_bytes()
    assert main(["convert", str(agent_dir)]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip().splitlines() == [str(v2_file)]
    assert "keeping richer source" in cap.err
    assert v2_file.read_bytes() == orig_v2_bytes
    doc = atif.load_trajectories(v2_file)
    assert any(a.canonical is not None for s in doc.trajectories[0].steps for a in s.actions)

    # In-place --to v1 refuses to overwrite trajectory.json because it is also a batch input.
    orig_v1_bytes = v1_out_line.read_bytes()
    assert main(["convert", str(agent_dir), "--to", "v1"]) == 1
    refuse_err = capsys.readouterr().err
    assert "Refusing to overwrite input file" in refuse_err
    assert "trajectory.json" in refuse_err
    assert v1_out_line.read_bytes() == orig_v1_bytes

    # 2. `atif diff` detects step content changes even when summary metrics match, and exits 1.
    edited = tmp_path / "edited.atif.jsonl"
    edited.write_text(
        v2_file.read_text(encoding="utf-8").replace("All tests pass.", "Everything is broken."),
        encoding="utf-8",
    )
    assert main(["diff", str(v2_file), str(edited)]) == 1
    diff_out = capsys.readouterr().out
    assert "step 3" in diff_out and "content" in diff_out

    assert main(["diff", str(v2_file), str(edited), "--json"]) == 1
    diff_json = json.loads(capsys.readouterr().out)
    assert diff_json["changes"][0]["changed_steps"] == [{"step_id": 3, "fields": ["content"]}]

    # 3. Folder mode names failing file, converts remaining files, and exits 1.
    mixed = tmp_path / "mixed_err"
    mixed.mkdir()
    _copy_fixture(mixed, "claude_code/minimal.jsonl", "a.jsonl")
    (mixed / "b.json").write_text(
        '{"schema_version": "ATIF-v1.6", "steps": "oops"}', encoding="utf-8"
    )
    _copy_fixture(mixed, "codex/minimal.jsonl", "c.jsonl")
    mixed_out = tmp_path / "mixed_out"
    assert main(["convert", str(mixed), "-o", str(mixed_out)]) == 1
    err_text = capsys.readouterr().err
    assert "b.json" in err_text
    assert "1 file(s) failed to convert." in err_text
    assert (mixed_out / "a.atif.jsonl").exists()
    assert (mixed_out / "c.atif.jsonl").exists()

    # 4. Multi-file `atif validate` works in text and --json modes.
    assert main(["validate", str(mixed_out / "a.atif.jsonl"), str(mixed_out / "c.atif.jsonl")]) == 0
    val_text = capsys.readouterr().out
    assert "OK:" in val_text and "a.atif.jsonl" in val_text and "c.atif.jsonl" in val_text

    assert (
        main(
            [
                "validate",
                str(mixed_out / "a.atif.jsonl"),
                str(mixed_out / "c.atif.jsonl"),
                "--json",
            ]
        )
        == 0
    )
    val_json = json.loads(capsys.readouterr().out)
    assert len(val_json) == 2 and all(entry["findings"] == [] for entry in val_json)

    # 5. Many stray files in a folder produce one concise skip count line instead of N lines.
    noisy = tmp_path / "noisy"
    noisy.mkdir()
    _copy_fixture(noisy, "claude_code/minimal.jsonl", "good.jsonl")
    for idx in range(5):
        (noisy / f"junk_{idx}.json").write_text(f'{{"junk": {idx}}}', encoding="utf-8")
    noisy_out = tmp_path / "noisy_out"
    assert main(["convert", str(noisy), "-o", str(noisy_out)]) == 0
    noisy_err_lines = [line for line in capsys.readouterr().err.splitlines() if "skipped" in line]
    assert len(noisy_err_lines) == 1
    assert "skipped 5" in noisy_err_lines[0]

    # 6. Batch convert delegates to SessionStore.discover() so Claude Code subagents/ are skipped.
    cc_projects = tmp_path / "claude_projects"
    demo_proj = cc_projects / "demo"
    sub_dir = demo_proj / "sess-1" / "subagents"
    sub_dir.mkdir(parents=True)
    _copy_fixture(demo_proj, "claude_code/minimal.jsonl", "sess-1.jsonl")
    _copy_fixture(sub_dir, "claude_code/minimal.jsonl", "agent-a1.jsonl")

    auto_cc_out = tmp_path / "auto_cc_out"
    assert main(["convert", str(cc_projects), "-o", str(auto_cc_out)]) == 0
    capsys.readouterr()
    assert (auto_cc_out / "demo" / "sess-1.atif.jsonl").exists()
    assert not (auto_cc_out / "demo" / "sess-1" / "subagents" / "agent-a1.atif.jsonl").exists()

    explicit_cc_out = tmp_path / "explicit_cc_out"
    assert (
        main(["convert", str(cc_projects), "--agent", "claude-code", "-o", str(explicit_cc_out)])
        == 0
    )
    capsys.readouterr()
    assert (explicit_cc_out / "demo" / "sess-1.atif.jsonl").exists()
    assert not (explicit_cc_out / "demo" / "sess-1" / "subagents" / "agent-a1.atif.jsonl").exists()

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
import io
import json
import os
import stat
import sys
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, ClassVar

import pytest

import atif
from atif import adapters
from atif.adapters import AdapterInfo, ConvertOptions, SessionRef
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


def _set_stdin_bytes(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))


def _make_db_store(
    name: str,
    sessions: dict[str, list[dict[str, Any]]],
    *,
    modified_at: dict[str, float] | None = None,
) -> Any:
    """Build a minimal in-memory DB-backed ``SessionStore`` (``ref.path is None``)."""
    mtimes = modified_at or {}

    class _DbSession:
        def discover(self) -> list[SessionRef]:
            return [
                SessionRef(
                    agent=name,
                    session_id=sid,
                    path=None,
                    modified_at=mtimes.get(sid, 1_700_000_000.0),
                    size=max(len(evts) * 64, 0),
                )
                for sid, evts in sessions.items()
            ]

        def iter_events(
            self, ref: SessionRef, *, options: ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del options
            return iter(sessions[ref.session_id])

        def close(self) -> None:
            return None

    class _DbStore:
        format: ClassVar[str] = name
        info: ClassVar[AdapterInfo] = AdapterInfo(
            format=name,
            label=f"{name} DB",
            version="0.9.0",
            description="Synthetic DB-backed session store",
            source="plugin",
        )
        default_locations: ClassVar[tuple[str, ...]] = ("~/.fake-db/sessions.sqlite",)

        def open(self, location: Any = None) -> AbstractContextManager[_DbSession]:
            del location

            @contextmanager
            def _ctx() -> Generator[_DbSession, None, None]:
                yield _DbSession()

            return _ctx()

    return _DbStore()


def _sample_claude_events() -> list[dict[str, Any]]:
    return list(
        adapters.iter_events(FIXTURES / "claude_code" / "minimal.jsonl", from_format="claude-code")
    )


def test_cli_agents_version_and_no_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["agents"]) == 0
    text = capsys.readouterr().out
    assert (
        "antigravity-cli" in text
        and "claude-code" in text
        and "codex" in text
        and "cursor-cli" in text
        and "opencode" in text
    )

    assert main(["adapters", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["format"] for r in rows} >= {
        "antigravity-cli",
        "claude-code",
        "codex",
        "cursor-cli",
        "opencode",
        "otel",
    }

    monkeypatch.setattr(adapters, "existing_locations", lambda _store: [])
    assert main(["agents", "claude-code"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code" in out and "detected:  none" in out

    monkeypatch.setattr(adapters, "existing_locations", lambda _store: [tmp_path])
    assert main(["agents", "claude-code"]) == 0
    assert str(tmp_path) in capsys.readouterr().out

    assert main(["agents", "claude-code", "--json"]) == 0
    detail = json.loads(capsys.readouterr().out)
    assert detail["format"] == "claude-code"
    assert detail["name"] == "claude-code"
    assert set(detail["capabilities"]) == {"import", "store"}
    assert detail["existing_roots"] == [str(tmp_path)]

    # Custom plugin log_roots reported as detected in `atif agents <name>`.
    plugin_root = tmp_path / "custom_plugin_logs"
    plugin_root.mkdir()

    class _CustomAdapter(adapters.FilesystemSessionMixin):
        format = "custom-plug"
        default_locations = (str(plugin_root),)
        info = AdapterInfo(format="custom-plug", label="Custom", version="1.2.3", source="plugin")

        def import_stream(
            self, _src: Any, _dst: Any, *, options: ConvertOptions | None = None
        ) -> adapters.ConvertResult:
            del options
            return adapters.ConvertResult()

    with monkeypatch.context() as mp:
        mp.setattr(adapters, "get_adapter", lambda _name: _CustomAdapter())
        mp.setattr(adapters, "existing_locations", lambda _store: [plugin_root])
        assert main(["agents", "custom-plug", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["existing_roots"] == [str(plugin_root)]

    # Unknown agent exits 2.
    assert main(["agents", "no-such-agent"]) == 2
    assert "Unknown adapter" in capsys.readouterr().err

    # `schema` subcommand is dropped until schemas are bundled in the wheel.
    with pytest.raises(SystemExit) as schema_exc:
        main(["schema"])
    assert schema_exc.value.code == 2
    capsys.readouterr()

    with pytest.raises(SystemExit) as ver_exc:
        main(["--version"])
    assert ver_exc.value.code == 0
    assert f"atif {atif.__version__}" in capsys.readouterr().out


def test_cli_sessions_prints_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(adapters, "discover_sessions", lambda *_a, **_kw: [])
    assert main(["sessions"]) == 0
    assert "No local sessions found." in capsys.readouterr().out

    assert main(["sessions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert main(["sessions", "unknown-agent"]) == 2
    capsys.readouterr()

    assert main(["sessions", "--limit", "-1"]) == 2
    assert "--limit" in capsys.readouterr().err

    assert main(["convert", "--latest"]) == 2
    assert "no matching local session" in capsys.readouterr().err

    sample = _copy_fixture(tmp_path, "claude_code/minimal.jsonl")
    found = [
        SessionRef(
            agent="claude-code",
            session_id="sess-abc-123",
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
    assert main(["sessions", "--from", "claude_code", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "claude-code" in out and "sess-abc-123" in out and str(sample) in out
    assert seen_calls[-1] == ("claude-code", 5)

    assert main(["sessions", "claude_code", "--limit", "5"]) == 0
    capsys.readouterr()
    assert seen_calls[-1] == ("claude-code", 5)

    assert main(["sessions", "claude-code", "--from", "claude-code"]) == 2
    capsys.readouterr()

    assert main(["sessions", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 1
    assert payload[0]["session_id"] == "sess-abc-123"
    assert payload[0]["size"] == 128


def test_cli_convert_stdout_stdin_and_dual_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "session.jsonl")
    before_files = set(tmp_path.iterdir())

    # Default output goes to stdout; nothing is written beside the input file.
    assert main(["convert", str(cc)]) == 0
    cap = capsys.readouterr()
    assert "detected format: claude-code" in cap.err
    assert set(tmp_path.iterdir()) == before_files
    doc = atif.load_trajectories(io.BytesIO(cap.out.encode("utf-8")))
    assert len(doc.trajectories) == 1
    expected_ext = adapters.adapter_meta_extensions("claude-code")
    first_meta = json.loads(cap.out.splitlines()[0])
    assert first_meta["meta"]["extensions"] == expected_ext

    # Explicit -o FILE + --events-out FILE writes both and keeps stdout empty.
    out_traj = tmp_path / "cc.atif.jsonl"
    out_ev = tmp_path / "cc.atif-e.jsonl"
    assert (
        main(
            [
                "convert",
                str(cc),
                "--model",
                "claude-sonnet-4-5",
                "--agent-version",
                "1.2.3",
                "-o",
                str(out_traj),
                "--events-out",
                str(out_ev),
            ]
        )
        == 0
    )
    cap = capsys.readouterr()
    assert cap.out == ""
    assert out_traj.exists() and out_ev.exists()
    assert atif.detect_format(out_ev).kind == "v2_events"
    assert atif.detect_format(out_traj).kind == "v2_trajectories"
    assert (
        json.loads(out_ev.read_text(encoding="utf-8").splitlines()[0])["meta"]["extensions"]
        == expected_ext
    )

    # --to atif-e@2.0 writes zero-dep .atif-e.jsonl to stdout and -o FILE.
    assert main(["convert", str(cc), "--to", "atif-e@2.0"]) == 0
    ev_stdout = capsys.readouterr().out.encode("utf-8")
    assert atif.detect_format(io.BytesIO(ev_stdout)).kind == "v2_events"

    ev_only = tmp_path / "only.atif-e.jsonl"
    assert main(["convert", str(cc), "--to", "atif-e@2.0", "-o", str(ev_only)]) == 0
    assert capsys.readouterr().out == ""
    assert atif.detect_format(ev_only).kind == "v2_events"

    # `-` reads stdin (auto-detect and explicit --from).
    raw = cc.read_bytes()
    _set_stdin_bytes(monkeypatch, raw)
    assert main(["convert", "-"]) == 0
    cap = capsys.readouterr()
    assert "detected format: claude-code (<stdin>)" in cap.err
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_trajectories"

    _set_stdin_bytes(monkeypatch, raw)
    assert main(["convert", "-", "--from", "claude-code", "--to", "atif-e@2.0"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_events"

    # Failed consolidation leaves no partial --events-out file on disk and exits 1 with cli hint.
    partial_out = tmp_path / "no_partial.atif.jsonl"
    partial_ev = tmp_path / "no_partial.atif-e.jsonl"
    with monkeypatch.context() as mp:
        mp.setattr(
            atif,
            "consolidate",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                MissingExtraError(package="pydantic", extra="pydantic")
            ),
        )
        assert (
            main(["convert", str(cc), "-o", str(partial_out), "--events-out", str(partial_ev)]) == 1
        )
        assert "atif[cli]" in capsys.readouterr().err
    assert not partial_out.exists()
    assert not partial_ev.exists()


def test_cli_convert_session_latest_and_db_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home_logs = tmp_path / "home_claude"
    proj = home_logs / "projects" / "repo"
    native = _copy_fixture(proj, "claude_code/minimal.jsonl", "sess-1.jsonl")
    work_dir = tmp_path / "cwd"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    for info in adapters.list_stores():
        monkeypatch.setattr(type(adapters.get_session_store(info.format)), "default_locations", ())
    monkeypatch.setattr(adapters.ClaudeCodeAdapter, "default_locations", (str(home_logs),))
    adapters.reset_registry_cache()

    # --latest writes to stdout; neither agent log dir nor cwd is modified.
    assert main(["convert", "--latest"]) == 0
    cap = capsys.readouterr()
    assert "detected adapter: claude-code (sess-1)" in cap.err
    assert list(work_dir.iterdir()) == []
    assert list(proj.iterdir()) == [native]
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_trajectories"

    # --session ID --from FORMAT works and rejects missing/unqualified usage.
    assert main(["convert", "--from", "claude-code", "--session", "sess-1"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_trajectories"
    )
    assert main(["convert", "--session", "sess-1"]) == 2
    assert "--session requires --from" in capsys.readouterr().err
    assert main(["convert", "--from", "claude-code", "--session", "does-not-exist"]) == 2
    assert "not found" in capsys.readouterr().err

    # DB-backed SessionStore (ref.path is None) works with --session and --latest.
    events = _sample_claude_events()
    db_store = _make_db_store(
        "fake-db",
        {"row-1": events, "row-2": events},
        modified_at={"row-1": 100.0, "row-2": 200.0},
    )
    from atif.adapters.registry import _DEFAULT_REGISTRY

    _DEFAULT_REGISTRY.register(db_store)
    try:
        assert main(["convert", "--from", "fake-db", "--session", "row-1"]) == 0
        assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
            "v2_trajectories"
        )
        assert main(["convert", "--from", "fake-db", "--latest", "--to", "atif-e@2.0"]) == 0
        assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
            "v2_events"
        )
    finally:
        _DEFAULT_REGISTRY._local.clear()


def test_cli_convert_usage_and_data_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc.jsonl")
    sub_dir = tmp_path / "dir"
    sub_dir.mkdir()

    # Usage errors exit 2.
    assert main(["convert"]) == 2
    assert main(["convert", str(cc), "--latest"]) == 2
    assert main(["convert", str(cc), "--session", "s1", "--from", "claude-code"]) == 2
    assert main(["convert", "--latest", "--session", "s1", "--from", "claude-code"]) == 2
    assert (
        main(["convert", str(cc), "--to", "atif-e@2.0", "--events-out", str(tmp_path / "e")]) == 2
    )
    assert main(["convert", str(tmp_path / "missing.jsonl")]) == 2
    assert main(["convert", str(cc), "--from", "no-such-agent"]) == 2
    assert main(["convert", str(cc), "--to", "no-such-exporter"]) == 2
    assert main(["convert", str(cc), "-o", str(sub_dir)]) == 2
    assert main(["convert", str(cc), "-o", f"{tmp_path / 'newdir'}/"]) == 2
    assert main(["convert", str(cc), "-o", ""]) == 2
    assert main(["convert", str(cc), "-o", str(cc)]) == 2
    assert (
        main(["convert", str(cc), "-o", str(tmp_path / "x"), "--events-out", str(tmp_path / "x")])
        == 2
    )
    capsys.readouterr()

    # Directory input exits 2 and points callers to `atif sync`.
    assert main(["convert", str(sub_dir)]) == 2
    assert "atif sync" in capsys.readouterr().err

    # Unrecognized/corrupt input exits 1.
    stray = tmp_path / "settings.json"
    stray.write_text('{"permissions": {}}', encoding="utf-8")
    assert main(["convert", str(stray)]) == 1
    assert "settings.json" in capsys.readouterr().err


def test_cli_sync_store_resilience_and_db_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc_projects = tmp_path / "claude_projects"
    demo = cc_projects / "demo"
    sub_dir = demo / "sess-1" / "subagents"
    sub_dir.mkdir(parents=True)
    _copy_fixture(demo, "claude_code/minimal.jsonl", "sess-1.jsonl")
    _copy_fixture(cc_projects / "other", "claude_code/minimal.jsonl", "sess-2.jsonl")
    _copy_fixture(sub_dir, "claude_code/minimal.jsonl", "agent-a1.jsonl")
    (demo / "link.jsonl").symlink_to(demo / "sess-1.jsonl")
    (demo / "stray.jsonl").write_text('{"not": "claude"}\n', encoding="utf-8")
    (demo / "notes.txt").write_text("ignored", encoding="utf-8")

    # Sync delegates to SessionStore.discover(), skips subagents/symlinks/stray, preserves subpaths.
    nested_out = cc_projects / "out"
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(cc_projects),
                "--out",
                str(nested_out),
                "--events",
            ]
        )
        == 0
    )
    err = capsys.readouterr().err
    assert "synced 2 session(s)" in err
    assert "skipped 1" in err
    assert (nested_out / "demo" / "sess-1.atif.jsonl").exists()
    assert (nested_out / "demo" / "sess-1.atif-e.jsonl").exists()
    assert (nested_out / "other" / "sess-2.atif.jsonl").exists()
    assert not (nested_out / "demo" / "sess-1" / "subagents").exists()
    assert not (nested_out / "demo" / "link.atif.jsonl").exists()
    assert not (nested_out / "demo" / "stray.atif.jsonl").exists()

    # Re-running excludes nested --out directory (no out/out/).
    assert (
        main(["sync", "--from", "claude-code", "--in", str(cc_projects), "--out", str(nested_out)])
        == 0
    )
    capsys.readouterr()
    assert not (nested_out / "out").exists()

    # --to atif-e@2.0 writes .atif-e.jsonl files only.
    ev_out = tmp_path / "ev_only_out"
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(cc_projects),
                "--out",
                str(ev_out),
                "--to",
                "atif-e@2.0",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (ev_out / "demo" / "sess-1.atif-e.jsonl").exists()
    assert not (ev_out / "demo" / "sess-1.atif.jsonl").exists()

    # Empty dir and stray-only dir exit 1 without creating output dir.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(empty_dir),
                "--out",
                str(tmp_path / "e_out"),
            ]
        )
        == 1
    )
    assert "No matching claude-code sessions" in capsys.readouterr().err

    stray_dir = tmp_path / "stray_only"
    stray_dir.mkdir()
    (stray_dir / "junk.jsonl").write_text('{"junk": 1}\n', encoding="utf-8")
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(stray_dir),
                "--out",
                str(tmp_path / "s_out"),
            ]
        )
        == 1
    )
    capsys.readouterr()

    # Per-session failure logs the failing path, keeps syncing the rest, and exits 1.
    orig_convert = adapters.convert

    def _flaky_convert(source: Any, dest: Any, **kw: Any) -> Any:
        if "sess-2.jsonl" in str(source):
            raise ValueError("boom on sess-2")
        return orig_convert(source, dest, **kw)

    flaky_out = tmp_path / "flaky_out"
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "convert", _flaky_convert)
        assert (
            main(
                [
                    "sync",
                    "--from",
                    "claude-code",
                    "--in",
                    str(cc_projects),
                    "--out",
                    str(flaky_out),
                ]
            )
            == 1
        )
        flaky_err = capsys.readouterr().err
    assert "sess-2.jsonl" in flaky_err and "1 session(s) failed to sync." in flaky_err
    assert (flaky_out / "demo" / "sess-1.atif.jsonl").exists()
    assert not (flaky_out / "other" / "sess-2.atif.jsonl").exists()

    # Usage errors exit 2.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert (
        main(["sync", "--from", "claude-code", "--in", str(cc_projects), "--out", str(blocker)])
        == 2
    )
    assert main(["sync", "--from", "claude-code", "--in", str(cc_projects), "--out", ""]) == 2
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(tmp_path / "nope"),
                "--out",
                str(tmp_path / "o"),
            ]
        )
        == 2
    )
    assert main(["sync", "--from", "no-such-agent", "--out", str(tmp_path / "o")]) == 2
    assert (
        main(
            [
                "sync",
                "--from",
                "claude-code",
                "--in",
                str(cc_projects),
                "--out",
                str(tmp_path / "o"),
                "--to",
                "atif-e@2.0",
                "--events",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # Storeless adapter without --in exits 2.
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "find_session_store", lambda _n: None)
        assert main(["sync", "--from", "claude-code", "--out", str(tmp_path / "o")]) == 2
        assert "no default session store" in capsys.readouterr().err

    # DB-backed store disambiguates colliding sanitized session_ids.
    events = _sample_claude_events()
    db_store = _make_db_store("fake-db", {"a/b": events, "a:b": events})
    from atif.adapters.registry import _DEFAULT_REGISTRY

    _DEFAULT_REGISTRY.register(db_store)
    try:
        db_out = tmp_path / "db_out"
        assert main(["sync", "--from", "fake-db", "--out", str(db_out)]) == 0
        assert "synced 2 session(s)" in capsys.readouterr().err
        assert sorted(p.name for p in db_out.iterdir()) == ["a_b-2.atif.jsonl", "a_b.atif.jsonl"]
    finally:
        _DEFAULT_REGISTRY._local.clear()


def test_cli_convert_atif_roundtrip_gzip_and_numbered_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc.jsonl")

    # End-to-end Unix pipeline: convert --to atif-e@2.0 | convert - | inspect - & validate -
    assert main(["convert", str(cc), "--to", "atif-e@2.0"]) == 0
    ev_bytes = capsys.readouterr().out.encode("utf-8")

    _set_stdin_bytes(monkeypatch, ev_bytes)
    assert main(["convert", "-", "--self-contained"]) == 0
    traj_bytes = capsys.readouterr().out.encode("utf-8")
    assert atif.detect_format(io.BytesIO(traj_bytes)).kind == "v2_trajectories"

    _set_stdin_bytes(monkeypatch, traj_bytes)
    assert main(["inspect", "-", "--json"]) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp["path"] == "<stdin>"
    assert insp["trajectories"][0]["agent"] == "claude-code"

    _set_stdin_bytes(monkeypatch, traj_bytes)
    assert main(["validate", "-", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"files": [{"path": "<stdin>", "findings": []}]}

    # File-based ATIF conversions (v2 -> v1, v1 -> v2, events -> v2, events -> v1, plus .gz).
    v2_file = tmp_path / "cc.atif.jsonl"
    v2_file.write_bytes(traj_bytes)
    ev_file = tmp_path / "cc.atif-e.jsonl"
    ev_file.write_bytes(ev_bytes)

    v1_file = tmp_path / "cc.trajectory.json"
    assert main(["convert", str(v2_file), "--to", "atif@1", "-o", str(v1_file)]) == 0
    assert capsys.readouterr().out == ""
    assert atif.detect_format(v1_file).kind == "v1_trajectory"

    v1_gz = tmp_path / "cc.trajectory.json.gz"
    assert main(["convert", str(v2_file), "--to", "atif@1", "-o", str(v1_gz)]) == 0
    capsys.readouterr()
    assert v1_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(v1_gz).kind == "v1_trajectory"

    # Gzipped v1 -> v2, v2 -> v2.gz, v2.gz -> stdout/plain/gz (no double-gzip).
    from_v1_gz = tmp_path / "from_v1_gz.atif.jsonl"
    assert main(["convert", str(v1_gz), "-o", str(from_v1_gz)]) == 0
    capsys.readouterr()
    assert atif.detect_format(from_v1_gz).kind == "v2_trajectories"

    v2_gz = tmp_path / "cc.atif.jsonl.gz"
    assert main(["convert", str(v2_file), "-o", str(v2_gz)]) == 0
    capsys.readouterr()
    v2_gz_bytes = v2_gz.read_bytes()
    assert v2_gz_bytes[:2] == b"\x1f\x8b"
    # Deterministic gzip header has mtime == 0 at bytes 4..8.
    assert v2_gz_bytes[4:8] == b"\x00\x00\x00\x00"
    assert atif.detect_format(v2_gz).kind == "v2_trajectories"

    assert main(["convert", str(v2_gz)]) == 0
    stdout_from_gz = capsys.readouterr().out.encode("utf-8")
    assert not stdout_from_gz.startswith(b"\x1f\x8b")
    assert atif.detect_format(io.BytesIO(stdout_from_gz)).kind == "v2_trajectories"

    v2_decompressed = tmp_path / "cc.decompressed.atif.jsonl"
    assert main(["convert", str(v2_gz), "-o", str(v2_decompressed)]) == 0
    capsys.readouterr()
    assert not v2_decompressed.read_bytes().startswith(b"\x1f\x8b")
    assert atif.detect_format(v2_decompressed).kind == "v2_trajectories"

    v2_regz = tmp_path / "cc.regz.atif.jsonl.gz"
    assert main(["convert", str(v2_gz), "-o", str(v2_regz)]) == 0
    capsys.readouterr()
    assert v2_regz.read_bytes()[:2] == b"\x1f\x8b"
    assert not gzip.decompress(v2_regz.read_bytes()).startswith(b"\x1f\x8b")

    # Events -> gzip events, gzip events -> v2, and dual output (-o .gz + --events-out .gz).
    ev_gz = tmp_path / "cc.atif-e.jsonl.gz"
    assert main(["convert", str(cc), "--to", "atif-e@2.0", "-o", str(ev_gz)]) == 0
    capsys.readouterr()
    assert ev_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(ev_gz).kind == "v2_events"

    recons = tmp_path / "recons.atif.jsonl"
    assert main(["convert", str(ev_gz), "-o", str(recons)]) == 0
    capsys.readouterr()
    assert atif.detect_format(recons).kind == "v2_trajectories"

    dual_traj_gz = tmp_path / "dual.atif.jsonl.gz"
    dual_ev_gz = tmp_path / "dual.atif-e.jsonl.gz"
    assert main(["convert", str(cc), "-o", str(dual_traj_gz), "--events-out", str(dual_ev_gz)]) == 0
    capsys.readouterr()
    assert dual_traj_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert dual_ev_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(dual_traj_gz).kind == "v2_trajectories"
    assert atif.detect_format(dual_ev_gz).kind == "v2_events"

    # Stdin dual output and single output to .gz files.
    stdin_dual_traj_gz = tmp_path / "stdin_dual.atif.jsonl.gz"
    stdin_dual_ev_gz = tmp_path / "stdin_dual.atif-e.jsonl.gz"
    _set_stdin_bytes(monkeypatch, cc.read_bytes())
    assert (
        main(
            [
                "convert",
                "-",
                "-o",
                str(stdin_dual_traj_gz),
                "--events-out",
                str(stdin_dual_ev_gz),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert stdin_dual_traj_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert stdin_dual_ev_gz.read_bytes()[:2] == b"\x1f\x8b"

    stdin_out_gz = tmp_path / "stdin_only.atif.jsonl.gz"
    _set_stdin_bytes(monkeypatch, cc.read_bytes())
    assert main(["convert", "-", "-o", str(stdin_out_gz)]) == 0
    capsys.readouterr()
    assert stdin_out_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(stdin_out_gz).kind == "v2_trajectories"

    # Single-hop events -> v1 works directly in convert.
    from_ev_v1 = tmp_path / "from_ev.trajectory.json"
    assert main(["convert", str(ev_file), "--to", "atif@1", "-o", str(from_ev_v1)]) == 0
    capsys.readouterr()
    assert atif.detect_format(from_ev_v1).kind == "v1_trajectory"

    # Stdin round-trips (v1 -> v2, v2 -> v1, v1 -> v1, v2 -> v2).
    _set_stdin_bytes(monkeypatch, v1_file.read_bytes())
    assert main(["convert", "-", "--to", "atif@2.0"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_trajectories"
    )
    _set_stdin_bytes(monkeypatch, traj_bytes)
    assert main(["convert", "-", "--to", "atif@1"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v1_trajectory"
    )
    assert main(["convert", str(v1_file), "--to", "atif@1"]) == 0
    capsys.readouterr()
    assert main(["convert", str(v2_file), "--to", "atif@2.0"]) == 0
    capsys.readouterr()

    # Multi-trajectory v2 -> v1 writes numbered files (plain & .gz) with -o and exits 1 without -o.
    v1_items = atif.downgrade_to_v1(atif.load_trajectories(v2_file))
    with monkeypatch.context() as mp:
        mp.setattr(atif, "downgrade_to_v1", lambda _doc, **_kw: [v1_items[0], v1_items[0]])
        assert main(["convert", str(v2_file), "--to", "atif@1"]) == 1
        assert "pass -o FILE" in capsys.readouterr().err
        assert (
            main(
                [
                    "convert",
                    str(v2_file),
                    "--to",
                    "atif@1",
                    "-o",
                    str(tmp_path / "trajectory.json"),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "trajectory.1.json").exists()
        assert (tmp_path / "trajectory.2.json").exists()
        assert (
            main(
                [
                    "convert",
                    str(v2_file),
                    "--to",
                    "atif@1",
                    "-o",
                    str(tmp_path / "trajectory.json.gz"),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "trajectory.1.json.gz").read_bytes()[:2] == b"\x1f\x8b"
        assert (tmp_path / "trajectory.2.json.gz").read_bytes()[:2] == b"\x1f\x8b"
        assert (
            main(
                [
                    "convert",
                    str(v2_file),
                    "--to",
                    "atif@1",
                    "-o",
                    str(tmp_path / "m.trajectory.json"),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "m.1.trajectory.json").exists()
        assert (tmp_path / "m.2.trajectory.json").exists()

        # Stdin multi-trajectory downgrade to numbered files.
        _set_stdin_bytes(monkeypatch, traj_bytes)
        assert (
            main(
                [
                    "convert",
                    "-",
                    "--to",
                    "atif@1",
                    "-o",
                    str(tmp_path / "stdin_m.trajectory.json"),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "stdin_m.1.trajectory.json").exists()
        assert (tmp_path / "stdin_m.2.trajectory.json").exists()

        # DB-backed SessionStore (--session and --latest) + sync multi-trajectory v1 output.
        events = _sample_claude_events()
        db_store = _make_db_store(
            "fake-db-v1",
            {"row-1": events},
            modified_at={"row-1": 100.0},
        )
        from atif.adapters.registry import _DEFAULT_REGISTRY

        _DEFAULT_REGISTRY.register(db_store)
        try:
            assert (
                main(
                    [
                        "convert",
                        "--from",
                        "fake-db-v1",
                        "--session",
                        "row-1",
                        "--to",
                        "atif@1",
                        "-o",
                        str(tmp_path / "sess_v1.trajectory.json"),
                    ]
                )
                == 0
            )
            capsys.readouterr()
            assert (tmp_path / "sess_v1.1.trajectory.json").exists()
            assert (tmp_path / "sess_v1.2.trajectory.json").exists()

            assert (
                main(
                    [
                        "convert",
                        "--from",
                        "fake-db-v1",
                        "--latest",
                        "--to",
                        "atif@1",
                        "-o",
                        str(tmp_path / "latest_v1.trajectory.json.gz"),
                    ]
                )
                == 0
            )
            capsys.readouterr()
            assert (tmp_path / "latest_v1.1.trajectory.json.gz").read_bytes()[:2] == b"\x1f\x8b"
            assert (tmp_path / "latest_v1.2.trajectory.json.gz").read_bytes()[:2] == b"\x1f\x8b"

            sync_v1_out = tmp_path / "sync_v1_out"
            assert (
                main(["sync", "--from", "fake-db-v1", "--to", "atif@1", "--out", str(sync_v1_out)])
                == 0
            )
            capsys.readouterr()
            assert (sync_v1_out / "row-1.1.trajectory.json").exists()
            assert (sync_v1_out / "row-1.2.trajectory.json").exists()
        finally:
            _DEFAULT_REGISTRY._local.clear()

    # Removed commands `migrate` and `consolidate` are rejected by the CLI parser.
    for removed_cmd in ("migrate", "consolidate"):
        with pytest.raises(SystemExit) as exc_info:
            main([removed_cmd, str(v2_file)])
        assert exc_info.value.code == 2
        capsys.readouterr()


def test_cli_validate_inspect_diff_and_broken_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc_min.jsonl")
    cx = _copy_fixture(tmp_path, "codex/minimal.jsonl", "cx_min.jsonl")
    cc_atif = tmp_path / "cc.atif.jsonl"
    cx_atif = tmp_path / "cx.atif.jsonl"
    assert main(["convert", str(cc), "-o", str(cc_atif)]) == 0
    assert main(["convert", str(cx), "-o", str(cx_atif)]) == 0
    capsys.readouterr()

    # Validate single file and multiple files emit the same {"files": [...]} JSON envelope.
    assert main(["validate", str(cc_atif)]) == 0
    assert "OK:" in capsys.readouterr().out
    assert main(["validate", str(cc_atif), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "files": [{"path": str(cc_atif), "findings": []}]
    }
    assert main(["validate", str(cc_atif), str(cx_atif), "--json"]) == 0
    multi = json.loads(capsys.readouterr().out)
    assert [e["path"] for e in multi["files"]] == [str(cc_atif), str(cx_atif)]

    # Validate directory walks ATIF files recursively (incl. .gz/trajectory.json), skips symlinks.
    vdir = tmp_path / "val_dir"
    (vdir / "sub").mkdir(parents=True)
    (vdir / "a.atif.jsonl").write_bytes(cc_atif.read_bytes())
    (vdir / "sub" / "b.atif.jsonl.gz").write_bytes(gzip.compress(cx_atif.read_bytes()))
    (vdir / "ignore.txt").write_text("hi", encoding="utf-8")
    (vdir / "link.atif.jsonl").symlink_to(vdir / "a.atif.jsonl")
    assert main(["validate", str(vdir), "--json"]) == 0
    dir_res = json.loads(capsys.readouterr().out)
    assert sorted(Path(e["path"]).name for e in dir_res["files"]) == [
        "a.atif.jsonl",
        "b.atif.jsonl.gz",
    ]

    # Validate warnings (+/- --strict), errors, and usage errors (exit 2).
    warn = Finding(rule_id="W001", severity=Severity.WARNING, message="Minor note", line=3)
    err = Finding(rule_id="E001", severity=Severity.ERROR, message="Broken record", line=None)
    with monkeypatch.context() as mp:
        mp.setattr(atif, "validate", lambda _p: [warn])
        assert main(["validate", str(cc_atif)]) == 0
        assert "WARNING [W001]" in capsys.readouterr().out
        assert main(["validate", str(cc_atif), "--strict"]) == 1
        capsys.readouterr()
        mp.setattr(atif, "validate", lambda _p: [err])
        assert main(["validate", str(cc_atif)]) == 1
        assert "ERROR [E001]" in capsys.readouterr().out

    empty_dir = tmp_path / "empty_val"
    empty_dir.mkdir()
    assert main(["validate", str(tmp_path / "missing.atif.jsonl")]) == 2
    assert main(["validate", str(empty_dir)]) == 2
    assert main(["validate", "-", "-"]) == 2
    capsys.readouterr()

    # Inspect text, JSON, missing.
    assert main(["inspect", str(cc_atif)]) == 0
    insp_text = capsys.readouterr().out
    assert "agent=claude-code" in insp_text and "tokens=" in insp_text
    assert main(["inspect", str(cc_atif), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["trajectories"][0]["agent"] == "claude-code"
    assert main(["inspect", str(tmp_path / "missing.atif.jsonl")]) == 2
    capsys.readouterr()

    # Diff missing, identical, added/removed, and step-content diff with identical summary.
    assert main(["diff", str(tmp_path / "missing.atif.jsonl"), str(cc_atif)]) == 2
    assert main(["diff", str(cc_atif), str(tmp_path / "missing.atif.jsonl")]) == 2
    capsys.readouterr()
    assert main(["diff", str(cc_atif), str(cc_atif)]) == 0
    assert "No differences." in capsys.readouterr().out
    assert main(["diff", str(cc_atif), str(cx_atif)]) == 1
    diff_text = capsys.readouterr().out
    assert "+ " in diff_text and "- " in diff_text

    edited = tmp_path / "edited.atif.jsonl"
    edited.write_text(
        cc_atif.read_text(encoding="utf-8").replace("All tests pass.", "Everything is broken."),
        encoding="utf-8",
    )
    assert main(["diff", str(cc_atif), str(edited)]) == 1
    assert "step 3" in capsys.readouterr().out
    assert main(["diff", str(cc_atif), str(edited), "--json"]) == 1
    diff_json = json.loads(capsys.readouterr().out)
    assert diff_json["changes"][0]["changed_steps"] == [{"step_id": 3, "fields": ["content"]}]

    # BrokenPipeError exits cleanly with 0 (not 1 via OSError).
    with monkeypatch.context() as mp:
        mp.setattr(
            "atif.cli._write_stdout_bytes",
            lambda _data: (_ for _ in ()).throw(BrokenPipeError("pipe closed")),
        )
        assert main(["convert", str(cc)]) == 0
        capsys.readouterr()

    # Unreadable input exits 2, while output write OSError exits 1.
    with monkeypatch.context() as mp:
        mp.setattr(
            Path,
            "open",
            lambda _self, *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied")),
        )
        assert main(["convert", str(cc)]) == 2
        capsys.readouterr()
    with monkeypatch.context() as mp:
        mp.setattr(
            adapters,
            "convert",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
        )
        assert main(["convert", str(cc), "-o", str(tmp_path / "fail.atif.jsonl")]) == 1
        capsys.readouterr()


def test_cli_review_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover --session @version, agents --json loaded, --events-out, stdin atomic, and umask."""
    from atif.adapters.registry import _DEFAULT_REGISTRY

    # 1. atif agents --json reports loaded=False & capabilities=None for unloaded entry points.
    ep_loaded = {"called": False}

    class _LazyEP:
        name = "lazy-cli-plugin"
        value = "lazy_pkg:adapter"
        dist = SimpleNamespace(version="1.2.3")

        def load(self) -> Any:
            ep_loaded["called"] = True
            raise AssertionError("agents --json must stay lazy")

    with monkeypatch.context() as mp:
        mp.setattr(
            metadata,
            "entry_points",
            lambda *, group="": (_LazyEP(),) if group == adapters.ENTRY_POINT_GROUP else (),
        )
        adapters.reset_registry_cache()
        try:
            assert main(["agents", "--json"]) == 0
            data = {item["name"]: item for item in json.loads(capsys.readouterr().out)}
            assert ep_loaded["called"] is False
            assert data["lazy-cli-plugin"]["loaded"] is False
            assert data["lazy-cli-plugin"]["capabilities"] is None
            assert data["claude-code"]["loaded"] is True
            assert "import" in data["claude-code"]["capabilities"]
        finally:
            mp.setattr(metadata, "entry_points", lambda *, group="": ())
            adapters.reset_registry_cache()

    # 2. --session ID with -o preserves pinned @version on --from.
    session_file = tmp_path / "ver-sess.jsonl"
    session_file.write_text("hi\n", encoding="utf-8")

    class _VersionedStoreAdapter:
        format = "ver-cli"
        emits_format = adapters.ATIF_V2_EVENTS_FORMAT

        def __init__(self, spec: str | None, tag: str) -> None:
            self.supported_versions = spec
            self._tag = tag

        def discover(self, location: Any = None) -> list[SessionRef]:
            del location
            return [SessionRef(agent=self.format, session_id="s-ver", path=session_file)]

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> adapters.ConvertResult:
            del source
            return adapters.write_event_stream(
                destination,
                [
                    {
                        "type": "event",
                        "trajectory_id": f"t-{self._tag}",
                        "event": {
                            "event_id": "e0",
                            "timestamp": "2026-10-30T10:00:00Z",
                            "trajectory": {"agent": {"name": self._tag}},
                        },
                    },
                    {
                        "type": "event",
                        "trajectory_id": f"t-{self._tag}",
                        "event": {
                            "event_id": "e1",
                            "timestamp": "2026-10-30T10:00:01Z",
                            "step": {"source": "user", "content": [{"text": self._tag}]},
                        },
                    },
                ],
                options=options,
            )

    _DEFAULT_REGISTRY.register(_VersionedStoreAdapter(">=1.0,<2.0", "v1"))
    _DEFAULT_REGISTRY.register(_VersionedStoreAdapter(">=2.0,<3.0", "v2"))
    try:
        pinned_out = tmp_path / "pinned.atif.jsonl"
        assert (
            main(
                [
                    "convert",
                    "--from",
                    "ver-cli@1.5",
                    "--session",
                    "s-ver",
                    "-o",
                    str(pinned_out),
                ]
            )
            == 0
        )
        capsys.readouterr()
        doc = atif.load_trajectories(pinned_out)
        assert doc.trajectories[0].trajectory_id == "t-v1"
    finally:
        _DEFAULT_REGISTRY._local.clear()

    # 3. --events-out runs the importer only ONCE (not twice!).
    import_calls = {"count": 0}

    class _CountingImporter:
        format = "once-only"
        emits_format = adapters.ATIF_V2_EVENTS_FORMAT

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> adapters.ConvertResult:
            del source
            import_calls["count"] += 1
            return adapters.write_event_stream(
                destination,
                [
                    {
                        "type": "event",
                        "trajectory_id": "t-once",
                        "event": {
                            "event_id": "e1",
                            "timestamp": "2026-10-30T10:00:00Z",
                            "step": {"source": "user", "content": [{"text": "once"}]},
                        },
                    }
                ],
                options=options,
            )

    _DEFAULT_REGISTRY.register(_CountingImporter())
    try:
        src_once = tmp_path / "once.log"
        src_once.write_text("payload\n", encoding="utf-8")
        once_traj = tmp_path / "once.atif.jsonl"
        once_ev = tmp_path / "once.atif-e.jsonl"
        assert (
            main(
                [
                    "convert",
                    str(src_once),
                    "--from",
                    "once-only",
                    "-o",
                    str(once_traj),
                    "--events-out",
                    str(once_ev),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert import_calls["count"] == 1
        assert once_traj.exists() and once_ev.exists()
    finally:
        _DEFAULT_REGISTRY._local.clear()

    # 4. Stdin -o writes atomically (no truncated file if conversion fails) & respects umask.
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "umask_src.jsonl")
    stdin_fail_out = tmp_path / "stdin_atomic.atif.jsonl"
    _set_stdin_bytes(monkeypatch, b'{"not": "valid claude code"}\n')
    assert main(["convert", "-", "--from", "claude-code", "-o", str(stdin_fail_out)]) == 1
    capsys.readouterr()
    assert not stdin_fail_out.exists()

    old_umask = os.umask(0o022)
    try:
        umask_out = tmp_path / "umask_out.atif.jsonl"
        assert main(["convert", str(cc), "-o", str(umask_out)]) == 0
        capsys.readouterr()
        mode = stat.S_IMODE(umask_out.stat().st_mode)
        assert mode == 0o644
    finally:
        os.umask(old_umask)


def test_session_ref_backing_files_blocks_overwrite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify SessionRef.backing_files / source_files() blocks overwriting in engine and CLI."""
    from atif.adapters.registry import _DEFAULT_REGISTRY
    from atif.cli import _check_ref_sources, _CliUsageError

    session_file = tmp_path / "ses_1.json"
    session_file.write_text('{"id": "ses_1"}\n', encoding="utf-8")
    backing_file = tmp_path / "part_1.json"
    backing_file.write_text("keep-backing", encoding="utf-8")
    db_file = tmp_path / "sessions.db"
    db_file.write_text("keep-db", encoding="utf-8")

    folder_ref = SessionRef(
        agent="backing-test",
        session_id="s-folder",
        path=session_file,
        backing_files=(backing_file,),
    )
    db_ref = SessionRef(
        agent="backing-test",
        session_id="s-db",
        path=None,
        backing_files=(db_file,),
    )
    assert folder_ref.source_files() == (session_file, backing_file)
    assert db_ref.source_files() == (db_file,)

    events = _sample_claude_events()

    class _BackingSession:
        def discover(self) -> list[SessionRef]:
            return [folder_ref, db_ref]

        def iter_events(
            self, ref: SessionRef, *, options: ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del ref, options
            return iter(events)

        def close(self) -> None:
            return None

    class _BackingStore:
        format = "backing-test"
        emits_format = adapters.ATIF_V2_EVENTS_FORMAT

        def open(self, location: Any = None) -> AbstractContextManager[_BackingSession]:
            del location

            @contextmanager
            def _ctx() -> Generator[_BackingSession, None, None]:
                yield _BackingSession()

            return _ctx()

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> adapters.ConvertResult:
            del source
            return adapters.write_event_stream(destination, events, options=options)

    store = _BackingStore()
    with adapters.open_store(store) as opened:
        # Both ref.path (Importer fast path) and ref.path=None must guard backing_files.
        with pytest.raises(ValueError, match="Refusing to overwrite source file"):
            opened.convert(folder_ref, backing_file)
        with pytest.raises(ValueError, match="Refusing to overwrite source file"):
            opened.convert(folder_ref, session_file)
        with pytest.raises(ValueError, match="Refusing to overwrite source file"):
            opened.convert(db_ref, db_file)

    with pytest.raises(_CliUsageError, match="refusing to overwrite input file"):
        _check_ref_sources(folder_ref, backing_file)
    with pytest.raises(_CliUsageError, match="refusing to overwrite input file"):
        _check_ref_sources(db_ref, None, db_file)

    _DEFAULT_REGISTRY.register(store)
    try:
        assert (
            main(
                [
                    "convert",
                    "--from",
                    "backing-test",
                    "--session",
                    "s-folder",
                    "-o",
                    str(backing_file),
                ]
            )
            == 2
        )
        assert "refusing to overwrite input file" in capsys.readouterr().err
        assert (
            main(
                [
                    "convert",
                    "--from",
                    "backing-test",
                    "--session",
                    "s-db",
                    "-o",
                    str(tmp_path / "ok.atif.jsonl"),
                    "--events-out",
                    str(db_file),
                ]
            )
            == 2
        )
        assert "refusing to overwrite input file" in capsys.readouterr().err
    finally:
        _DEFAULT_REGISTRY._local.clear()

    assert backing_file.read_text(encoding="utf-8") == "keep-backing"
    assert db_file.read_text(encoding="utf-8") == "keep-db"

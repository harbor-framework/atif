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
import sys
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, ClassVar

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
        info: ClassVar[AdapterInfo] = AdapterInfo(
            name=name,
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
        adapters.iter_events(FIXTURES / "claude_code" / "minimal.jsonl", agent="claude-code")
    )


def test_cli_agents_version_and_no_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["agents"]) == 0
    text = capsys.readouterr().out
    assert "claude-code" in text and "codex" in text and "cursor" in text

    assert main(["agents", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["name"] for r in rows} >= {"antigravity", "claude-code", "codex", "cursor"}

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

    # Custom plugin log_roots reported as detected in `atif agents <name>`.
    plugin_root = tmp_path / "custom_plugin_logs"
    plugin_root.mkdir()

    class _CustomAdapter:
        info = AdapterInfo(name="custom-plug", label="Custom", version="1.2.3", source="plugin")

        def detect(self, _raw: bytes, *, filename: str | None = None) -> bool:
            del filename
            return False

        def iter_events(self, _stream: Any, *, options: ConvertOptions | None = None) -> Any:
            del options
            return iter(())

    custom_store = adapters.FilesystemSessionStore.for_adapter(
        _CustomAdapter,  # ty: ignore[invalid-argument-type]
        default_locations=(str(plugin_root),),
    )
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "get_adapter", lambda _name: _CustomAdapter())
        mp.setattr(adapters, "find_session_store", lambda _name: custom_store)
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
    assert main(["sessions", "claude_code", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "claude-code" in out and "sess-abc-123" in out and str(sample) in out
    assert seen_calls[-1] == ("claude-code", 5)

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
    assert "detected adapter: claude-code" in cap.err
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

    # --format events writes zero-dep .atif-e.jsonl to stdout and -o FILE.
    assert main(["convert", str(cc), "--format", "events"]) == 0
    ev_stdout = capsys.readouterr().out.encode("utf-8")
    assert atif.detect_format(io.BytesIO(ev_stdout)).kind == "v2_events"

    ev_only = tmp_path / "only.atif-e.jsonl"
    assert main(["convert", str(cc), "--format", "events", "-o", str(ev_only)]) == 0
    assert capsys.readouterr().out == ""
    assert atif.detect_format(ev_only).kind == "v2_events"

    # `-` reads stdin (auto-detect and explicit --agent).
    raw = cc.read_bytes()
    _set_stdin_bytes(monkeypatch, raw)
    assert main(["convert", "-"]) == 0
    cap = capsys.readouterr()
    assert "detected adapter: claude-code (<stdin>)" in cap.err
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_trajectories"

    _set_stdin_bytes(monkeypatch, raw)
    assert main(["convert", "-", "--agent", "claude-code", "--format", "events"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_events"

    # Failed consolidation leaves no partial --events-out file on disk and exits 1 with cli hint.
    partial_out = tmp_path / "no_partial.atif.jsonl"
    partial_ev = tmp_path / "no_partial.atif-e.jsonl"
    with monkeypatch.context() as mp:
        mp.setattr(
            adapters,
            "consolidate_events",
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
        monkeypatch.setattr(type(adapters.get_session_store(info.name)), "default_locations", ())
    monkeypatch.setattr(adapters.ClaudeCodeStore, "default_locations", (str(home_logs),))
    adapters.reset_registry_cache()

    # --latest writes to stdout; neither agent log dir nor cwd is modified.
    assert main(["convert", "--latest"]) == 0
    cap = capsys.readouterr()
    assert "detected adapter: claude-code (sess-1)" in cap.err
    assert list(work_dir.iterdir()) == []
    assert list(proj.iterdir()) == [native]
    assert atif.detect_format(io.BytesIO(cap.out.encode("utf-8"))).kind == "v2_trajectories"

    # --session ID --agent NAME works and rejects missing/unqualified usage.
    assert main(["convert", "--agent", "claude-code", "--session", "sess-1"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_trajectories"
    )
    assert main(["convert", "--session", "sess-1"]) == 2
    assert "--session requires --agent" in capsys.readouterr().err
    assert main(["convert", "--agent", "claude-code", "--session", "does-not-exist"]) == 2
    assert "not found" in capsys.readouterr().err

    # DB-backed SessionStore (ref.path is None) works with --session and --latest.
    events = _sample_claude_events()
    db_store = _make_db_store(
        "fake-db",
        {"row-1": events, "row-2": events},
        modified_at={"row-1": 100.0, "row-2": 200.0},
    )
    orig_find = adapters.find_session_store
    orig_get_store = adapters.get_session_store
    orig_discover = adapters.discover_sessions
    monkeypatch.setattr(
        adapters, "find_session_store", lambda n: db_store if n == "fake-db" else orig_find(n)
    )
    monkeypatch.setattr(
        adapters, "get_session_store", lambda n: db_store if n == "fake-db" else orig_get_store(n)
    )
    monkeypatch.setattr(
        "atif.adapters.registry.get_session_store",
        lambda n: db_store if n == "fake-db" else orig_get_store(n),
    )

    def _fake_discover(agent: str | None = None, **kw: Any) -> list[SessionRef]:
        if agent == "fake-db":
            with db_store.open(kw.get("location")) as sess:
                refs = sorted(sess.discover(), key=lambda r: r.modified_at or 0.0, reverse=True)
            limit = kw.get("limit")
            return refs[:limit] if limit is not None else refs
        return orig_discover(agent, **kw)

    monkeypatch.setattr(adapters, "discover_sessions", _fake_discover)

    assert main(["convert", "--agent", "fake-db", "--session", "row-1"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_trajectories"
    )
    assert main(["convert", "--agent", "fake-db", "--latest", "--format", "events"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_events"
    )


def test_cli_convert_usage_and_data_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc.jsonl")
    sub_dir = tmp_path / "dir"
    sub_dir.mkdir()

    # Usage errors exit 2.
    assert main(["convert"]) == 2
    assert main(["convert", str(cc), "--latest"]) == 2
    assert main(["convert", str(cc), "--session", "s1", "--agent", "claude-code"]) == 2
    assert main(["convert", "--latest", "--session", "s1", "--agent", "claude-code"]) == 2
    assert (
        main(["convert", str(cc), "--format", "events", "--events-out", str(tmp_path / "e")]) == 2
    )
    assert main(["convert", str(tmp_path / "missing.jsonl")]) == 2
    assert main(["convert", str(cc), "--agent", "no-such-agent"]) == 2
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
                "--agent",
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
        main(["sync", "--agent", "claude-code", "--in", str(cc_projects), "--out", str(nested_out)])
        == 0
    )
    capsys.readouterr()
    assert not (nested_out / "out").exists()

    # --format events writes .atif-e.jsonl files only.
    ev_out = tmp_path / "ev_only_out"
    assert (
        main(
            [
                "sync",
                "--agent",
                "claude-code",
                "--in",
                str(cc_projects),
                "--out",
                str(ev_out),
                "--format",
                "events",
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
                "--agent",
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
                "--agent",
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
    orig_iter = adapters.iter_events

    def _flaky_iter(source: Any, **kw: Any) -> Any:
        if "sess-2.jsonl" in str(source):
            raise ValueError("boom on sess-2")
        return orig_iter(source, **kw)

    flaky_out = tmp_path / "flaky_out"
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "iter_events", _flaky_iter)
        assert (
            main(
                [
                    "sync",
                    "--agent",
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
        main(["sync", "--agent", "claude-code", "--in", str(cc_projects), "--out", str(blocker)])
        == 2
    )
    assert main(["sync", "--agent", "claude-code", "--in", str(cc_projects), "--out", ""]) == 2
    assert (
        main(
            [
                "sync",
                "--agent",
                "claude-code",
                "--in",
                str(tmp_path / "nope"),
                "--out",
                str(tmp_path / "o"),
            ]
        )
        == 2
    )
    assert main(["sync", "--agent", "no-such-agent", "--out", str(tmp_path / "o")]) == 2
    assert (
        main(
            [
                "sync",
                "--agent",
                "claude-code",
                "--in",
                str(cc_projects),
                "--out",
                str(tmp_path / "o"),
                "--format",
                "events",
                "--events",
            ]
        )
        == 2
    )
    capsys.readouterr()

    # Storeless adapter without --in exits 2.
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "find_session_store", lambda _n: None)
        assert main(["sync", "--agent", "claude-code", "--out", str(tmp_path / "o")]) == 2
        assert "no default session store" in capsys.readouterr().err

    # DB-backed store disambiguates colliding sanitized session_ids.
    events = _sample_claude_events()
    db_store = _make_db_store("fake-db", {"a/b": events, "a:b": events})
    orig_find = adapters.find_session_store
    orig_get_store = adapters.get_session_store
    monkeypatch.setattr(
        adapters, "find_session_store", lambda n: db_store if n == "fake-db" else orig_find(n)
    )
    monkeypatch.setattr(
        adapters, "get_session_store", lambda n: db_store if n == "fake-db" else orig_get_store(n)
    )
    monkeypatch.setattr(
        "atif.adapters.registry.get_session_store",
        lambda n: db_store if n == "fake-db" else orig_get_store(n),
    )

    def _db_discover(agent: str | None = None, **kw: Any) -> list[SessionRef]:
        del kw
        if agent == "fake-db":
            with db_store.open(None) as sess:
                return sess.discover()
        return []

    monkeypatch.setattr(adapters, "discover_sessions", _db_discover)
    db_out = tmp_path / "db_out"
    assert main(["sync", "--agent", "fake-db", "--out", str(db_out)]) == 0
    assert "synced 2 session(s)" in capsys.readouterr().err
    assert sorted(p.name for p in db_out.iterdir()) == ["a_b-2.atif.jsonl", "a_b.atif.jsonl"]


def test_cli_migrate_consolidate_and_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cc = _copy_fixture(tmp_path, "claude_code/minimal.jsonl", "cc.jsonl")

    # End-to-end Unix pipeline: convert --format events | consolidate - | inspect - & validate -
    assert main(["convert", str(cc), "--format", "events"]) == 0
    ev_bytes = capsys.readouterr().out.encode("utf-8")

    _set_stdin_bytes(monkeypatch, ev_bytes)
    assert main(["consolidate", "-", "--self-contained"]) == 0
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

    # File-based migrate v2 -> v1 -> v2 (plus stdin and gzip v1).
    v2_file = tmp_path / "cc.atif.jsonl"
    v2_file.write_bytes(traj_bytes)
    v1_file = tmp_path / "cc.trajectory.json"
    assert main(["migrate", str(v2_file), "--to", "v1", "-o", str(v1_file)]) == 0
    assert capsys.readouterr().out == ""
    assert atif.detect_format(v1_file).kind == "v1_trajectory"

    v1_gz = tmp_path / "cc.trajectory.json.gz"
    assert main(["migrate", str(v2_file), "--to", "v1", "-o", str(v1_gz)]) == 0
    capsys.readouterr()
    assert v1_gz.read_bytes()[:2] == b"\x1f\x8b"

    # migrate via stdin to stdout (v1 -> v2, v2 -> v1, v1 -> v1, v2 -> v2).
    _set_stdin_bytes(monkeypatch, v1_file.read_bytes())
    assert main(["migrate", "-", "--to", "v2"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v2_trajectories"
    )
    _set_stdin_bytes(monkeypatch, traj_bytes)
    assert main(["migrate", "-", "--to", "v1"]) == 0
    assert atif.detect_format(io.BytesIO(capsys.readouterr().out.encode("utf-8"))).kind == (
        "v1_trajectory"
    )
    assert main(["migrate", str(v1_file), "--to", "v1"]) == 0
    capsys.readouterr()
    assert main(["migrate", str(v2_file), "--to", "v2"]) == 0
    capsys.readouterr()

    # Multi-trajectory v2 -> v1 writes numbered files with -o and exits 1 without -o.
    v1_items = atif.downgrade_to_v1(atif.load_trajectories(v2_file))
    with monkeypatch.context() as mp:
        mp.setattr(atif, "downgrade_to_v1", lambda _doc: [v1_items[0], v1_items[0]])
        assert main(["migrate", str(v2_file), "--to", "v1"]) == 1
        assert "pass -o FILE" in capsys.readouterr().err
        assert (
            main(["migrate", str(v2_file), "--to", "v1", "-o", str(tmp_path / "trajectory.json")])
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "trajectory.1.json").exists()
        assert (tmp_path / "trajectory.2.json").exists()
        assert (
            main(["migrate", str(v2_file), "--to", "v1", "-o", str(tmp_path / "m.trajectory.json")])
            == 0
        )
        capsys.readouterr()
        assert (tmp_path / "m.1.trajectory.json").exists()

    # migrate rejects v2_events and hints `atif consolidate`.
    ev_file = tmp_path / "cc.atif-e.jsonl"
    ev_file.write_bytes(ev_bytes)
    assert main(["migrate", str(ev_file), "--to", "v1"]) == 1
    assert "atif consolidate" in capsys.readouterr().err

    # consolidate file -> -o FILE, rejects non-events (exit 1) and missing (exit 2).
    recons = tmp_path / "recons.atif.jsonl"
    assert main(["consolidate", str(ev_file), "-o", str(recons)]) == 0
    capsys.readouterr()
    assert recons.exists()
    assert main(["consolidate", str(v2_file)]) == 1
    assert main(["consolidate", str(tmp_path / "missing.atif-e.jsonl")]) == 2
    assert main(["consolidate", str(ev_file), "-o", str(ev_file)]) == 2
    assert main(["migrate", str(tmp_path / "missing.atif.jsonl"), "--to", "v1"]) == 2
    assert main(["migrate", str(tmp_path), "--to", "v1"]) == 2
    assert main(["migrate", str(v2_file), "--to", "v2", "-o", str(v2_file)]) == 2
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
            adapters,
            "detect_adapter",
            lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied")),
        )
        assert main(["convert", str(cc)]) == 2
        capsys.readouterr()
    with monkeypatch.context() as mp:
        mp.setattr(
            "atif.cli._write_document",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
        )
        assert main(["convert", str(cc), "-o", str(tmp_path / "fail.atif.jsonl")]) == 1
        capsys.readouterr()

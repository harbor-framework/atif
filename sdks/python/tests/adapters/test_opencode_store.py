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


"""The read-only OpenCode SQLite session store."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import warnings
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from atif import adapters
from atif.adapters.opencode.store import (
    OpenCodeStoreSession,
    _connect_readonly,
    _is_readonly_fs_error,
    resolve_opencode_db_paths,
)
from atif.cli import main
from atif.errors import UnsupportedFormatError

from .helpers_opencode import (
    FIXTURES,
    actions,
    convert,
    fixture,
    load_export,
    make_db,
    split,
    validate,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAEElEQVR4nGP4z8AARwzEcQCukw/x0F8jngAAAABJRU5ErkJggg=="
)
KEPT, DELETED = "ses_d3e7f972bffeSQAl3qK9e51nSp", "ses_d3e7f8963ffeZPkCkYycf5bfBB"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _load(location: Path, tmp_path: Path) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
    with adapters.open_store("opencode", location=location) as store:
        return {
            ref.session_id: split(validate(list(store.iter_events(ref)), tmp_path))
            for ref in store.discover()
        }


@pytest.mark.parametrize(
    ("db_name", "export", "schema"),
    [("v2_rich_db", "rich_session", "v2"), ("v1_rich_db", "v1_export", "v1")],
)
def test_db_matches_export(db_name: str, export: str, schema: str, tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", db_name)
    before = db.read_bytes()
    sessions = _load(db, tmp_path)
    src_id = load_export(export)["info"]["id"]
    traj, steps = sessions[src_id]
    exp_traj, exp_steps = convert(export, tmp_path)
    assert steps == exp_steps
    assert traj["final_metrics"] == exp_traj["final_metrics"]
    assert traj["extensions"]["ai.opencode"]["schema_version"] == schema
    assert traj["extensions"]["ai.opencode"]["source"] == "sqlite_store"
    assert exp_traj["extensions"]["ai.opencode"]["schema_version"] == schema
    assert exp_traj["extensions"]["ai.opencode"]["source"] == "session_export"
    source = load_export(export)
    directory = source["info"].get("directory") or source["info"]["location"]["directory"]
    assert traj["environments"][0]["vcs"] == {"system": "git", "root_dir": directory}
    (child_id,) = set(sessions) - {src_id}
    child = sessions[child_id][0]
    assert child["session_id"] == src_id
    assert child["parent_action_id"] in {a["action_id"] for a in actions(steps)}
    assert db.read_bytes() == before


def test_media_db_matches_export(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    ((traj, steps),) = _load(db, tmp_path).values()
    exp_traj, exp_steps = convert("v2_media", tmp_path)
    assert traj["id"] == exp_traj["id"]
    assert steps == exp_steps
    image = next(c for c in steps[0]["content"] if c["type"] == "image")
    export_image = next(c for c in exp_steps[0]["content"] if c["type"] == "image")
    assert image["source"]["uri"] == export_image["source"]["uri"]


def test_split_and_inline_content_are_merged(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_rich_db")
    src = load_export("rich_session")
    last = next(
        m
        for m in reversed(src["messages"])
        if m.get("type") == "assistant"
        and any(p.get("type") == "text" and p.get("text") for p in m.get("content") or [])
    )
    previous = next(p["text"] for p in last["content"] if p.get("type") == "text" and p.get("text"))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE session_message SET data = json_set(data, '$.content', "
            'json(\'[{"type":"text","text":"inline"}]\')) WHERE id = ?',
            (last["id"],),
        )
        conn.commit()
    _, steps = _load(db, tmp_path)[src["info"]["id"]]
    assert any(
        previous in (c.get("text") or "") and "inline" in (c.get("text") or "")
        for c in steps[-1]["content"]
    )


def test_v2_store_copies_session_version(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_rich_db")
    sessions = _load(db, tmp_path)
    assert sessions
    assert all(traj["agent"]["version"] == "2.6.7" for traj, _ in sessions.values())
    export, _ = convert("rich_session", tmp_path)
    assert "version" not in export["agent"]

    migrated = make_db(tmp_path / "migrated.db", "v2_migrated_db")
    traj, _ = _load(migrated, tmp_path)[KEPT]
    assert traj["agent"]["version"] == "1.19.6"


def test_migrated_v1_sessions_are_not_resurrected(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_migrated_db")
    assert [r.session_id for r in adapters.discover_sessions("opencode", location=db)] == [KEPT]

    def ids(state: str) -> set[str]:
        path = make_db(
            tmp_path / f"{abs(hash(state))}.db",
            "v2_migrated_db",
            f"UPDATE kv SET value = '{state}' WHERE key = 'migration.v1-v2'",
        )
        return {r.session_id for r in adapters.discover_sessions("opencode", location=path)}

    in_progress = make_db(
        tmp_path / "in_progress.db",
        "v2_migrated_db",
        """UPDATE kv SET value = '{"phase":"sessions"}' WHERE key = 'migration.v1-v2'""",
    )
    loaded = _load(in_progress, tmp_path)
    assert loaded[KEPT][0]["extensions"]["ai.opencode"]["schema_version"] == "v2"
    assert loaded[KEPT][0]["extensions"]["ai.opencode"]["source"] == "sqlite_store"
    assert loaded[DELETED][0]["extensions"]["ai.opencode"]["schema_version"] == "v1"
    assert loaded[DELETED][0]["extensions"]["ai.opencode"]["source"] == "sqlite_store"

    assert ids('{"phase":"sessions"}') == {KEPT, DELETED}
    assert ids(f'{{"phase":"sessions","cursor":"{KEPT}"}}') == {KEPT, DELETED}
    assert ids(f'{{"phase":"sessions","cursor":"{DELETED}"}}') == {KEPT}


def test_media_refs_are_hydrated(tmp_path: Path) -> None:
    digest = hashlib.sha256(PNG).hexdigest()
    db = make_db(tmp_path / "store" / "opencode.db", "v2_media_db")

    def media() -> list[dict[str, Any]]:
        ((_, steps),) = _load(db, tmp_path).values()
        return [steps[0]["content"][-1]["source"], actions(steps)[0]["output"][-1]["source"]]

    want = f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    assert all(m.get("uri") == want for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM blob")
        conn.commit()
    assert all(m.get("digest") == f"urn:sha256:{digest}" for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO blob (hash, mime, bytes, data, time_created) "
            "VALUES (?, 'image/png', ?, ?, 1)",
            (digest, len(PNG), PNG),
        )
        conn.commit()
    assert all(m.get("uri") == want for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM blob")
        conn.commit()
    (db.parent / "blobs").mkdir()
    (db.parent / "blobs" / digest).write_bytes(PNG)
    assert all(m.get("uri") == want for m in media())


def test_default_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "xdg" / "opencode"
    db = make_db(data / "opencode.db", "v2_media_db")
    make_db(data / "opencode-next.db", "v2_media_db")
    assert len(adapters.discover_sessions("opencode")) == 1

    custom = make_db(tmp_path / "elsewhere" / "custom.db", "v1_rich_db")
    monkeypatch.setenv("OPENCODE_DB", str(custom))
    assert len(adapters.discover_sessions("opencode")) == 2
    monkeypatch.setenv("OPENCODE_DB", "opencode.db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == [db]
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    assert adapters.discover_sessions("opencode") == []
    monkeypatch.delenv("OPENCODE_DB")
    monkeypatch.delenv("XDG_DATA_HOME")
    home_db = make_db(tmp_path / "home/.local/share/opencode/opencode.db", "v2_media_db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == [home_db]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_unreadable_and_readonly_directories(tmp_path: Path) -> None:
    data = tmp_path / "xdg" / "opencode"
    db = make_db(data / "opencode.db", "v2_media_db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
    data.chmod(0o555)
    try:
        assert len(adapters.discover_sessions("opencode")) == 1
        data.chmod(0)
        with pytest.warns(RuntimeWarning, match="Unable to read OpenCode data directory"):
            assert adapters.discover_sessions("opencode") == []
        assert adapters.discover_sessions("opencode", location=db) == []
    finally:
        data.chmod(0o755)


def test_only_readonly_filesystems_fall_back_to_immutable(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    exc = sqlite3.OperationalError("unable to open database file")
    exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
    assert not _is_readonly_fs_error(exc, db)
    exc.sqlite_errorcode = sqlite3.SQLITE_READONLY_DIRECTORY
    assert _is_readonly_fs_error(exc, db)
    exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
    assert not _is_readonly_fs_error(exc, db)
    with pytest.raises(sqlite3.OperationalError):
        _connect_readonly(tmp_path / "missing.db")


def test_unrelated_inputs_do_not_break_discovery(tmp_path: Path) -> None:
    claude = FIXTURES.parent / "claude_code" / "minimal.jsonl"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert all(r.agent != "opencode" for r in adapters.discover_sessions(location=claude))
        notes = tmp_path / "notes.json"
        notes.write_text('{"a": 1}')
        assert adapters.discover_sessions("opencode", location=notes) == []
        assert all(r.agent != "opencode" for r in adapters.discover_sessions(location=notes))
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE t (x)")
    assert adapters.discover_sessions(location=other) == []
    broken = tmp_path / "broken.db"
    broken.write_bytes(make_db(tmp_path / "ok.db", "v2_media_db").read_bytes()[:100])
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=broken)
    mixed = tmp_path / "mixed"
    make_db(mixed / "opencode.db", "v2_media_db")
    (mixed / "opencode-broken.db").write_bytes(broken.read_bytes())
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=mixed)
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions(location=broken)
    export = tmp_path / "session.json"
    shutil.copy(fixture("minimal"), export)
    assert adapters.discover_sessions("opencode", location=export)


def test_unscoped_discovery_does_not_swallow_unrelated_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")

    def boom(self: OpenCodeStoreSession) -> list[Any]:
        raise ValueError("unrelated store failure")

    monkeypatch.setattr(OpenCodeStoreSession, "discover", boom)
    with pytest.raises(ValueError, match="unrelated store failure"):
        adapters.discover_sessions(location=db)


def test_sessions_without_steps_are_hidden(tmp_path: Path) -> None:
    db = make_db(
        tmp_path / "opencode.db", "v2_media_db", "DELETE FROM session_message WHERE type != 'idle'"
    )
    assert adapters.discover_sessions("opencode", location=db) == []
    empty = make_db(
        tmp_path / "empty.db",
        "v2_media_db",
        "DELETE FROM session_message WHERE type != 'user'",
        "UPDATE session_message SET type = 'system', data = '{}'",
    )
    with adapters.open_store("opencode", location=empty) as store:
        (ref,) = store.discover()
        assert ref.size
        with pytest.raises(UnsupportedFormatError, match="no step or action"):
            list(store.iter_events(ref))


def test_etag_and_lookups(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    with adapters.open_store("opencode", location=db) as store:
        (ref,) = store.discover()
    # A fresh handle resolves refs discovered earlier, as ``atif sync`` does.
    with adapters.open_store("opencode", location=db) as store:
        assert list(store.iter_events(ref))
        bare = adapters.SessionRef(ref.session_id, "opencode")
        assert list(store.iter_events(bare))
        with pytest.raises(FileNotFoundError):
            list(
                store.iter_events(
                    adapters.SessionRef(
                        "ses_none", "opencode", extra={"db_path": "/x.db", "schema": "v2"}
                    )
                )
            )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE session_message SET data = json_set(data, '$.x', 1)")
        conn.commit()
    assert adapters.discover_sessions("opencode", location=db)[0].etag != ref.etag


def test_conversion_never_overwrites_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    before = db.read_bytes()
    monkeypatch.setenv("OPENCODE_DB", str(db))
    with adapters.open_store("opencode") as store:
        (ref,) = store.discover()
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            store.convert(ref, db)
    for target in (db, db.with_name("opencode.db-wal")):
        assert (
            main(["convert", "--from", "opencode", "--session", ref.session_id, "-o", str(target)])
            != 0
        )
        assert main(["convert", "--latest", "--events-out", str(target)]) != 0
    err = capsys.readouterr().err.lower()
    assert err.count("refusing to overwrite") == 4
    out = tmp_path / "out"
    assert main(["sync", "--from", "opencode", "--in", str(db), "--out", str(out)]) == 0
    assert db.read_bytes() == before


def test_export_files_can_be_synced(tmp_path: Path) -> None:
    src = tmp_path / "exports"
    src.mkdir()
    shutil.copy(fixture("minimal"), src / "one.json")
    shutil.copy(fixture("run_json"), src)
    (src / "notes.json").write_text('{"a": 1}')
    refs = adapters.discover_sessions("opencode", location=src)
    assert sorted(r.session_id for r in refs) == ["one", "run_json"]
    with adapters.open_store("opencode", location=src / "one.json") as store:
        (ref,) = store.discover()
        assert list(store.iter_events(ref))
    out = tmp_path / "out"
    assert main(["sync", "--from", "opencode", "--in", str(src), "--out", str(out)]) == 0
    assert len(list(out.iterdir())) == 2


def test_duplicate_sessions_prefer_the_newest(tmp_path: Path) -> None:
    old = make_db(tmp_path / "old.db", "v2_media_db")
    new = make_db(
        tmp_path / "new.db", "v2_media_db", "UPDATE session_v2 SET time_updated = time_updated + 1"
    )
    session = OpenCodeStoreSession([old, new])
    try:
        (ref,) = session.discover()
    finally:
        session.close()
    assert ref.extra["db_path"] == str(new.resolve())


def test_corrupt_database_and_wal_snapshot(tmp_path: Path) -> None:
    db = make_db(tmp_path / "corrupt.db", "v2_media_db")
    raw = bytearray(db.read_bytes())
    page = int.from_bytes(raw[16:18], "big")
    page = 65536 if page == 1 else page
    with closing(sqlite3.connect(db)) as conn:
        root = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'session_v2'"
        ).fetchone()[0]
    raw[(root - 1) * page : root * page] = b"\xff" * page
    db.write_bytes(raw)
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=db)

    wal = make_db(tmp_path / "wal" / "opencode.db", "v2_media_db")
    with closing(sqlite3.connect(wal, isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "UPDATE session_part SET data = ? WHERE type = 'text'",
            ('{"type":"text","text":"committed wal frame"}',),
        )
        assert wal.with_name("opencode.db-wal").stat().st_size > 0
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE session_v2 SET title = 'Uncommitted'")
        writer.execute(
            "UPDATE session_part SET data = ? WHERE type = 'text'",
            ('{"type":"text","text":"uncommitted dirty"}',),
        )
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                with adapters.open_store("opencode", location=wal) as store:
                    (ref,) = store.discover()
                    dumped = json.dumps(list(store.iter_events(ref)))
            assert not caught
            assert ref.session_id == "ses_d3e8ac9beffem6p7WeFgINc171"
            assert "committed wal frame" in dumped
            assert "uncommitted dirty" not in dumped
        finally:
            writer.execute("ROLLBACK")


def test_db_fork_and_share_fields(tmp_path: Path) -> None:
    fork = make_db(
        tmp_path / "fork.db",
        "v2_media_db",
        """UPDATE session_v2 SET fork_session_id = 'ses_src',
           fork_boundary = '{"type":"through","messageID":"msg_x"}'""",
    )
    ((traj, steps),) = _load(fork, tmp_path).values()
    assert traj["parent_trajectory_id"] == "ses_src"
    assert traj["parent_reason"] == "fork"
    assert all(step.get("original_trajectory_reason") != "fork" for step in steps)
    copied = make_db(
        tmp_path / "copied.db",
        "v2_media_db",
        """UPDATE session_v2 SET fork_session_id = 'ses_src',
           fork_boundary = '{"type":"through","messageID":"msg_x"}',
           time_created = time_created + 100000""",
    )
    ((copied_traj, copied_steps),) = _load(copied, tmp_path).values()
    assert copied_traj["parent_trajectory_id"] == "ses_src"
    assert copied_steps
    assert all(step.get("original_trajectory_id") == "ses_src" for step in copied_steps)
    assert all(step.get("original_trajectory_reason") == "fork" for step in copied_steps)
    shared = make_db(tmp_path / "s.db", "v1_rich_db", "UPDATE session SET share_url = 'https://s'")
    trajs = [t for t, _ in _load(shared, tmp_path).values()]
    assert trajs[0]["extensions"]["ai.opencode"]["share_url"] == "https://s"


def _write_storage_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


_V1165_SESSION_KEYS = frozenset(
    {
        "id",
        "slug",
        "projectID",
        "directory",
        "parentID",
        "summary",
        "share",
        "title",
        "version",
        "time",
        "permission",
        "revert",
    }
)


def _write_constructed_folder_tree(
    root: Path, export_name: str, *, project_id: str | None = None
) -> Path:
    """Project a V1 export onto OpenCode v1.1.65 ``storage/`` JSON records."""
    export = load_export(export_name)
    raw_info = export["info"]
    pid = project_id or raw_info["projectID"]
    info = {k: v for k, v in raw_info.items() if k in _V1165_SESSION_KEYS}
    info["projectID"] = pid
    storage = root / "storage"
    _write_storage_json(storage / "session" / pid / f"{info['id']}.json", info)
    _write_storage_json(
        storage / "project" / f"{pid}.json",
        {"id": pid, "worktree": info.get("directory", ""), "time": info["time"], "sandboxes": []},
    )
    for message in export["messages"]:
        msg = dict(message["info"])
        if msg.get("role") == "user" and isinstance(msg.get("model"), dict):
            msg["model"] = {k: v for k, v in msg["model"].items() if k in ("providerID", "modelID")}
        _write_storage_json(storage / "message" / info["id"] / f"{msg['id']}.json", msg)
        for part in message["parts"]:
            stored = {
                k: v
                for k, v in part.items()
                if not (part.get("type") == "file" and k == "synthetic")
            }
            _write_storage_json(storage / "part" / msg["id"] / f"{part['id']}.json", stored)
    return storage


def test_constructed_folder_tree_matches_v1_export(tmp_path: Path) -> None:
    storage = _write_constructed_folder_tree(tmp_path / "data", "v1_export")
    info = load_export("v1_export")["info"]
    loaded = _load(storage, tmp_path)
    export_traj, export_steps = convert("v1_export", tmp_path)
    db_sessions = _load(make_db(tmp_path / "v1.db", "v1_rich_db"), tmp_path)
    db_traj, db_steps = db_sessions[info["id"]]
    ((traj, steps),) = loaded.values()
    assert traj["id"] == export_traj["id"] == db_traj["id"]
    assert [s.get("source") for s in steps] == [s.get("source") for s in export_steps]
    # v1.1.65 projection strips v1.19's file.synthetic on steps 0-1; remaining steps match.
    assert steps[2:] == export_steps[2:] == db_steps[2:]
    assert export_steps == db_steps
    assert traj["final_metrics"] == export_traj["final_metrics"] == db_traj["final_metrics"]
    assert traj["extensions"]["ai.opencode"]["source"] == "json_store"
    assert db_traj["extensions"]["ai.opencode"]["source"] == "sqlite_store"
    assert export_traj["extensions"]["ai.opencode"]["source"] == "session_export"
    assert traj["extensions"]["ai.opencode"]["schema_version"] == "v1"
    # On v1_legacy (no v1.19 synthetic file parts), json_store matches session_export 100%.
    legacy_storage = _write_constructed_folder_tree(tmp_path / "legacy_data", "v1_legacy")
    ((legacy_traj, legacy_steps),) = _load(legacy_storage, tmp_path).values()
    legacy_exp_traj, legacy_exp_steps = convert("v1_legacy", tmp_path)
    assert legacy_steps == legacy_exp_steps
    assert legacy_traj["final_metrics"] == legacy_exp_traj["final_metrics"]
    session_path = storage / "session" / info["projectID"] / f"{info['id']}.json"
    stored_session = json.loads(session_path.read_text(encoding="utf-8"))
    assert not {"path", "agent", "model", "cost", "tokens", "workspaceID", "metadata"} & set(
        stored_session
    )
    with adapters.open_store("opencode", location=session_path) as store:
        (ref,) = store.discover()
        assert ref.session_id == export_traj["id"]
        assert list(store.iter_events(ref))
    raw = session_path.read_bytes()
    assert adapters.detect_adapter_bytes(raw, filename=str(session_path)) == "opencode"
    converted = validate(list(adapters.iter_events(session_path, from_format="opencode")), tmp_path)
    assert split(converted)[0]["id"] == export_traj["id"]


def test_folder_session_json_without_tree_is_rejected(tmp_path: Path) -> None:
    info = load_export("v1_legacy")["info"]
    raw = json.dumps(info).encode()
    assert adapters.detect_adapter_bytes(raw) == "opencode"
    with pytest.raises(UnsupportedFormatError, match="storage/session"):
        list(adapters.iter_events_bytes(raw, from_format="opencode"))
    lone = tmp_path / "ses.json"
    lone.write_bytes(raw)
    with pytest.raises(UnsupportedFormatError, match="storage/session"):
        list(adapters.iter_events_bytes(lone.read_bytes(), from_format="opencode"))


def test_default_discovery_reads_folder_storage_without_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "xdg" / "opencode"
    _write_constructed_folder_tree(data, "v1_legacy")
    refs = adapters.discover_sessions("opencode")
    assert [ref.extra.get("schema") for ref in refs] == ["folder"]
    monkeypatch.setenv("OPENCODE_DB", str(make_db(tmp_path / "ext.db", "v2_media_db")))
    assert all(r.extra.get("schema") != "folder" for r in adapters.discover_sessions("opencode"))


def test_folder_safety_and_migrated_suppression(tmp_path: Path) -> None:
    root = tmp_path / "data"
    storage = _write_constructed_folder_tree(root, "v1_legacy")
    (root / "exports").mkdir()
    (root / "notes.txt").write_text("hi")
    db = make_db(root / "opencode.db", "v1_rich_db")
    for target in (root / "exports", root / "notes.txt"):
        assert adapters.discover_sessions("opencode", location=target) == []
    db_refs = adapters.discover_sessions("opencode", location=db)
    assert db_refs and all(r.extra.get("schema") != "folder" for r in db_refs)
    # Leftover storage/ next to opencode.db is suppressed unless passed explicitly.
    assert all(
        r.extra.get("schema") != "folder"
        for r in adapters.discover_sessions("opencode", location=root)
    )
    assert adapters.discover_sessions("opencode", location=storage)
    # Symlinked project directory is skipped.
    if os.name != "nt":
        real_proj = tmp_path / "outside_proj"
        shutil.copytree(
            storage / "session" / load_export("v1_legacy")["info"]["projectID"], real_proj
        )
        sym = storage / "session" / "sym_proj"
        sym.symlink_to(real_proj, target_is_directory=True)
        (sym / "ses_sym.json").write_text(json.dumps(load_export("v1_legacy")["info"]))
        assert all(
            "sym_proj" not in str(r.path)
            for r in adapters.discover_sessions("opencode", location=storage)
        )


def test_folder_edge_cases_and_overwrite_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    storage = _write_constructed_folder_tree(root, "v1_legacy", project_id="proj_old")
    info = load_export("v1_legacy")["info"]
    sid = info["id"]
    # Duplicate session_id across project dirs loads newest ref.path.
    newer = {
        **{k: v for k, v in info.items() if k in _V1165_SESSION_KEYS},
        "projectID": "proj_new",
        "title": "Newer Title",
        "time": {**info["time"], "updated": info["time"]["updated"] + 5000},
    }
    _write_storage_json(storage / "session" / "proj_new" / f"{sid}.json", newer)
    _write_storage_json(storage / "share" / f"{sid}.json", {"url": "https://share.example/s"})
    # Mixed int/str time.created sorts cleanly.
    msgs = sorted((storage / "message" / sid).glob("*.json"))
    first_msg = json.loads(msgs[0].read_text(encoding="utf-8"))
    first_msg["time"] = {"created": "2026-01-01T00:00:00Z"}
    msgs[0].write_text(json.dumps(first_msg), encoding="utf-8")
    with adapters.open_store("opencode", location=storage) as store:
        (ref,) = store.discover()
        assert ref.path is not None and ref.path.parent.name == "proj_new"
        traj, _ = split(validate(list(store.iter_events(ref)), tmp_path))
        assert traj["title"] == "Newer Title"
        assert traj["extensions"]["ai.opencode"]["schema_version"] == "v1"
        assert traj["extensions"]["ai.opencode"]["source"] == "json_store"
        assert traj["extensions"]["ai.opencode"]["share_url"] == "https://share.example/s"
        msg_file = next(p for p in ref.backing_files if p.parent.parent.name == "message")
        part_file = next(p for p in ref.backing_files if p.parent.parent.name == "part")
        before_part = part_file.read_bytes()
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            store.convert(ref, msg_file)
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            adapters.convert(ref.path, part_file, from_format="opencode")
        assert main(["convert", str(ref.path), "--from", "opencode", "-o", str(part_file)]) != 0
        assert (
            main(["convert", str(ref.path), "--from", "opencode", "--events-out", str(part_file)])
            != 0
        )
        assert capsys.readouterr().err.lower().count("refusing to overwrite") == 2
        assert part_file.read_bytes() == before_part
        proj_file = storage / "project" / "proj_old.json"
        _write_storage_json(
            storage / "project" / "proj_new.json", {"id": "proj_new", "worktree": "/w"}
        )
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            adapters.convert(
                ref.path, storage / "project" / "proj_new.json", from_format="opencode"
            )
        assert proj_file.exists()


def test_folder_traversal_symlinks_child_parent_action_and_upper_suffix(tmp_path: Path) -> None:
    # projectID traversal and symlinked storage/part or storage/share must not escape storage/.
    outside = tmp_path / "outside_proj.json"
    _write_storage_json(outside, {"id": "outside", "worktree": "/leaked", "vcs": "git"})
    storage = _write_constructed_folder_tree(tmp_path / "sec", "v1_legacy", project_id="proj_a")
    sid = load_export("v1_legacy")["info"]["id"]
    sess_file = storage / "session" / "proj_a" / f"{sid}.json"
    sess_data = json.loads(sess_file.read_text(encoding="utf-8"))
    sess_data["projectID"] = "../../outside_proj"
    sess_file.write_text(json.dumps(sess_data), encoding="utf-8")
    if hasattr(os, "symlink"):
        ext_share = tmp_path / "ext_share"
        ext_share.mkdir()
        _write_storage_json(ext_share / f"{sid}.json", {"url": "https://leaked.example"})
        (storage / "share").symlink_to(ext_share, target_is_directory=True)
        shutil.rmtree(storage / "part")
        ext_part = tmp_path / "ext_part"
        ext_part.mkdir()
        (storage / "part").symlink_to(ext_part, target_is_directory=True)
    with adapters.open_store("opencode", location=storage) as store:
        (ref,) = store.discover()
        traj, _ = split(validate(list(store.iter_events(ref)), tmp_path))
        assert "vcs" not in (traj.get("environments") or [{}])[0]
        assert "share_url" not in traj["extensions"]["ai.opencode"]

    # Folder child subagent preserves parent_action_id across load, store.convert, and convert.
    sub_root = tmp_path / "sub"
    sub_storage = _write_constructed_folder_tree(sub_root, "v1_export")
    _write_constructed_folder_tree(sub_root, "v1_child")
    child_info = load_export("v1_child")["info"]
    child_id = child_info["id"]
    child_path = sub_storage / "session" / child_info["projectID"] / f"{child_id}.json"
    with adapters.open_store("opencode", location=sub_storage) as store:
        refs = {r.session_id: r for r in store.discover()}
        loaded_child, _ = split(validate(list(store.iter_events(refs[child_id])), tmp_path))
        expected_action = loaded_child["parent_action_id"]
        assert expected_action
        out_store = tmp_path / "child_store.atif.jsonl"
        store.convert(refs[child_id], out_store)
        conv_store, _ = split(
            [
                json.loads(ln)
                for ln in out_store.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
        )
        assert conv_store["parent_action_id"] == expected_action
    out_direct = tmp_path / "child_direct.atif.jsonl"
    adapters.convert(child_path, out_direct, from_format="opencode")
    conv_direct, _ = split(
        [json.loads(ln) for ln in out_direct.read_text(encoding="utf-8").splitlines() if ln.strip()]
    )
    assert conv_direct["parent_action_id"] == expected_action

    # Uppercase SQLite extension is discovered.
    upper_dir = tmp_path / "upper"
    upper_db = make_db(upper_dir / "OPEN.SQLITE3", "v2_media_db")
    assert [
        r.extra["db_path"] for r in adapters.discover_sessions("opencode", location=upper_dir)
    ] == [str(upper_db.resolve())]


def test_sqlite_null_fork_boundary_suffix_and_no_rediscover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fork_db = make_db(
        tmp_path / "fork.sqlite3",
        "v2_media_db",
        "UPDATE session_v2 SET fork_session_id = 'ses_src', fork_boundary = NULL",
    )
    refs = adapters.discover_sessions("opencode", location=tmp_path)
    assert [r.extra["db_path"] for r in refs] == [str(fork_db.resolve())]
    with adapters.open_store("opencode", location=fork_db) as store:
        (ref,) = store.discover()
        calls = 0
        orig = store.discover

        def _count() -> list[Any]:
            nonlocal calls
            calls += 1
            return orig()

        monkeypatch.setattr(store, "discover", _count)
        traj, _ = split(validate(list(store.iter_events(ref)), tmp_path))
        assert calls == 0
        assert traj["parent_trajectory_id"] == "ses_src"
        assert traj["parent_reason"] == "fork"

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

"""Companion SQLite security hardening tests for the Antigravity adapter."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from atif.adapters.antigravity import companion as ag_companion
from atif.adapters.antigravity.runner import translate_antigravity
from atif.v2 import AtifTrajectoriesDocument

_TID = "12345678-1234-4123-8123-123456789abc"


def _proto_varint(value: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            buf.append(chunk | 0x80)
        else:
            buf.append(chunk)
            break
    return bytes(buf)


def _proto_varint_field(field_num: int, value: int) -> bytes:
    return _proto_varint((field_num << 3) | 0) + _proto_varint(value)


def _proto_len_field(field_num: int, payload: bytes) -> bytes:
    return _proto_varint((field_num << 3) | 2) + _proto_varint(len(payload)) + payload


def _gen_meta_blob(model: bytes, last_step_index: bytes = b"0") -> bytes:
    chat_meta = _proto_len_field(19, model) + _proto_len_field(
        20, _proto_len_field(1, b"last_step_index") + _proto_len_field(2, last_step_index)
    )
    return _proto_len_field(1, chat_meta)


def _write_gen_metadata_db(db_path: Path, blobs: list[bytes]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        for idx, blob in enumerate(blobs):
            conn.execute("INSERT INTO gen_metadata (id, data) VALUES (?, ?)", (idx + 1, blob))
        conn.commit()
    finally:
        conn.close()


def _make_brain_layout(root: Path, tid: str = _TID, *, with_db: bool = True) -> Path:
    """Creates `<root>/brain/<tid>/.system_generated/logs/transcript.jsonl` (+ companion DB)."""
    logs_dir = root / "brain" / tid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    transcript = logs_dir / "transcript.jsonl"
    lines = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-10T12:00:00Z",
            "content": "<USER_REQUEST>\nBuild feature\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-10T12:00:02Z",
            "content": "Working on it.",
        },
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    if with_db:
        _write_gen_metadata_db(root / "conversations" / f"{tid}.db", [_gen_meta_blob(b"model-x")])
    return transcript


# ---------------------------------------------------------------------------
# Companion SQLite database is treated as untrusted input
# ---------------------------------------------------------------------------


def test_companion_db_loads_from_real_table(tmp_path: Path) -> None:
    transcript = _make_brain_layout(tmp_path / "root")
    calls = ag_companion.load_companion_generator_calls(str(transcript), _TID)
    assert [c["model_id"] for c in calls] == ["model-x"]


def test_companion_db_view_over_infinite_cte_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    transcript = _make_brain_layout(root, with_db=False)
    db_path = root / "conversations" / f"{_TID}.db"
    db_path.parent.mkdir(parents=True)
    blob_hex = _gen_meta_blob(b"model-x").hex()
    conn = sqlite3.connect(str(db_path))
    try:
        view_sql = (
            "CREATE VIEW gen_metadata AS WITH RECURSIVE r(n) AS "  # noqa: S608
            "(SELECT 1 UNION ALL SELECT n + 1 FROM r) "
            # CREATE VIEW disallows bound params; test uses a controlled hex literal.
            f"SELECT x'{blob_hex}' AS data FROM r"
        )
        conn.execute(view_sql)
        conn.commit()
    finally:
        conn.close()
    assert ag_companion.load_companion_generator_calls(str(transcript), _TID, max_rows=5) == []


def test_companion_db_rejects_traversal_tid(tmp_path: Path) -> None:
    root = tmp_path / "root"
    transcript = _make_brain_layout(root)
    _write_gen_metadata_db(root / "x.db", [_gen_meta_blob(b"model-escape")])
    assert ag_companion.load_companion_generator_calls(str(transcript), "../x") == []


def test_companion_db_uri_injection_creates_no_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    transcript = _make_brain_layout(root)
    tid = "x?mode=rwc&a="
    conv_dir = root / "conversations"
    _write_gen_metadata_db(conv_dir / f"{tid}.db", [_gen_meta_blob(b"model-x")])
    before = sorted(p.name for p in conv_dir.iterdir())
    assert ag_companion.load_companion_generator_calls(str(transcript), tid) == []
    assert not (conv_dir / "x").exists()
    assert sorted(p.name for p in conv_dir.iterdir()) == before


def test_companion_db_symlinks_are_ignored(tmp_path: Path) -> None:
    real_db = tmp_path / "elsewhere" / "real.db"
    _write_gen_metadata_db(real_db, [_gen_meta_blob(b"model-x")])

    root = tmp_path / "root"
    transcript = _make_brain_layout(root, with_db=False)
    (root / "conversations").mkdir()
    (root / "conversations" / f"{_TID}.db").symlink_to(real_db)
    assert ag_companion.load_companion_generator_calls(str(transcript), _TID) == []

    root2 = tmp_path / "root2"
    transcript2 = _make_brain_layout(root2, with_db=False)
    real_conv = tmp_path / "real_conv"
    _write_gen_metadata_db(real_conv / f"{_TID}.db", [_gen_meta_blob(b"model-x")])
    (root2 / "conversations").symlink_to(real_conv, target_is_directory=True)
    assert ag_companion.load_companion_generator_calls(str(transcript2), _TID) == []


def test_companion_db_row_size_and_time_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    transcript = _make_brain_layout(root, with_db=False)
    small = _gen_meta_blob(b"m", b"1")
    big = _gen_meta_blob(b"model-with-a-long-name-" + b"z" * 4096)
    _write_gen_metadata_db(root / "conversations" / f"{_TID}.db", [small, big, small, small])

    all_calls = ag_companion.load_companion_generator_calls(str(transcript), _TID)
    assert len(all_calls) == 4
    assert len(ag_companion.load_companion_generator_calls(str(transcript), _TID, max_rows=2)) == 2
    sized = ag_companion.load_companion_generator_calls(str(transcript), _TID, max_value_bytes=1024)
    assert [c["model_id"] for c in sized] == ["m", "m", "m"]

    ticks = iter([100.0, 102.0])
    monkeypatch.setattr(ag_companion.time, "monotonic", lambda: next(ticks, 102.0))
    assert (
        ag_companion.load_companion_generator_calls(
            str(transcript), _TID, time_budget_sec=1.0, progress_interval=1
        )
        == []
    )


def test_companion_db_uses_last_brain_segment(tmp_path: Path) -> None:
    root = tmp_path / "brain" / "x" / "data"
    transcript = _make_brain_layout(root)
    assert [
        c["model_id"] for c in ag_companion.load_companion_generator_calls(str(transcript), _TID)
    ] == ["model-x"]
    doc = AtifTrajectoriesDocument.model_validate(
        translate_antigravity(
            transcript.read_text(encoding="utf-8"),
            filename=str(transcript),
            lookup_companion_db=True,
        )
    )
    agent = doc.trajectories[0].trajectory.agent
    assert agent is not None and agent.model is not None
    assert agent.model.name == "model-x"


def test_parse_companion_blob_usage_context_step_indices_and_invalid_inputs() -> None:
    assert ag_companion.parse_companion_gen_metadata_blob(b"") is None
    assert ag_companion.parse_companion_gen_metadata_blob(b"\x80") is None
    assert ag_companion.parse_companion_gen_metadata_blob(_proto_len_field(2, b"\x80")) is None
    assert ag_companion.parse_companion_gen_metadata_blob(b"\x12\x7f") is None
    assert ag_companion.parse_companion_gen_metadata_blob(_gen_meta_blob(b"|suffix")) is None

    usage_bytes = (
        _proto_len_field(1, b"ignored-non-varint")
        + _proto_varint_field(2, 100)
        + _proto_varint_field(4, 20)
        + _proto_varint_field(5, 80)
        + _proto_varint_field(9, 15)
        + _proto_varint_field(10, 35)
    )
    cw_bytes = _proto_len_field(10, _proto_varint_field(4, 1_000_000) + _proto_varint_field(1, 9))
    kv_extra = _proto_varint_field(1, 1) + _proto_len_field(9, b"x") + _proto_len_field(2, b"abc")
    chat_meta = (
        _proto_varint_field(1, 0)
        + _proto_len_field(19, b"gemini-pro|v1")
        + _proto_len_field(20, kv_extra)
        + _proto_len_field(
            20, _proto_len_field(1, b"last_step_index") + _proto_len_field(2, b"bad")
        )
        + _proto_len_field(4, _proto_varint_field(2, 0))
        + _proto_len_field(4, usage_bytes)
        + _proto_len_field(9, b"")
        + _proto_len_field(9, _proto_varint_field(10, 1) + cw_bytes)
    )
    blob = (
        _proto_varint_field(1, 0)
        + _proto_len_field(99, b"ignored")
        + _proto_len_field(1, chat_meta)
        + _proto_len_field(2, _proto_varint(2) + _proto_varint(4))
    )
    parsed = ag_companion.parse_companion_gen_metadata_blob(blob)
    assert parsed is not None
    assert parsed["model_id"] == "gemini-pro"
    assert parsed["step_indices"] == [2, 4]
    assert parsed["last_step_index"] is None
    assert parsed["token_usage"] == {
        "input_tokens": 200,
        "output_tokens": 50,
        "cache_read_tokens": 80,
        "cache_write_tokens": 20,
        "reasoning_tokens": 15,
    }
    assert parsed["context_window"] == {"context_window_tokens": 1_000_000}


def test_companion_db_missing_brain_corrupt_db_and_index_edges(tmp_path: Path) -> None:
    assert ag_companion.load_companion_generator_calls("/tmp/no_brain_dir/t.jsonl", _TID) == []

    root = tmp_path / "root"
    transcript = _make_brain_layout(root, with_db=False)
    db_path = root / "conversations" / f"{_TID}.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"corrupt sqlite header")
    assert ag_companion.load_companion_generator_calls(str(transcript), _TID) == []

    db_path.unlink()
    conn_no_table = sqlite3.connect(str(db_path))
    try:
        conn_no_table.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
        conn_no_table.commit()
    finally:
        conn_no_table.close()
    assert ag_companion.load_companion_generator_calls(str(transcript), _TID) == []

    db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO gen_metadata VALUES (1, 'non-blob')")
        conn.execute("INSERT INTO gen_metadata VALUES (2, ?)", (_gen_meta_blob(b"|empty"),))
        conn.execute("INSERT INTO gen_metadata VALUES (3, ?)", (_gen_meta_blob(b"ok", b"2"),))
        conn.commit()
    finally:
        conn.close()
    assert [
        c["model_id"] for c in ag_companion.load_companion_generator_calls(str(transcript), _TID)
    ] == ["ok"]

    assert ag_companion.build_step_call_index(None) == {}
    mixed_calls: list[Any] = [
        "bad",
        {"model_id": ""},
        {"model_id": "m-none", "last_step_index": True},
        {"model_id": "m-explicit", "step_indices": [5, True]},
    ]
    idx = ag_companion.build_step_call_index(mixed_calls)
    assert list(idx.keys()) == [5]


@pytest.mark.parametrize("bad_cid", [".", "..", "../other", "a/b", "a\\b", f"{_TID}\x00", ""])
def test_companion_db_relative_brain_path_and_cid_traversal(
    tmp_path: Any, monkeypatch: Any, bad_cid: str
) -> None:
    logs_dir = tmp_path / "brain" / _TID / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    db_path = conv_dir / f"{_TID}.vscdb"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (id INTEGER PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO gen_metadata VALUES (1, ?)", (_gen_meta_blob(b"rel-ok", b"1"),))
        conn.commit()
    finally:
        conn.close()

    monkeypatch.chdir(tmp_path)
    rel_transcript = f"brain/{_TID}/.system_generated/logs/transcript.jsonl"
    assert [
        c["model_id"] for c in ag_companion.load_companion_generator_calls(rel_transcript, _TID)
    ] == ["rel-ok"]
    assert ag_companion.load_companion_generator_calls(rel_transcript, bad_cid) == []

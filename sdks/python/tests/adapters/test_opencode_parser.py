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


"""Detection and parsing of OpenCode inputs."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from atif import adapters
from atif.adapters._common._helpers import parse_json_or_jsonl
from atif.adapters.opencode.norm import is_opencode_export, load_json, looks_like_opencode
from atif.adapters.opencode.parser import (
    SQLITE_MAGIC,
    infer_run_schema_version,
    iter_opencode_stream_payloads,
    parse_opencode_stream,
)
from atif.adapters.opencode.translator import translate_opencode_to_atif_events
from atif.errors import UnsupportedFormatError

from .helpers_opencode import CAPTURES, FIXTURES, convert, encode, fixture, load_export, load_run

# Top-level core fixtures plus extra scenario captures. SQL dumps are store inputs.
ALL_FIXTURES = sorted([*FIXTURES.glob("*.jsonl"), *CAPTURES.glob("*.jsonl")])
ALL_FIXTURES = [p for p in ALL_FIXTURES if ".expected." not in p.name]


@pytest.mark.parametrize("path", ALL_FIXTURES, ids=lambda p: p.stem)
def test_captures_are_detected_and_parsed(path: Path, tmp_path: Path) -> None:
    assert adapters.detect_adapter(path) == "opencode"
    (payload,) = parse_opencode_stream(path.read_bytes())
    assert payload.messages or payload.events
    traj, steps = convert(path.stem, tmp_path)
    assert traj["agent"]["name"] == "opencode"
    assert steps


def test_pretty_and_batched_exports() -> None:
    v2, v1 = load_export("minimal"), load_export("v1_export")
    pretty = json.dumps(v2, indent=2)
    assert looks_like_opencode(pretty)
    # Detection sampling may cut a large export, even inside user content.
    v2_noisy = {"info": v2["info"], "messages": [{"schema_version": 1, **v2["messages"][0]}]}
    assert looks_like_opencode(json.dumps(v2_noisy, indent=2)[:-5])
    assert looks_like_opencode(json.dumps([v2, v1])[:-5])
    for raw in (json.dumps([v2, v1]), f"{json.dumps(v2)}\n{json.dumps(v1)}\n", [v2, v1]):
        assert [p.schema_version for p in parse_opencode_stream(raw)] == ["v2", "v1"]
    assert parse_opencode_stream(v2)[0].info["id"] == v2["info"]["id"]
    assert parse_opencode_stream({"info": v1["info"], "messages": []})[0].schema_version == "v1"


def test_run_json_detection_tolerates_future_and_cut_events() -> None:
    events = load_run("run_json")
    future = {
        "type": "new_kind",
        "timestamp": events[0]["timestamp"],
        "sessionID": events[0]["sessionID"],
    }
    raw = encode([future, *events])
    assert looks_like_opencode(raw)
    assert looks_like_opencode(raw[:-10])
    (payload,) = parse_opencode_stream(raw)
    assert payload.events == events
    assert not looks_like_opencode(encode([future]))


def test_non_finite_numbers_and_line_separators() -> None:
    data = json.dumps(load_export("minimal")).replace('"cost": ', '"cost": NaN, "x": ', 1)
    assert looks_like_opencode(data)
    assert parse_opencode_stream(data)[0].info["cost"] is None
    assert load_json('{"a": 1e999, "b": -Infinity, "c": 1.5}') == {"a": None, "b": None, "c": 1.5}

    events = load_run("run_json")
    text = next(e for e in events if e["type"] == "text")
    text["part"]["text"] = "a\u2028b"
    raw = "\n".join(json.dumps(e, ensure_ascii=False) for e in events)
    assert looks_like_opencode(raw)
    assert text in parse_opencode_stream(raw)[0].events


def test_sqlite_bytes_explain_sync() -> None:
    with pytest.raises(UnsupportedFormatError, match="atif sync --from opencode --in <db>"):
        parse_opencode_stream(SQLITE_MAGIC + b"\x00" * 16)
    assert not looks_like_opencode(SQLITE_MAGIC)


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "[]",
        "{}",
        '{"info": {"id": "x"}, "messages": []}',
        '{"info": {"id": "session-foo"}, "messages": []}',
        '{"info": {"id": "x"}, "messages": [{"type": "user"}]}',
        '{"type": "step_start", "timestamp": 1, "sessionID": "ses_a", "part": {"type": []}}',
        '{"type": "error", "timestamp": 1, "sessionID": "ses_a", "error": "x"}',
        '{"type": "tool_use", "timestamp": "soon", "sessionID": "ses_a", "part": {"type": "tool"}}',
        '{"type": "user", "message": {"role": "user"}}\n{"type": "assistant"}',
    ],
)
def test_rejects_other_inputs(raw: str) -> None:
    assert not looks_like_opencode(raw)
    assert parse_opencode_stream(raw) == []


def test_truncated_or_corrupt_json_fails_closed() -> None:
    assert not looks_like_opencode("plain text")
    assert parse_opencode_stream("plain text") == []
    assert not looks_like_opencode('{"info": ')
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        parse_opencode_stream('{"info": ')


def test_is_opencode_export_guard() -> None:
    v2, v1 = load_export("minimal"), load_export("v1_legacy")
    assert is_opencode_export(v2) and is_opencode_export(v1)
    # Custom session IDs are recognized from the message shape.
    assert is_opencode_export({"info": {"id": "custom"}, "messages": v2["messages"]})
    assert is_opencode_export({"info": {"id": "custom"}, "messages": v1["messages"]})
    assert not is_opencode_export({**v2, "schema_version": "ATIF-v1.7"})
    assert not is_opencode_export(
        {"info": {}, "messages": [{"id": "x", "type": "user", "time": {}}]}
    )
    assert not is_opencode_export({"info": {"id": "session-foo"}, "messages": []})
    assert not is_opencode_export({"info": {"id": "ses"}, "messages": []})
    assert is_opencode_export(
        {
            "info": {"id": "ses_x", "time": {"created": 1}, "location": {"directory": "/"}},
            "messages": [],
        }
    )
    assert not is_opencode_export(["nope"])
    for name in ("claude-code", "antigravity-cli"):
        assert not adapters.get_adapter(name).detect(fixture("minimal").read_bytes())
    session_info = json.dumps(load_export("v1_legacy")["info"]).encode()
    assert looks_like_opencode(session_info)
    assert adapters.detect_adapter_bytes(session_info) == "opencode"
    for name in ("claude-code", "codex", "antigravity-cli", "cursor-cli"):
        assert not adapters.get_adapter(name).detect(session_info)


def test_bom_prefixed_export_is_detected_and_converted(tmp_path: Path) -> None:
    raw = b"  \xef\xbb\xbf" + fixture("minimal").read_bytes()
    assert looks_like_opencode(raw)
    assert adapters.detect_adapter_bytes(raw) == "opencode"
    assert adapters.get_adapter("opencode").detect(raw, filename="session.atif.jsonl") is False
    assert adapters.get_adapter("opencode").detect(raw, filename="opencode.db") is False
    assert adapters.get_adapter("opencode").detect(raw, filename="minimal.jsonl") is True
    plain = convert("minimal", tmp_path)
    marked = convert(raw, tmp_path)
    assert marked[0]["id"] == plain[0]["id"]
    assert [s["source"] for s in marked[1]] == [s["source"] for s in plain[1]]


def test_shared_jsonl_parser_keeps_unicode_line_separators() -> None:
    raw = json.dumps({"t": "a\u2028b"}, ensure_ascii=False) + '\n{"t": "c"}'
    _, lines, _ = parse_json_or_jsonl(raw)
    assert [line["t"] for line in lines] == ["a\u2028b", "c"]


def _stream(blob: bytes) -> Any:
    return iter_opencode_stream_payloads(io.BytesIO(blob))


def test_stream_payloads_and_buffered_parity() -> None:
    assert list(_stream(b"\n  \n")) == []

    with pytest.raises(UnsupportedFormatError):
        _stream(SQLITE_MAGIC + b"\x00" * 32)

    export = fixture("minimal").read_bytes()
    parsed = list(_stream(export if export.endswith(b"\n") else export + b"\n"))
    assert [p.info["id"] for p in parsed] == [load_export("minimal")["info"]["id"]]

    pretty = json.dumps(load_export("minimal"), indent=2).encode()
    assert _stream(pretty) == pretty
    assert list(adapters.iter_events_bytes(pretty, from_format="opencode")) == (
        translate_opencode_to_atif_events(pretty)
    )

    run = fixture("run_json").read_bytes()
    assert [(p.schema_version, p.source) for p in _stream(run)] == [("v2", "run_log")]
    assert list(adapters.iter_events_bytes(run, from_format="opencode")) == (
        translate_opencode_to_atif_events(run)
    )

    mixed = export.rstrip() + b"\n" + run
    assert [(p.schema_version, p.source) for p in _stream(mixed)] == [
        ("v2", "session_export"),
        ("v2", "run_log"),
    ]
    assert list(adapters.iter_events_bytes(mixed, from_format="opencode")) == (
        translate_opencode_to_atif_events(mixed)
    )

    parent = fixture("rich_session").read_bytes().rstrip()
    child = fixture("v2_child").read_bytes().rstrip()
    for pair in (parent + b"\n" + child + b"\n", child + b"\n" + parent + b"\n"):
        assert list(adapters.iter_events_bytes(pair, from_format="opencode")) == (
            translate_opencode_to_atif_events(pair)
        )

    corrupt = export.rstrip() + b"\n{not json\n"
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        parse_opencode_stream(corrupt)
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        list(adapters.iter_events_bytes(corrupt, from_format="opencode"))

    leading = b"{not json\n" + export.rstrip() + b"\n"
    assert not looks_like_opencode(leading)
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        parse_opencode_stream(leading)
    fallback = _stream(leading)
    assert isinstance(fallback, (bytes, bytearray))
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        parse_opencode_stream(fallback)
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        list(adapters.iter_events_bytes(leading, from_format="opencode"))


def test_streaming_rejects_sqlite_reading_at_most_16_bytes() -> None:
    read_total = 0

    class _CountingStream:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def readline(self, size: int = -1) -> bytes:
            nonlocal read_total
            chunk = self._buf.readline(size)
            read_total += len(chunk)
            return chunk

        def read(self, size: int = -1) -> bytes:
            nonlocal read_total
            chunk = self._buf.read(size)
            read_total += len(chunk)
            return chunk

    stream = _CountingStream(SQLITE_MAGIC + b"\x00" * 1024)
    with pytest.raises(UnsupportedFormatError, match="atif sync --from opencode --in <db>"):
        list(adapters.get_adapter("opencode").iter_events(stream))
    assert read_total <= 16


@pytest.mark.parametrize(
    ("base", "tail", "match"),
    [
        ("minimal", b'{"type":"user","message":{"role":"user"}}\n', "non-OpenCode record"),
        ("run_json", b'{"type":"user","message":{"role":"user"}}\n', "non-OpenCode record"),
        ("minimal", b"not-json\n", "corrupt record"),
        ("minimal", b"{not json\n", "corrupt record"),
        ("minimal", b'{"foo":\n', "corrupt record"),
        ("minimal", b"{\n", "corrupt record"),
        ("minimal", b"[\n", "corrupt record"),
        ("minimal", b'{"info":\n', "corrupt record"),
        ("run_json", b"not-json\n", "corrupt record"),
        ("run_json", b"{not json\n", "corrupt record"),
        ("run_json", b'{"foo":\n', "corrupt record"),
        ("run_json", b"{\n", "corrupt record"),
        ("run_json", b"[\n", "corrupt record"),
        ("run_json", b'{"info":\n', "corrupt record"),
    ],
)
def test_trailing_junk_and_foreign_jsonl_are_rejected(base: str, tail: bytes, match: str) -> None:
    raw = fixture(base).read_bytes().rstrip()
    if base == "run_json":
        assert raw.count(b"\n") + 1 > 16
    assert looks_like_opencode(raw[:-10])
    blob = raw + b"\n" + tail
    assert not looks_like_opencode(blob)
    assert adapters.detect_adapter_bytes(blob) != "opencode"
    with pytest.raises(UnsupportedFormatError, match=match):
        parse_opencode_stream(blob)
    if match == "non-OpenCode record" and base == "minimal":
        with pytest.raises(UnsupportedFormatError, match=match):
            list(_stream(blob))
        with pytest.raises(UnsupportedFormatError, match=match):
            list(adapters.iter_events_bytes(blob, from_format="opencode"))


def test_trailing_junk_after_pretty_export_is_rejected() -> None:
    pretty = json.dumps(load_export("minimal"), indent=2).encode() + b'\n{"foo":1}\n'
    assert not looks_like_opencode(pretty)
    with pytest.raises(UnsupportedFormatError, match="corrupt record"):
        parse_opencode_stream(pretty)
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes(pretty, from_format="opencode"))


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([{"type": "tool_use", "part": {"partID": "prt_1", "id": "call_1"}}], "v2"),
        ([{"type": "retry", "attempt": 1}], "v2"),
        ([{"type": "background_wait"}], "v2"),
        ([{"type": "error", "error": {"type": "provider.no-route"}}], "v2"),
        ([{"type": "tool_use", "part": {"callID": "call_1", "id": "prt_1"}}], "v1"),
        ([{"type": "error", "error": {"name": "UnknownError"}}], "v1"),
        (
            [
                {"type": "step_start", "part": {"id": "prt_1", "type": "step-start"}},
                {"type": "text", "part": {"id": "prt_2", "type": "text", "text": "ok"}},
                {"type": "step_finish", "part": {"id": "prt_3", "type": "step-finish"}},
            ],
            "unknown",
        ),
        # V2 marker wins if mixed with a legacy-shaped error.
        (
            [
                {"type": "error", "error": {"name": "Legacy"}},
                {"type": "retry", "attempt": 1},
            ],
            "v2",
        ),
    ],
)
def test_infer_run_schema_version_markers(events: list[dict[str, Any]], expected: str) -> None:
    assert infer_run_schema_version(events) == expected

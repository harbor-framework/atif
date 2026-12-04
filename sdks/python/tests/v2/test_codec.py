"""Tests for ATIF format detection, streaming NDJSON/gzip codec, EventWriter, and v2.1 compat."""

from __future__ import annotations

import gzip
import io
import json
import os
import stat
import tarfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

import atif
import atif.v1 as v1
import atif.v2 as v2
from atif.codec import _BoundedGzipReader, _ByteReader, _TextToUtf8Reader

_META_EVENTS = (
    b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events",'
    b'"create_time":"2026-10-30T10:00:00Z"}}\n'
)
_EV1 = (
    b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-1","seq":1,'
    b'"timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"hi"}]}}}\n'
)
_EV2 = (
    b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-2","seq":2,'
    b'"timestamp":"2026-10-30T10:00:02Z","step":{"source":"agent","content":[{"text":"ok"}]}}}\n'
)

_META_TRAJ = (
    b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}\n'
)
_TRAJ_REC = (
    b'{"type":"trajectory","trajectory_id":"t1","trajectory":{"agent":{"name":"demo"},'
    b'"ancestor_trajectory_ids":[],"step_count":1,"first_step_id":1}}\n'
)
_STEP_REC = (
    b'{"type":"step","trajectory_id":"t1","step":{"step_id":1,"source":"user",'
    b'"content":[{"type":"text","text":"hello"}]}}\n'
)

_V1_OBJ = {
    "schema_version": "ATIF-v1.8",
    "session_id": "s1",
    "agent": {"name": "legacy", "version": "1.0"},
    "steps": [
        {"step_id": 1, "source": "user", "message": "hello"},
    ],
}


class _NonSeekableBytesIO:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def seekable(self) -> bool:
        return False


def test_detect_format_all_four_steps_and_seek_preservation() -> None:
    # Step 1a: meta events
    stream = io.BytesIO(_META_EVENTS + _EV1)
    stream.seek(0)
    assert atif.detect_format(stream) == atif.DetectedFormat(
        kind="v2_events", schema_version="ATIF-v2.0", headerless=False, compression="none"
    )
    assert stream.tell() == 0

    # Step 1b: meta trajectories (via TextIO)
    text_stream = io.StringIO((_META_TRAJ + _TRAJ_REC).decode("utf-8"))
    assert atif.detect_format(text_stream) == atif.DetectedFormat(
        kind="v2_trajectories", schema_version="ATIF-v2.0", headerless=False, compression="none"
    )
    assert text_stream.tell() == 0

    # Step 2: minified v1.x
    minified_v1 = json.dumps(_V1_OBJ, separators=(",", ":")).encode("utf-8") + b"\n"
    assert atif.detect_format(io.BytesIO(minified_v1)) == atif.DetectedFormat(
        kind="v1_trajectory", schema_version="ATIF-v1.8", headerless=False, compression="none"
    )

    # Step 3: headerless v2 events
    assert atif.detect_format(io.BytesIO(_EV1 + _EV2)) == atif.DetectedFormat(
        kind="v2_events", schema_version=None, headerless=True, compression="none"
    )

    # Step 4: pretty-printed v1.x
    pretty_v1 = json.dumps(_V1_OBJ, indent=2).encode("utf-8")
    assert atif.detect_format(io.BytesIO(pretty_v1)) == atif.DetectedFormat(
        kind="v1_trajectory", schema_version="ATIF-v1.8", headerless=False, compression="none"
    )

    # Step 4b: omitted schema_version Harbor v1 doc
    no_ver = {k: v for k, v in _V1_OBJ.items() if k != "schema_version"}
    assert atif.detect_format(io.BytesIO(json.dumps(no_ver, indent=2).encode("utf-8"))) == (
        atif.DetectedFormat(
            kind="v1_trajectory", schema_version=None, headerless=False, compression="none"
        )
    )

    # Gzip transparent detection
    gz_bytes = gzip.compress(_META_EVENTS + _EV1, mtime=0)
    assert atif.detect_format(io.BytesIO(gz_bytes)) == atif.DetectedFormat(
        kind="v2_events", schema_version="ATIF-v2.0", headerless=False, compression="gzip"
    )


def test_magic_byte_errors_and_unsupported_version() -> None:
    # Zstandard magic
    with pytest.raises(atif.UnsupportedFormatError, match="Zstandard"):
        atif.detect_format(io.BytesIO(b"\x28\xb5\x2f\xfd\x00\x00"))

    # POSIX ustar tar archive (uncompressed & gzip-wrapped)
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo("atif.jsonl")
        info.size = len(_META_TRAJ)
        tf.addfile(info, io.BytesIO(_META_TRAJ))
    tar_bytes = tar_buf.getvalue()

    with pytest.raises(atif.UnsupportedFormatError, match="tar archive"):
        atif.detect_format(io.BytesIO(tar_bytes))
    with pytest.raises(atif.UnsupportedFormatError, match="tar archive"):
        atif.detect_format(io.BytesIO(gzip.compress(tar_bytes, mtime=0)))

    # ATIF-v3.0 raises UnsupportedVersionError across detect_format, parse_record, and loads.
    v3_line = b'{"type":"meta","meta":{"schema_version":"ATIF-v3.0","document_type":"events"}}\n'
    with pytest.raises(atif.UnsupportedVersionError) as exc_info:
        atif.detect_format(io.BytesIO(v3_line))
    assert exc_info.value.schema_version == "ATIF-v3.0"

    with pytest.raises(atif.UnsupportedVersionError) as exc_info2:
        atif.parse_record(v3_line)
    assert exc_info2.value.schema_version == "ATIF-v3.0"

    with pytest.raises(atif.UnsupportedVersionError):
        atif.loads(v3_line)


def test_non_seekable_stream_and_multimember_gzip() -> None:
    non_seekable = _NonSeekableBytesIO(_META_EVENTS + _EV1 + _EV2)
    records = list(atif.iter_records(non_seekable))  # ty: ignore[invalid-argument-type]
    assert len(records) == 3

    multi_gz = gzip.compress(_META_EVENTS + _EV1, mtime=0) + gzip.compress(_EV2, mtime=0)
    doc = atif.loads(multi_gz)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [e.event.event_id for e in doc.events] == ["ev-1", "ev-2"]


def test_newline_only_splitting_bom_surrogates_and_non_json_rejection() -> None:
    # U+2028 (line separator) and U+0085 (next line) must NOT split records!
    special_text = "before\u2028middle\u0085after"
    ev_special = (
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-u",'
        '"timestamp":"2026-10-30T10:00:01Z","step":{"source":"user",'
        f'"content":[{{"text":"{special_text}"}}]}}}}}}'
    ).encode()
    bom_payload = b"\xef\xbb\xbf" + _META_EVENTS.replace(b"\n", b"\r\n") + ev_special + b"\r\n"

    findings: list[atif.Finding] = []
    doc = atif.loads(bom_payload, on_finding=findings.append)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [f.rule_id for f in findings] == ["reader-stripped-bom"]
    assert doc.events[0].event.step is not None
    assert doc.events[0].event.step.message_text == special_text

    # Lone surrogate escape replaced with U+FFFD (`reader-replaced-surrogate` WARNING);
    # valid pair preserved cleanly.
    surrogate_line = (
        b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-s",'
        b'"timestamp":"2026-10-30T10:00:01Z","step":{"source":"user",'
        b'"content":[{"text":"bad:\\ud800 good:\\ud83d\\ude00"}]}}}'
    )
    surr_findings: list[atif.Finding] = []
    rec = atif.parse_record(surrogate_line, on_finding=surr_findings.append)
    assert isinstance(rec, v2.EventRecord)
    assert rec.event.step is not None
    assert rec.event.step.message_text == "bad:\ufffd good:\U0001f600"
    assert [f.rule_id for f in surr_findings] == ["reader-replaced-surrogate"]
    assert surr_findings[0].severity == atif.Severity.WARNING

    # Literal lone surrogate inside Python `str` passed to loads().
    literal_surr = (
        _META_EVENTS.decode("utf-8")
        + '{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-ls",'
        + '"timestamp":"2026-10-30T10:00:01Z","step":{"source":"user",'
        + '"content":[{"text":"x\udc00y"}]}}}\n'
    )
    ls_findings: list[atif.Finding] = []
    ls_doc = atif.loads(literal_surr, on_finding=ls_findings.append)
    assert isinstance(ls_doc, v2.AtifEventsDocument)
    assert ls_doc.events[0].event.step is not None
    assert ls_doc.events[0].event.step.message_text == "x\ufffdy"
    assert [f.rule_id for f in ls_findings] == ["reader-replaced-surrogate"]

    # Invalid raw UTF-8 raises AtifDecodeError rather than corrupting data.
    with pytest.raises(atif.AtifDecodeError):
        atif.parse_record(b'{"type":"event","bad":"\xff"}')

    # Non-JSON Python objects inside free-form dicts fail loudly on write.
    for bad_obj in (Path("/tmp/x"), {1, 2}, (1, 2), datetime.now(tz=UTC), object(), {1: "k"}):
        bad_rec = v2.ExtensionRecord(
            extension=v2.ExtensionPayload(namespace="com.example.bad", data={"v": bad_obj})
        )
        with pytest.raises(TypeError):
            atif.dump_record(bad_rec)


def test_read_limits_including_gzip_bomb() -> None:
    with pytest.raises(ValueError):
        atif.ReadLimits(max_line_bytes=0)

    # Line exceeding max_line_bytes.
    limits = atif.ReadLimits(max_line_bytes=64)
    with pytest.raises(atif.LimitExceededError):
        atif.loads(_META_EVENTS + _EV1, limits=limits)

    # Compressed gzip bomb (~2 MiB of 'a' compresses to ~2 KB) rejected cleanly under small limit.
    bomb_line = (
        b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        b'{"type":"event","trajectory_id":"t1","event":{"event_id":"e",'
        b'"timestamp":"2026-10-30T10:00:00Z","step":{"source":"user","content":[{"text":"'
        + b"a" * (2 * 1024 * 1024)
        + b'"}]}}}\n'
    )
    gz_bomb = gzip.compress(bomb_line, mtime=0)
    assert len(gz_bomb) < 10_000

    with pytest.raises(atif.LimitExceededError):
        atif.loads(gz_bomb, limits=atif.ReadLimits(max_line_bytes=4096))

    with pytest.raises(atif.LimitExceededError):
        atif.loads(gz_bomb, limits=atif.ReadLimits(max_total_bytes=8192))

    # Pretty-printed v1 exceeding max_document_bytes.
    pretty_v1 = json.dumps(_V1_OBJ, indent=2).encode("utf-8")
    with pytest.raises(atif.LimitExceededError):
        atif.loads(pretty_v1, limits=atif.ReadLimits(max_document_bytes=32))


def test_crash_tolerance_truncated_eof_and_truncated_gzip() -> None:
    # Unparseable final line in events -> `reader-truncated-tail` WARNING.
    findings: list[atif.Finding] = []
    doc = atif.loads(_META_EVENTS + _EV1 + b'{"type":"event","broken', on_finding=findings.append)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert len(doc.events) == 1
    assert [f.rule_id for f in findings] == ["reader-truncated-tail"]
    assert findings[0].severity == atif.Severity.WARNING
    assert findings[0].line == 3

    # Mid-stream corrupt line (NOT final) MUST raise AtifDecodeError with line=2.
    with pytest.raises(atif.AtifDecodeError) as exc_info:
        atif.loads(_META_EVENTS + b"{not json\n" + _EV1)
    assert exc_info.value.line == 2

    # Truncated small .gz events file (< 512 bytes decompressed, trailer chopped off).
    full_gz = gzip.compress(_META_EVENTS + _EV1 + _EV2, mtime=0)
    truncated_gz = full_gz[:-10]
    gz_findings: list[atif.Finding] = []
    gz_doc = atif.loads(truncated_gz, on_finding=gz_findings.append)
    assert isinstance(gz_doc, v2.AtifEventsDocument)
    assert len(gz_doc.events) >= 1
    assert any(f.rule_id == "reader-truncated-tail" for f in gz_findings)

    # Truncated .gz on trajectories document raises AtifDecodeError (not crash-tolerant).
    traj_gz = gzip.compress(_META_TRAJ + _TRAJ_REC + _STEP_REC, mtime=0)[:-6]
    with pytest.raises(atif.AtifDecodeError):
        atif.loads(traj_gz)


def test_unknown_record_policies_and_meta_rules() -> None:
    unknown_line = b'{"type":"future_metric","score":0.99}\n'
    payload = _META_EVENTS + _EV1 + unknown_line + _EV2

    # skip (default) emits `reader-skipped-unknown-record`
    skip_findings: list[atif.Finding] = []
    doc_skip = atif.loads(payload, on_finding=skip_findings.append)
    assert isinstance(doc_skip, v2.AtifEventsDocument)
    assert doc_skip.unknown_records == []
    assert [f.rule_id for f in skip_findings] == ["reader-skipped-unknown-record"]

    # preserve keeps UnknownRecord
    doc_keep = atif.loads(payload, unknown="preserve")
    assert isinstance(doc_keep, v2.AtifEventsDocument)
    assert len(doc_keep.unknown_records) == 1
    assert doc_keep.unknown_records[0].type == "future_metric"
    assert doc_keep.unknown_records[0].model_extra == {"score": 0.99}

    # error raises AtifDecodeError with line=3
    with pytest.raises(atif.AtifDecodeError) as exc_info:
        atif.loads(payload, unknown="error")
    assert exc_info.value.line == 3

    with pytest.raises(ValueError):
        atif.loads(payload, unknown="bogus")  # ty: ignore[invalid-argument-type]

    # Repeated compatible meta in events -> `reader-repeated-meta`;
    # incompatible meta -> AtifDecodeError.
    rep_findings: list[atif.Finding] = []
    rep_doc = atif.loads(_META_EVENTS + _EV1 + _META_EVENTS + _EV2, on_finding=rep_findings.append)
    assert isinstance(rep_doc, v2.AtifEventsDocument)
    assert len(rep_doc.events) == 2
    assert [f.rule_id for f in rep_findings] == ["reader-repeated-meta"]

    with pytest.raises(atif.AtifDecodeError):
        atif.loads(_META_EVENTS + _EV1 + _META_TRAJ)

    # Duplicate meta in trajectories -> AtifDecodeError.
    with pytest.raises(atif.AtifDecodeError):
        atif.loads(_META_TRAJ + _META_TRAJ + _TRAJ_REC)

    # Headerless events -> `reader-headerless-stream`.
    hl_findings: list[atif.Finding] = []
    hl_doc = atif.loads(_EV1 + _EV2, on_finding=hl_findings.append)
    assert isinstance(hl_doc, v2.AtifEventsDocument)
    assert [f.rule_id for f in hl_findings] == ["reader-headerless-stream"]
    assert hl_doc.meta.schema_version == "ATIF-v2.0"
    assert hl_doc.meta.document_type == "events"

    # iter_records rejects v1_trajectory.
    with pytest.raises(atif.UnsupportedFormatError):
        list(atif.iter_records(io.BytesIO(json.dumps(_V1_OBJ).encode("utf-8"))))


def test_event_writer_atomic_dump_deterministic_gzip_origin_and_v1(tmp_path: Path) -> None:
    events_path = tmp_path / "stream.atif-e.jsonl"
    ev_a = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e1",
            timestamp="2026-10-30T10:00:01Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="hi")]),
        ),
    )
    ev_b = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e2",
            seq=5,
            timestamp="2026-10-30T10:00:02Z",
            step=v2.StepEvent(source="agent", content=[v2.ContentPartEvent(text="yo")]),
        ),
    )
    ev_c = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e3",
            timestamp="2026-10-30T10:00:03Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="next")]),
        ),
    )

    with atif.EventWriter(events_path, create_time="2026-10-30T10:00:00Z", auto_seq=True) as w:
        # Header flushed immediately before any write().
        assert len(events_path.read_bytes().splitlines()) == 1
        w.write(ev_a)
        assert len(events_path.read_bytes().splitlines()) == 2
        w.write(ev_b)
        w.write(ev_c)
        with pytest.raises(TypeError):
            meta_rec = v2.MetaRecord(meta=v2.DocumentMeta(document_type="events"))
            w.write(meta_rec)  # ty: ignore[invalid-argument-type]

    # Caller's EventRecord was not mutated by auto_seq.
    assert ev_a.event.seq is None
    assert ev_c.event.seq is None

    loaded = atif.load(str(events_path))
    assert isinstance(loaded, v2.AtifEventsDocument)
    assert loaded._origin == events_path
    assert [e.event.seq for e in loaded.events] == [1, 5, 6]

    # Writing to closed EventWriter raises ValueError.
    with pytest.raises(ValueError, match="closed"):
        w.write(ev_a)

    # Caller-owned stream is not closed by EventWriter.
    owned_buf = io.BytesIO()
    with atif.EventWriter(owned_buf) as sw:
        sw.write(ev_a)
    assert not owned_buf.closed

    # str passed to load() is ALWAYS treated as a path, never sniffed as raw JSON.
    with pytest.raises(OSError):
        atif.load('{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}')

    # Atomic dump + deterministic gzip (mtime=0, filename="").
    gz1 = tmp_path / "one.atif-e.jsonl.gz"
    gz2 = tmp_path / "two.atif-e.jsonl.gz"
    atif.dump(loaded, gz1, atomic=True)
    atif.dump(loaded, gz2, atomic=True)
    assert gz1.read_bytes() == gz2.read_bytes()
    assert not list(tmp_path.glob("*.tmp"))

    # Interleaved step records across two trajectories group cleanly under owning trajectory.
    interleaved = (
        _META_TRAJ
        + _TRAJ_REC
        + b'{"type":"trajectory","trajectory_id":"t2","trajectory":{"agent":{"name":"demo2"}}}\n'
        + b'{"type":"step","trajectory_id":"t2","step":{"step_id":1,"source":"user"}}\n'
        + _STEP_REC
    )
    idoc = atif.loads(interleaved)
    assert isinstance(idoc, v2.AtifTrajectoriesDocument)
    assert idoc._origin is None
    t1 = idoc.get_trajectory("t1")
    t2 = idoc.get_trajectory("t2")
    assert t1 is not None and len(t1.steps) == 1
    assert t2 is not None and len(t2.steps) == 1

    # v1.x load + dump round-trip.
    v1_path = tmp_path / "legacy.json"
    v1_path.write_text(json.dumps(_V1_OBJ), encoding="utf-8")
    v1_doc = atif.load(v1_path)
    assert isinstance(v1_doc, v1.Trajectory)
    v1_out = tmp_path / "legacy_out.json"
    atif.dump(v1_doc, v1_out)
    assert json.loads(v1_out.read_text(encoding="utf-8"))["schema_version"] == "ATIF-v1.8"


def test_synthetic_atif_v2_1_forward_compat_roundtrip() -> None:
    """Unknown record types, nested unknown fields, new enums, and canonical variants survive."""
    lines = [
        {
            "type": "meta",
            "meta": {
                "schema_version": "ATIF-v2.1",
                "document_type": "trajectories",
                "create_time": "2027-01-15T00:00:00Z",
                "meta_extra": {"tier": "gold"},
            },
            "envelope_extra": 7,
        },
        {
            "type": "session",
            "session_id": "s1",
            "session": {"title": "v2.1", "session_extra": True},
            "session_env_extra": "se",
        },
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t1",
            "trajectory": {
                "agent": {
                    "name": "future-agent",
                    "agent_extra": "a",
                    "model": {"name": "m-next", "model_extra": 42},
                },
                "status": "paused_for_human",
                "ancestor_trajectory_ids": [],
                "trajectory_extra": [1, 2],
            },
            "traj_env_extra": "te",
        },
        {
            "type": "extension",
            "session_id": "s1",
            "trajectory_id": "t1",
            "extension": {"namespace": "com.example.mid", "data": {"pos": "mid"}},
            "ext_env_extra": "ee",
        },
        {
            "type": "future_checkpoint",
            "checkpoint_id": "cp-9",
            "nested": {"ok": True},
        },
        {
            "type": "step",
            "trajectory_id": "t1",
            "step": {
                "step_id": 1,
                "source": "tool_runner",
                "step_extra": "s",
                "content": [
                    {"type": "hologram", "hologram": {"depth": 3}, "part_extra": "p"},
                ],
                "actions": [
                    {
                        "action_id": "act-1",
                        "name": "Click",
                        "executor": "quantum",
                        "action_extra": "ac",
                        "canonical": {
                            "type": "browser_click",
                            "browser_click": {"selector": "#submit"},
                            "canonical_extra": "c",
                        },
                    }
                ],
                "metrics": {"input_tokens": 10, "metrics_extra": "mx"},
            },
            "step_env_extra": "ste",
        },
    ]
    raw = (
        "\n".join(json.dumps(line, separators=(",", ":")) for line in lines).encode("utf-8") + b"\n"
    )

    doc = atif.loads(raw, unknown="preserve")
    assert isinstance(doc, v2.AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.1"

    # Full record equality: MetaRecord, SessionRecord, TrajectoryRecord, StepRecord,
    # ExtensionRecord, and UnknownRecord envelope extras + omitted step.session_id +
    # exact interleaved record order all survive verbatim (#3, #11).
    reemitted = [json.loads(line) for line in atif.dumps(doc).decode("utf-8").splitlines()]
    assert reemitted == lines
    assert "session_id" not in reemitted[-1]


class _ScriptedByteReader(_ByteReader):
    """Yields caller-defined raw chunks to test member-boundary splits across reads."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    def read(self, size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        if size < 0:
            out = b"".join(self._chunks)
            self._chunks.clear()
            return out
        head = self._chunks.pop(0)
        if len(head) > size:
            self._chunks.insert(0, head[size:])
            return head[:size]
        return head


def test_multimember_gzip_large_shards_split_magic_and_nul_padding() -> None:
    # (a) Two members > 64 KiB read in tiny 512-byte increments: zero loss, zero duplication (#1).
    part1 = b"A" * 70_000 + b"END1\n"
    part2 = b"B" * 70_000 + b"END2\n"
    gz1 = gzip.compress(part1, mtime=0)
    gz2 = gzip.compress(part2, mtime=0)
    reader = _BoundedGzipReader(cast(_ByteReader, io.BytesIO(gz1 + gz2)))
    out = bytearray()
    while True:
        chunk = reader.read(512)
        if not chunk:
            break
        out.extend(chunk)
    assert bytes(out) == part1 + part2

    # (b) Two concatenated multi-hundred-event shards (> 64 KiB each, 600 events total) (#1).
    def _make_shard(start: int, count: int) -> bytes:
        pad = "x" * 200
        lines = [_META_EVENTS]
        for idx in range(start, start + count):
            lines.append(
                (
                    f'{{"type":"event","trajectory_id":"t1","event":{{"event_id":"ev-{idx}",'
                    f'"seq":{idx},"timestamp":"2026-10-30T10:00:01Z","step":{{"source":"user",'
                    f'"content":[{{"text":"{pad}-{idx}"}}]}}}}}}\n'
                ).encode()
            )
        raw = b"".join(lines)
        assert len(raw) > 65_536
        return gzip.compress(raw, mtime=0)

    combined = _make_shard(1, 300) + _make_shard(301, 300)
    findings: list[atif.Finding] = []
    doc = atif.loads(combined, on_finding=findings.append)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert len(doc.events) == 600
    assert [e.event.event_id for e in doc.events] == [f"ev-{i}" for i in range(1, 601)]
    assert [f.rule_id for f in findings] == ["reader-repeated-meta"]

    # (c) Member boundary splits b"\x1f" and b"\x8b" across consecutive raw reads (#1).
    m1 = gzip.compress(_META_EVENTS + _EV1, mtime=0)
    m2 = gzip.compress(_EV2, mtime=0)
    split_reader = _BoundedGzipReader(_ScriptedByteReader([m1 + m2[:1], m2[1:]]))
    assert split_reader.read(-1) == _META_EVENTS + _EV1 + _EV2

    # (d) NUL-padded gzip completes immediately without looping, incl. NULs between members (#2).
    nul_padded = gzip.compress(_META_EVENTS, mtime=0) + b"\x00" * 8
    nul_doc = atif.loads(nul_padded)
    assert isinstance(nul_doc, v2.AtifEventsDocument)
    assert nul_doc.events == []

    nul_between = m1 + b"\x00" * 12 + m2 + b"\x00" * 4
    between_doc = atif.loads(nul_between)
    assert isinstance(between_doc, v2.AtifEventsDocument)
    assert [e.event.event_id for e in between_doc.events] == ["ev-1", "ev-2"]

    # (e) _TextToUtf8Reader.read(-1) reads all chunks (#20).
    big_text = "hello world! " * 10_000
    assert _TextToUtf8Reader(io.StringIO(big_text)).read(-1) == big_text.encode("utf-8")


def test_narrow_crash_tolerance_and_corrupt_gzip_rejection() -> None:
    # Newline-terminated valid JSON failing schema validation (missing timestamp) MUST raise (#5).
    bad_schema_final = b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-bad"}}\n'
    with pytest.raises(atif.AtifDecodeError) as exc_info:
        atif.loads(_META_EVENTS + _EV1 + bad_schema_final)
    assert exc_info.value.line == 3

    # Unterminated valid JSON missing timestamp (no trailing LF) IS tolerated with
    # `reader-truncated-tail` (#5).
    unterm_findings: list[atif.Finding] = []
    unterm_doc = atif.loads(
        _META_EVENTS + _EV1 + bad_schema_final.rstrip(b"\n"),
        on_finding=unterm_findings.append,
    )
    assert isinstance(unterm_doc, v2.AtifEventsDocument)
    assert len(unterm_doc.events) == 1
    assert [f.rule_id for f in unterm_findings] == ["reader-truncated-tail"]

    # Newline-terminated malformed JSON final line IS tolerated with `reader-truncated-tail` (#5).
    malformed_findings: list[atif.Finding] = []
    malformed_doc = atif.loads(
        _META_EVENTS + _EV1 + b'{"type":"event","broken\n',
        on_finding=malformed_findings.append,
    )
    assert isinstance(malformed_doc, v2.AtifEventsDocument)
    assert len(malformed_doc.events) == 1
    assert [f.rule_id for f in malformed_findings] == ["reader-truncated-tail"]

    # Corrupt gzip (CRC mismatch / trailing garbage) raises AtifDecodeError,
    # NOT `reader-truncated-tail` (#5, #20).
    valid_gz = bytearray(gzip.compress(_META_EVENTS + _EV1, mtime=0))
    valid_gz[-5] ^= 0xFF  # flip bit inside CRC32 trailer
    with pytest.raises(atif.AtifDecodeError, match="gzip"):
        atif.loads(bytes(valid_gz))

    garbage_gz = gzip.compress(_META_EVENTS + _EV1, mtime=0) + b"not-gzip-data"
    with pytest.raises(atif.AtifDecodeError, match="gzip"):
        atif.loads(garbage_gz)

    # Truncated gzip with complete lines + partial trailing line yields all complete lines (#21).
    big_events = (
        _META_EVENTS
        + _EV1
        + _EV2
        + (
            b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-3","timestamp":'
            b'"2026-10-30T10:00:03Z","step":{"source":"user","content":[{"text":"'
            + b"z" * 2048
            + b'"}]}}}\n'
        )
    )
    gz_partial = gzip.compress(big_events, mtime=0)[:-16]
    partial_findings: list[atif.Finding] = []
    partial_doc = atif.loads(gz_partial, on_finding=partial_findings.append)
    assert isinstance(partial_doc, v2.AtifEventsDocument)
    assert [e.event.event_id for e in partial_doc.events][:2] == ["ev-1", "ev-2"]
    assert [f.rule_id for f in partial_findings] == ["reader-truncated-tail"]


def test_detect_format_edge_cases_limits_nan_and_recursion() -> None:
    # Leading blank line before pretty-printed v1 JSON falls through to Step 4 (#6).
    pretty_v1 = json.dumps(_V1_OBJ, indent=2).encode("utf-8")
    assert atif.detect_format(io.BytesIO(b"\n\n" + pretty_v1)).kind == "v1_trajectory"
    loaded_v1 = atif.loads(b"\n" + pretty_v1)
    assert isinstance(loaded_v1, v1.Trajectory)

    # Minified v1 file exceeding max_line_bytes but <= max_document_bytes succeeds (#6).
    minified_v1 = json.dumps(_V1_OBJ, separators=(",", ":")).encode("utf-8")
    tight_line_limits = atif.ReadLimits(
        max_line_bytes=32,
        max_document_bytes=len(minified_v1) + 64,
        max_total_bytes=len(minified_v1) + 64,
    )
    assert atif.detect_format(io.BytesIO(minified_v1), limits=tight_line_limits).kind == (
        "v1_trajectory"
    )
    assert isinstance(atif.loads(minified_v1, limits=tight_line_limits), v1.Trajectory)

    # Oversized NDJSON line 1 still raises LimitExceededError (#6).
    with pytest.raises(atif.LimitExceededError):
        atif.detect_format(io.BytesIO(_META_EVENTS), limits=tight_line_limits)

    # Pretty-printed ATIF-v2.0 single JSON object raises UnsupportedFormatError (not Version) (#6).
    pretty_v2_meta = json.dumps(
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
        indent=2,
    ).encode("utf-8")
    with pytest.raises(atif.UnsupportedFormatError, match="NDJSON"):
        atif.detect_format(io.BytesIO(pretty_v2_meta))

    pretty_v2_obj = json.dumps({"schema_version": "ATIF-v2.0", "steps": []}, indent=2).encode()
    with pytest.raises(atif.UnsupportedFormatError, match="NDJSON"):
        atif.detect_format(io.BytesIO(pretty_v2_obj))

    # max_document_bytes is enforced on NDJSON even when max_total_bytes is larger (#7).
    ndjson_doc_limits = atif.ReadLimits(
        max_line_bytes=1024,
        max_document_bytes=len(_META_EVENTS) + 10,
        max_total_bytes=10_000,
    )
    with pytest.raises(atif.LimitExceededError, match="max_document_bytes"):
        atif.loads(_META_EVENTS + _EV1, limits=ndjson_doc_limits)

    # RFC 8259: NaN / Infinity inside JsonObject and model_extra rejected on parse (#8).
    nan_ext = b'{"type":"extension","extension":{"namespace":"com.example.x","data":{"v":NaN}}}\n'
    inf_extra = (
        b'{"type":"extension","extension":{"namespace":"com.example.x","data":{}},"x":Infinity}\n'
    )
    for bad_line in (nan_ext, inf_extra):
        with pytest.raises(atif.AtifDecodeError, match="RFC 8259"):
            atif.parse_record(bad_line)
        # Never swallowed as `reader-truncated-tail` when newline-terminated.
        with pytest.raises(atif.AtifDecodeError, match="RFC 8259"):
            atif.loads(_META_EVENTS + bad_line)

    # Deeply nested JSON / CanonicalMultiAction wraps RecursionError as AtifDecodeError (#13).
    depth = 1500
    deep_multi = (
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1",'
        '"timestamp":"2026-10-30T10:00:00Z","action":{"action_id":"a1","canonical":'
        + '{"multi":{"actions":[' * depth
        + "{}"
        + "]}}" * depth
        + "}}}"
    ).encode()
    with pytest.raises(atif.AtifDecodeError):
        atif.parse_record(deep_multi)


def test_atomic_dump_permissions_and_fsync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    doc = atif.loads(_META_EVENTS + _EV1)
    assert isinstance(doc, v2.AtifEventsDocument)

    # New file matches standard OS creation mode (0o666 & ~umask, not mkstemp's 0o600) (#10).
    ref_path = tmp_path / "ref.txt"
    ref_path.write_bytes(b"")
    new_path = tmp_path / "new.atif-e.jsonl"
    atif.dump(doc, new_path, atomic=True)
    assert len(fsync_calls) == 1
    assert stat.S_IMODE(new_path.stat().st_mode) == stat.S_IMODE(ref_path.stat().st_mode)

    # Overwriting an existing file preserves its mode (e.g. 0o640) (#10).
    os.chmod(new_path, 0o640)
    atif.dump(doc, new_path, atomic=True)
    assert len(fsync_calls) == 2
    assert stat.S_IMODE(new_path.stat().st_mode) == 0o640


def test_events_interleaved_order_envelope_extras_and_late_meta() -> None:
    # Preserves EventRecord envelope extras and interleaved extension/unknown order (#3, #11).
    raw_lines = [
        {
            "type": "meta",
            "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            "meta_env": 1,
        },
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e1",
                "timestamp": "2026-10-30T10:00:01Z",
                "trajectory": {"tags": [], "agent": {"tools": []}},
            },
            "ev_env": "a",
        },
        {
            "type": "extension",
            "extension": {"namespace": "com.example.mid", "data": {"k": 1}},
        },
        {"type": "future_ping", "seq": 99},
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {
                "event_id": "e2",
                "timestamp": "2026-10-30T10:00:02Z",
                "step": {"source": "user", "content": [{"text": "hi"}]},
            },
        },
    ]
    raw = (
        "\n".join(json.dumps(line, separators=(",", ":")) for line in raw_lines).encode("utf-8")
        + b"\n"
    )
    doc = atif.loads(raw, unknown="preserve")
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [json.loads(line) for line in atif.dumps(doc).decode("utf-8").splitlines()] == raw_lines

    # Headerless prefix followed by a late compatible ATIF-v2.1 meta adopts that meta (#11).
    late_meta = (
        b'{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"events",'
        b'"create_time":"2027-02-01T00:00:00Z"},"late_env":true}\n'
    )
    findings: list[atif.Finding] = []
    late_doc = atif.loads(_EV1 + late_meta + _EV2, on_finding=findings.append)
    assert isinstance(late_doc, v2.AtifEventsDocument)
    assert late_doc.meta.schema_version == "ATIF-v2.1"
    assert late_doc.meta.create_time == "2027-02-01T00:00:00Z"
    assert [f.rule_id for f in findings] == ["reader-headerless-stream", "reader-repeated-meta"]
    first_out = json.loads(atif.dumps(late_doc).decode("utf-8").splitlines()[0])
    assert first_out["meta"]["schema_version"] == "ATIF-v2.1"
    assert first_out["late_env"] is True


def test_mutated_document_lists_are_source_of_truth_in_to_records() -> None:
    # --- AtifEventsDocument mutations ---
    ev_lines = [
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {"event_id": "e1", "timestamp": "2026-10-30T10:00:01Z"},
        },
        {"type": "extension", "extension": {"namespace": "com.example.a", "data": {"i": 1}}},
        {"type": "future_x", "k": 1},
        {
            "type": "event",
            "trajectory_id": "t1",
            "event": {"event_id": "e2", "timestamp": "2026-10-30T10:00:02Z"},
        },
        {"type": "extension", "extension": {"namespace": "com.example.b", "data": {"i": 2}}},
    ]
    raw_ev = (
        "\n".join(json.dumps(line, separators=(",", ":")) for line in ev_lines).encode("utf-8")
        + b"\n"
    )

    # Unmodified interleaved round-trip preserves exact positions.
    unmod = atif.loads(raw_ev, unknown="preserve")
    assert isinstance(unmod, v2.AtifEventsDocument)
    assert [json.loads(line) for line in atif.dumps(unmod).decode().splitlines()] == ev_lines

    # Deleting an unknown & appending an extension keeps remaining interleaved positions.
    unmod.unknown_records.clear()
    ext_c = v2.ExtensionRecord(
        extension=v2.ExtensionPayload(namespace="com.example.c", data={"i": 3})
    )
    unmod.extensions.append(ext_c)
    assert [r.type for r in unmod.to_records()] == [
        "meta",
        "event",
        "extension",
        "event",
        "extension",
        "extension",
    ]

    # Reversing events uses live list order (events, then extensions, then unknown_records).
    rev_doc = atif.loads(raw_ev, unknown="preserve")
    assert isinstance(rev_doc, v2.AtifEventsDocument)
    rev_doc.events.reverse()
    rev_records = rev_doc.to_records()
    assert [r.type for r in rev_records] == [
        "meta",
        "event",
        "event",
        "extension",
        "extension",
        "future_x",
    ]
    assert [r.event.event_id for r in rev_records[1:3] if isinstance(r, v2.EventRecord)] == [
        "e2",
        "e1",
    ]

    # Replacing events[0] with model_copy keeps it at index 0 (not moved to EOF!).
    rep_doc = atif.loads(raw_ev, unknown="preserve")
    assert isinstance(rep_doc, v2.AtifEventsDocument)
    rep_doc.events[0] = rep_doc.events[0].model_copy(
        update={"event": rep_doc.events[0].event.model_copy(update={"event_id": "e1-new"})}
    )
    rep_events = [r.event.event_id for r in rep_doc.to_records() if isinstance(r, v2.EventRecord)]
    assert rep_events == ["e1-new", "e2"]

    # Inserting into events keeps inserted item at index 0.
    ins_doc = atif.loads(raw_ev, unknown="preserve")
    assert isinstance(ins_doc, v2.AtifEventsDocument)
    ins_ev = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(event_id="e0", timestamp="2026-10-30T10:00:00Z"),
    )
    ins_doc.events.insert(0, ins_ev)
    assert [r.event.event_id for r in ins_doc.to_records() if isinstance(r, v2.EventRecord)] == [
        "e0",
        "e1",
        "e2",
    ]

    # Reversing extensions uses live extension list order.
    ext_rev = atif.loads(raw_ev, unknown="preserve")
    assert isinstance(ext_rev, v2.AtifEventsDocument)
    ext_rev.extensions.reverse()
    assert [
        r.extension.namespace for r in ext_rev.to_records() if isinstance(r, v2.ExtensionRecord)
    ] == ["com.example.b", "com.example.a"]

    # --- AtifTrajectoriesDocument mutations ---
    traj_lines = [
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"}},
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t1",
            "trajectory": {"agent": {"name": "a1"}},
        },
        {
            "type": "trajectory",
            "session_id": "s1",
            "trajectory_id": "t2",
            "trajectory": {"agent": {"name": "a2"}},
        },
        {
            "type": "step",
            "trajectory_id": "t1",
            "step": {"step_id": 1, "source": "user"},
            "step_env": "old",
        },
        {"type": "extension", "extension": {"namespace": "com.example.mid", "data": {}}},
        {
            "type": "step",
            "session_id": "s1",
            "trajectory_id": "t2",
            "step": {"step_id": 1, "source": "user"},
        },
        {
            "type": "step",
            "session_id": "s1",
            "trajectory_id": "t1",
            "step": {"step_id": 2, "source": "agent"},
        },
    ]
    raw_traj = (
        "\n".join(json.dumps(line, separators=(",", ":")) for line in traj_lines).encode("utf-8")
        + b"\n"
    )

    # Unmodified interleaved multi-trajectory doc round-trips verbatim.
    tdoc_unmod = atif.loads(raw_traj)
    assert isinstance(tdoc_unmod, v2.AtifTrajectoriesDocument)
    assert [json.loads(line) for line in atif.dumps(tdoc_unmod).decode().splitlines()] == traj_lines

    # Replacing tws.steps[0] preserves contiguous step_id order (1, 2) under t1 (not EOF!),
    # and falls back to inheriting tws.session_id with no extra envelope keys.
    tdoc_rep = atif.loads(raw_traj)
    assert isinstance(tdoc_rep, v2.AtifTrajectoriesDocument)
    t1 = tdoc_rep.get_trajectory("t1")
    assert t1 is not None
    t1.steps[0] = t1.steps[0].model_copy(update={"error": v2.ErrorInfo(message="edited")})
    rep_out = [json.loads(line) for line in atif.dumps(tdoc_rep).decode().splitlines()]
    assert [
        (r["type"], r.get("trajectory_id"), r.get("step", {}).get("step_id")) for r in rep_out
    ] == [
        ("meta", None, None),
        ("trajectory", "t1", None),
        ("step", "t1", 1),
        ("step", "t1", 2),
        ("trajectory", "t2", None),
        ("step", "t2", 1),
        ("extension", None, None),
    ]
    assert rep_out[2]["session_id"] == "s1"
    assert "step_env" not in rep_out[2]
    assert rep_out[2]["step"]["error"] == {"message": "edited"}

    # Reversing tws.steps emits steps in reversed list order under t1.
    tdoc_srev = atif.loads(raw_traj)
    assert isinstance(tdoc_srev, v2.AtifTrajectoriesDocument)
    t1_srev = tdoc_srev.get_trajectory("t1")
    assert t1_srev is not None
    t1_srev.steps.reverse()
    srev_out = [json.loads(line) for line in atif.dumps(tdoc_srev).decode().splitlines()]
    assert [
        r["step"]["step_id"]
        for r in srev_out
        if r.get("trajectory_id") == "t1" and r["type"] == "step"
    ] == [
        2,
        1,
    ]

    # Reordering doc.trajectories emits t2 + its steps before t1 + its steps.
    tdoc_trev = atif.loads(raw_traj)
    assert isinstance(tdoc_trev, v2.AtifTrajectoriesDocument)
    tdoc_trev.trajectories.reverse()
    trev_out = [json.loads(line) for line in atif.dumps(tdoc_trev).decode().splitlines()]
    assert [r["trajectory_id"] for r in trev_out if r["type"] == "trajectory"] == ["t2", "t1"]
    assert [(r["type"], r.get("trajectory_id")) for r in trev_out] == [
        ("meta", None),
        ("trajectory", "t2"),
        ("step", "t2"),
        ("trajectory", "t1"),
        ("step", "t1"),
        ("step", "t1"),
        ("extension", None),
    ]

    # Verify precomputed WireModel._default_list_fields fast path (#2).
    assert v2.BlobReference._default_list_fields == frozenset()
    assert v2.ReasoningContent._default_list_fields == frozenset()
    assert "tags" in v2.TrajectoryPatch._default_list_fields
    assert {"content", "actions", "citations", "event_ids"} <= v2.Step._default_list_fields


@pytest.mark.parametrize("buffering", [-1, 0])
@pytest.mark.parametrize("payload_len", [16, 700])
def test_iter_records_yields_immediately_on_open_pipe(buffering: int, payload_len: int) -> None:
    """Flushed newline-terminated events yield immediately while producer keeps pipe open."""
    r_fd, w_fd = os.pipe()
    ev1 = (
        f'{{"type":"event","trajectory_id":"t1","event":{{"event_id":"ev-1","seq":1,'
        f'"timestamp":"2026-10-30T10:00:01Z","step":{{"source":"user",'
        f'"content":[{{"text":"{"x" * payload_len}"}}]}}}}}}\n'
    ).encode()
    ev2 = (
        b'{"type":"event","trajectory_id":"t1","event":{"event_id":"ev-2","seq":2,'
        b'"timestamp":"2026-10-30T10:00:02Z","step":{"source":"agent","content":[{"text":"ok"}]}}}\n'
    )

    rf = os.fdopen(r_fd, "rb", buffering=buffering)
    wf = os.fdopen(w_fd, "wb", buffering=0)
    try:
        wf.write(_META_EVENTS + ev1)
        it = atif.iter_records(rf)

        batch1: list[v2.AtifRecord] = []
        err1: list[BaseException] = []

        def _pull_two() -> None:
            try:
                batch1.append(next(it))
                batch1.append(next(it))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                err1.append(exc)

        t1 = threading.Thread(target=_pull_two, daemon=True)
        t1.start()
        t1.join(timeout=2.0)
        assert not t1.is_alive(), "iter_records() blocked waiting for a second event or EOF"
        assert not err1
        assert len(batch1) == 2
        assert isinstance(batch1[0], v2.MetaRecord)
        assert isinstance(batch1[1], v2.EventRecord)
        assert batch1[1].event.event_id == "ev-1"

        # Producer writes a second event and stays idle again.
        wf.write(ev2)
        batch2: list[v2.AtifRecord] = []
        err2: list[BaseException] = []

        def _pull_one() -> None:
            try:
                batch2.append(next(it))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                err2.append(exc)

        t2 = threading.Thread(target=_pull_one, daemon=True)
        t2.start()
        t2.join(timeout=2.0)
        assert not t2.is_alive(), "iter_records() blocked on second flushed event"
        assert not err2
        assert len(batch2) == 1
        assert isinstance(batch2[0], v2.EventRecord)
        assert batch2[0].event.event_id == "ev-2"

        wf.close()
        assert list(it) == []
    finally:
        if not wf.closed:
            wf.close()
        rf.close()


def test_repeated_meta_conflicting_schema_version_raises() -> None:
    """Repeated events-stream meta with a different schema_version raises AtifDecodeError."""
    meta_v21 = b'{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"events"}}\n'
    conflicting = _META_EVENTS + _EV1 + meta_v21 + _EV2

    with pytest.raises(atif.AtifDecodeError, match="schema_version") as exc_loads:
        atif.loads(conflicting)
    assert exc_loads.value.line == 3

    with pytest.raises(atif.AtifDecodeError, match="schema_version") as exc_iter:
        list(atif.iter_records(io.BytesIO(conflicting)))
    assert exc_iter.value.line == 3

    # Headerless prefix followed by v2.1 meta then conflicting v2.0 meta also raises.
    with pytest.raises(atif.AtifDecodeError, match="schema_version") as exc_late:
        atif.loads(_EV1 + meta_v21 + _META_EVENTS + _EV2)
    assert exc_late.value.line == 3

    # Matching v2.1 repeated meta still takes the INFO reader-repeated-meta path.
    findings: list[atif.Finding] = []
    ok_doc = atif.loads(meta_v21 + _EV1 + meta_v21 + _EV2, on_finding=findings.append)
    assert isinstance(ok_doc, v2.AtifEventsDocument)
    assert ok_doc.meta.schema_version == "ATIF-v2.1"
    assert [f.rule_id for f in findings] == ["reader-repeated-meta"]


def test_event_writer_modes_and_restart_safety(tmp_path: Path) -> None:
    """Default mode='a' resumes without overwriting or duplicating line-1 meta."""
    ev1 = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e1",
            seq=1,
            timestamp="2026-10-30T10:00:01Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="first")]),
        ),
    )
    ev2 = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e2",
            seq=2,
            timestamp="2026-10-30T10:00:02Z",
            step=v2.StepEvent(source="agent", content=[v2.ContentPartEvent(text="second")]),
        ),
    )
    ev3 = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="e3",
            seq=1,
            timestamp="2026-10-30T10:00:03Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="fresh")]),
        ),
    )

    path = tmp_path / "run.atif-e.jsonl"
    with atif.EventWriter(path) as w1:
        w1.write(ev1)

    # Restart with default mode="a" preserves ev1 and skips duplicate meta.
    with atif.EventWriter(path) as w2:
        w2.write(ev2)

    lines = path.read_bytes().splitlines()
    assert len(lines) == 3
    findings: list[atif.Finding] = []
    resumed = atif.load(path, on_finding=findings.append)
    assert isinstance(resumed, v2.AtifEventsDocument)
    assert [e.event.event_id for e in resumed.events] == ["e1", "e2"]
    assert findings == []

    # Conflicting schema_version on mode="a" raises AtifDecodeError without modifying file.
    before = path.read_bytes()
    with pytest.raises(atif.AtifDecodeError, match="schema_version"):
        atif.EventWriter(path, schema_version="ATIF-v2.1")
    assert path.read_bytes() == before

    # Existing trajectories file is rejected on mode="a".
    traj_path = tmp_path / "traj.atif.jsonl"
    traj_path.write_bytes(_META_TRAJ)
    with pytest.raises(atif.AtifDecodeError, match="document_type"):
        atif.EventWriter(traj_path)

    # Unterminated crash-truncated tail is rejected on mode="a" with shard-rotation guidance.
    crashed_path = tmp_path / "crashed.atif-e.jsonl"
    crashed_path.write_bytes(_META_EVENTS + b'{"type":"event","broken')
    with pytest.raises(ValueError, match="shard"):
        atif.EventWriter(crashed_path)
    assert crashed_path.read_bytes() == _META_EVENTS + b'{"type":"event","broken'

    # mode="x" refuses existing path and creates a new one.
    with pytest.raises(FileExistsError):
        atif.EventWriter(path, mode="x")
    excl_path = tmp_path / "excl.atif-e.jsonl"
    with atif.EventWriter(excl_path, mode="x") as wx:
        wx.write(ev1)
    assert len(excl_path.read_bytes().splitlines()) == 2

    # mode="w" explicitly overwrites and writes a fresh header.
    with atif.EventWriter(path, mode="w") as ww:
        ww.write(ev3)
    overwritten = atif.load(path)
    assert isinstance(overwritten, v2.AtifEventsDocument)
    assert [e.event.event_id for e in overwritten.events] == ["e3"]

    # Gzip append writes a second gzip member without a duplicate meta.
    gz_path = tmp_path / "run.atif-e.jsonl.gz"
    with atif.EventWriter(gz_path) as gz1:
        gz1.write(ev1)
    with atif.EventWriter(gz_path) as gz2:
        gz2.write(ev2)
    gz_findings: list[atif.Finding] = []
    gz_doc = atif.load(gz_path, on_finding=gz_findings.append)
    assert isinstance(gz_doc, v2.AtifEventsDocument)
    assert [e.event.event_id for e in gz_doc.events] == ["e1", "e2"]
    assert gz_findings == []

    # Passed-in "ab" file stream skips duplicate meta when non-empty, writes meta when empty.
    ab_path = tmp_path / "stream-ab.atif-e.jsonl"
    with ab_path.open("ab") as fh, atif.EventWriter(fh) as sw1:
        sw1.write(ev1)
    with ab_path.open("ab") as fh, atif.EventWriter(fh) as sw2:
        sw2.write(ev2)
    ab_findings: list[atif.Finding] = []
    ab_doc = atif.load(ab_path, on_finding=ab_findings.append)
    assert isinstance(ab_doc, v2.AtifEventsDocument)
    assert [e.event.event_id for e in ab_doc.events] == ["e1", "e2"]
    assert ab_findings == []

    # Invalid mode raises ValueError.
    with pytest.raises(ValueError, match="Invalid EventWriter mode"):
        atif.EventWriter(io.BytesIO(), mode="r")  # ty: ignore[invalid-argument-type]


def test_event_writer_validates_envelope_identifiers() -> None:
    """EventWriter rejects malformed trajectory/session envelopes before writing any bytes."""
    buf = io.BytesIO()
    step_ev = v2.TrajectoryEvent(
        event_id="e-step",
        timestamp="2026-10-30T10:00:01Z",
        step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="hi")]),
    )
    session_ev = v2.TrajectoryEvent(
        event_id="e-sess",
        timestamp="2026-10-30T10:00:00Z",
        session=v2.SessionPatch(title="demo"),
    )

    with atif.EventWriter(buf, auto_seq=True) as writer:
        header_len = len(buf.getvalue())

        # Trajectory-scoped event with session_id but missing trajectory_id -> ValueError, 0 bytes.
        with pytest.raises(ValueError, match="trajectory_id"):
            writer.write(v2.EventRecord(session_id="s1", event=step_ev))
        assert len(buf.getvalue()) == header_len

        # Empty trajectory_id -> ValueError, 0 bytes.
        with pytest.raises(ValueError, match="trajectory_id"):
            writer.write(v2.EventRecord(trajectory_id="", event=step_ev))
        assert len(buf.getvalue()) == header_len

        # Session-scoped event missing session_id -> ValueError, 0 bytes.
        with pytest.raises(ValueError, match="session_id"):
            writer.write(v2.EventRecord(event=session_ev))
        assert len(buf.getvalue()) == header_len

        # Session-scoped event setting trajectory_id -> ValueError, 0 bytes.
        with pytest.raises(ValueError, match="omit 'trajectory_id'"):
            writer.write(v2.EventRecord(session_id="s1", trajectory_id="t1", event=session_ev))
        assert len(buf.getvalue()) == header_len

        # Valid session-scoped event (omitting trajectory_id) succeeds with seq=1 (unbumped).
        writer.write(v2.EventRecord(session_id="s1", event=session_ev))
        # Valid trajectory-scoped event succeeds with seq=2.
        writer.write(v2.EventRecord(session_id="s1", trajectory_id="t1", event=step_ev))

    doc = atif.loads(buf.getvalue())
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [(e.event.event_id, e.event.seq, e.trajectory_id) for e in doc.events] == [
        ("e-sess", 1, None),
        ("e-step", 2, "t1"),
    ]


@pytest.mark.parametrize("buffering", [-1, 0])
@pytest.mark.parametrize("payload_len", [16, 700])
def test_iter_records_yields_immediately_on_open_gzip_pipe(
    buffering: int, payload_len: int
) -> None:
    """Flushed gzip EventWriter records yield immediately over an open pipe while producer idles."""
    r_fd, w_fd = os.pipe()
    ev1 = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="ev-1",
            seq=1,
            timestamp="2026-10-30T10:00:01Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="x" * payload_len)]),
        ),
    )
    ev2 = v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id="ev-2",
            seq=2,
            timestamp="2026-10-30T10:00:02Z",
            step=v2.StepEvent(source="agent", content=[v2.ContentPartEvent(text="ok")]),
        ),
    )

    rf = os.fdopen(r_fd, "rb", buffering=buffering)
    wf = os.fdopen(w_fd, "wb", buffering=0)
    writer = atif.EventWriter(wf, compress="gzip")
    try:
        writer.write(ev1)
        it = atif.iter_records(rf)

        batch1: list[v2.AtifRecord] = []
        err1: list[BaseException] = []

        def _pull_two() -> None:
            try:
                batch1.append(next(it))
                batch1.append(next(it))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                err1.append(exc)

        t1 = threading.Thread(target=_pull_two, daemon=True)
        t1.start()
        t1.join(timeout=2.0)
        assert not t1.is_alive(), "iter_records() blocked on open gzip pipe after flushed event"
        assert not err1
        assert len(batch1) == 2
        assert isinstance(batch1[0], v2.MetaRecord)
        assert isinstance(batch1[1], v2.EventRecord)
        assert batch1[1].event.event_id == "ev-1"

        # Producer writes a second gzip-flushed event and stays open/idle again.
        writer.write(ev2)
        batch2: list[v2.AtifRecord] = []
        err2: list[BaseException] = []

        def _pull_one() -> None:
            try:
                batch2.append(next(it))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                err2.append(exc)

        t2 = threading.Thread(target=_pull_one, daemon=True)
        t2.start()
        t2.join(timeout=2.0)
        assert not t2.is_alive(), "iter_records() blocked on second gzip-flushed event"
        assert not err2
        assert len(batch2) == 1
        assert isinstance(batch2[0], v2.EventRecord)
        assert batch2[0].event.event_id == "ev-2"

        writer.close()
        wf.close()
        assert list(it) == []
    finally:
        writer.close()
        if not wf.closed:
            wf.close()
        rf.close()


def test_event_writer_gzip_append_verifies_header_and_newline(tmp_path: Path) -> None:
    """Gzip append verifies line-1 meta and trailing newline before writing a new member."""
    # Complete JSON for e2 with NO trailing newline inside a valid gzip file.
    no_nl_gz = tmp_path / "no-newline.atif-e.jsonl.gz"
    raw_no_nl = _META_EVENTS + _EV1 + _EV2.rstrip(b"\n")
    no_nl_bytes = gzip.compress(raw_no_nl, mtime=0)
    no_nl_gz.write_bytes(no_nl_bytes)

    with pytest.raises(ValueError, match="shard"):
        atif.EventWriter(no_nl_gz)
    # Original file remains untouched and still decodes as e1, e2.
    assert no_nl_gz.read_bytes() == no_nl_bytes
    loaded = atif.load(no_nl_gz)
    assert isinstance(loaded, v2.AtifEventsDocument)
    assert [e.event.event_id for e in loaded.events] == ["ev-1", "ev-2"]

    # Truncated gzip member raises ValueError advising shard rotation without mutating file.
    trunc_gz = tmp_path / "truncated.atif-e.jsonl.gz"
    trunc_bytes = gzip.compress(_META_EVENTS + _EV1, mtime=0)[:-8]
    trunc_gz.write_bytes(trunc_bytes)
    with pytest.raises(ValueError, match="shard"):
        atif.EventWriter(trunc_gz)
    assert trunc_gz.read_bytes() == trunc_bytes

    # Conflicting schema_version on existing v2.0 .gz raises AtifDecodeError without mutating file.
    v20_gz = tmp_path / "v20.atif-e.jsonl.gz"
    v20_bytes = gzip.compress(_META_EVENTS + _EV1, mtime=0)
    v20_gz.write_bytes(v20_bytes)
    with pytest.raises(atif.AtifDecodeError, match="schema_version"):
        atif.EventWriter(v20_gz, schema_version="ATIF-v2.1")
    assert v20_gz.read_bytes() == v20_bytes

    # Existing trajectories .gz raises AtifDecodeError.
    traj_gz = tmp_path / "traj.atif.jsonl.gz"
    traj_gz.write_bytes(gzip.compress(_META_TRAJ, mtime=0))
    with pytest.raises(atif.AtifDecodeError, match="document_type"):
        atif.EventWriter(traj_gz)


@pytest.mark.parametrize("suffix", [".atif-e.jsonl", ".atif-e.jsonl.gz"])
def test_event_writer_auto_seq_continues_on_reopen(tmp_path: Path, suffix: str) -> None:
    """Reopening EventWriter(path, auto_seq=True) resumes monotonically from prior max seq."""

    def _ev(eid: str) -> v2.EventRecord:
        return v2.EventRecord(
            trajectory_id="t1",
            event=v2.TrajectoryEvent(
                event_id=eid,
                timestamp="2026-10-30T10:00:01Z",
                step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text=eid)]),
            ),
        )

    path = tmp_path / f"run{suffix}"
    with atif.EventWriter(path, auto_seq=True) as w1:
        w1.write(_ev("e1"))
        w1.write(_ev("e2"))

    # Reopen in default mode="a" with auto_seq=True -> continues at seq=3.
    with atif.EventWriter(path, auto_seq=True) as w2:
        w2.write(_ev("e3"))

    # Third reopen with explicit start_seq > recovered_max_seq -> jumps to seq=10.
    with atif.EventWriter(path, auto_seq=True, start_seq=10) as w3:
        w3.write(_ev("e4"))

    # Explicit start_seq <= recovered_max_seq raises ValueError without modifying the file.
    before = path.read_bytes()
    with pytest.raises(ValueError, match="start_seq"):
        atif.EventWriter(path, auto_seq=True, start_seq=10)
    assert path.read_bytes() == before

    doc = atif.load(path)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [(e.event.event_id, e.event.seq) for e in doc.events] == [
        ("e1", 1),
        ("e2", 2),
        ("e3", 3),
        ("e4", 10),
    ]


def test_event_writer_auto_seq_unreadable_append_stream_requires_start_seq(tmp_path: Path) -> None:
    """Unreadable append streams require start_seq when auto_seq=True; invalid start_seq fails."""

    def _ev(eid: str) -> v2.EventRecord:
        return v2.EventRecord(
            trajectory_id="t1",
            event=v2.TrajectoryEvent(
                event_id=eid,
                timestamp="2026-10-30T10:00:01Z",
                step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text=eid)]),
            ),
        )

    for bad_start in (0, -5, True):
        with pytest.raises(ValueError, match="start_seq"):
            atif.EventWriter(io.BytesIO(), auto_seq=True, start_seq=bad_start)

    path = tmp_path / "ab-auto-seq.atif-e.jsonl"
    with atif.EventWriter(path, auto_seq=True) as w1:
        w1.write(_ev("e1"))
        w1.write(_ev("e2"))

    # Opening an unreadable "ab" stream without start_seq raises ValueError.
    with path.open("ab") as fh, pytest.raises(ValueError, match="start_seq"):
        atif.EventWriter(fh, auto_seq=True)

    # Providing start_seq=3 succeeds and yields strictly monotonic [1, 2, 3].
    with path.open("ab") as fh, atif.EventWriter(fh, auto_seq=True, start_seq=3) as w2:
        w2.write(_ev("e3"))

    doc = atif.load(path)
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [(e.event.event_id, e.event.seq) for e in doc.events] == [
        ("e1", 1),
        ("e2", 2),
        ("e3", 3),
    ]


def _make_seqless_event(eid: str, text: str | None = None) -> v2.EventRecord:
    return v2.EventRecord(
        trajectory_id="t1",
        event=v2.TrajectoryEvent(
            event_id=eid,
            timestamp="2026-10-30T10:00:01Z",
            step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text=text or eid)]),
        ),
    )


def _assert_events_123(data: bytes | Path) -> None:
    findings: list[atif.Finding] = []
    doc = (
        atif.load(data, on_finding=findings.append)
        if isinstance(data, Path)
        else atif.loads(data, on_finding=findings.append)
    )
    assert isinstance(doc, v2.AtifEventsDocument)
    assert [(e.event.event_id, e.event.seq) for e in doc.events] == [
        ("e1", 1),
        ("e2", 2),
        ("e3", 3),
    ]
    assert findings == []
    records = list(atif.iter_records(data if isinstance(data, Path) else io.BytesIO(data)))
    assert sum(isinstance(r, v2.MetaRecord) for r in records) == 1


def test_event_writer_append_seekable_streams_mid_file_and_start(tmp_path: Path) -> None:
    """Readable+seekable streams in mode='a' inspect through EOF and append at EOF."""
    # 1. r+b positioned mid-file after reading header.
    rb_mid = tmp_path / "rb-mid.atif-e.jsonl"
    with atif.EventWriter(rb_mid, auto_seq=True) as w:
        w.write(_make_seqless_event("e1"))
        w.write(_make_seqless_event("e2"))
    with rb_mid.open("r+b") as fh:
        assert fh.readline()
        with atif.EventWriter(fh, mode="a", auto_seq=True) as w:
            w.write(_make_seqless_event("e3"))
    _assert_events_123(rb_mid)

    # 2. r+b positioned at byte 0 on a non-empty file.
    rb_zero = tmp_path / "rb-zero.atif-e.jsonl"
    with atif.EventWriter(rb_zero, auto_seq=True) as w:
        w.write(_make_seqless_event("e1"))
        w.write(_make_seqless_event("e2"))
    with rb_zero.open("r+b") as fh:
        assert fh.tell() == 0
        with atif.EventWriter(fh, mode="a", auto_seq=True) as w:
            w.write(_make_seqless_event("e3"))
    _assert_events_123(rb_zero)

    # 3. a+b positioned mid-file after reading header.
    ab_mid = tmp_path / "ab-mid.atif-e.jsonl"
    with atif.EventWriter(ab_mid, auto_seq=True) as w:
        w.write(_make_seqless_event("e1"))
        w.write(_make_seqless_event("e2"))
    with ab_mid.open("a+b") as fh:
        fh.seek(0)
        assert fh.readline()
        with atif.EventWriter(fh, mode="a", auto_seq=True) as w:
            w.write(_make_seqless_event("e3"))
    _assert_events_123(ab_mid)

    # 4. Gzip r+b positioned mid-file.
    gz_mid = tmp_path / "gz-mid.atif-e.jsonl.gz"
    with atif.EventWriter(gz_mid, auto_seq=True) as w:
        w.write(_make_seqless_event("e1"))
        w.write(_make_seqless_event("e2"))
    with gz_mid.open("r+b") as fh:
        assert len(fh.read(12)) == 12
        with atif.EventWriter(fh, mode="a", auto_seq=True, compress="gzip") as w:
            w.write(_make_seqless_event("e3"))
    _assert_events_123(gz_mid)

    # 5. BytesIO, StringIO, and text r+ file (mid-file and at offset 0).
    seed_buf = io.BytesIO()
    with atif.EventWriter(seed_buf, auto_seq=True) as w:
        w.write(_make_seqless_event("e1", "héllo"))
        w.write(_make_seqless_event("e2"))
    seed_bytes = seed_buf.getvalue()
    seed_text = seed_bytes.decode("utf-8")

    for seek_mid in (True, False):
        bio = io.BytesIO(seed_bytes)
        if seek_mid:
            assert bio.readline()
        else:
            bio.seek(0)
        with atif.EventWriter(bio, mode="a", auto_seq=True) as w:
            w.write(_make_seqless_event("e3"))
        _assert_events_123(bio.getvalue())

        sio = io.StringIO(seed_text)
        if seek_mid:
            assert sio.readline()
        else:
            sio.seek(0)
        with atif.EventWriter(sio, mode="a", auto_seq=True) as w:
            w.write(_make_seqless_event("e3"))
        _assert_events_123(sio.getvalue().encode("utf-8"))

        txt_path = tmp_path / f"text-{'mid' if seek_mid else 'zero'}.atif-e.jsonl"
        txt_path.write_text(seed_text, encoding="utf-8")
        with txt_path.open("r+", encoding="utf-8") as tfh:
            if seek_mid:
                assert tfh.readline()
            else:
                assert tfh.tell() == 0
            with atif.EventWriter(tfh, mode="a", auto_seq=True) as w:
                w.write(_make_seqless_event("e3"))
        _assert_events_123(txt_path)

    # Empty r+b and r+ streams stay at 0 and emit line-1 meta cleanly.
    empty_bin = tmp_path / "empty.atif-e.jsonl"
    empty_bin.write_bytes(b"")
    with empty_bin.open("r+b") as fh, atif.EventWriter(fh, mode="a", auto_seq=True) as w:
        w.write(_make_seqless_event("e1"))
        w.write(_make_seqless_event("e2"))
        w.write(_make_seqless_event("e3"))
    _assert_events_123(empty_bin)


def test_event_writer_append_seekable_stream_error_restores_cursor(tmp_path: Path) -> None:
    """Failed inspection or invalid start_seq on a mid-file stream preserves bytes and tell()."""
    # Invalid header (wrong schema_version).
    bad_hdr = tmp_path / "bad-hdr.atif-e.jsonl"
    bad_hdr_bytes = _META_EVENTS + _EV1 + _EV2
    bad_hdr.write_bytes(bad_hdr_bytes)
    with bad_hdr.open("r+b") as fh:
        fh.readline()
        saved = fh.tell()
        with pytest.raises(atif.AtifDecodeError, match="schema_version"):
            atif.EventWriter(fh, mode="a", schema_version="ATIF-v2.1")
        assert fh.tell() == saved
    assert bad_hdr.read_bytes() == bad_hdr_bytes

    # Missing trailing newline after saved_pos.
    no_nl = tmp_path / "no-nl.atif-e.jsonl"
    no_nl_bytes = _META_EVENTS + _EV1 + _EV2.rstrip(b"\n")
    no_nl.write_bytes(no_nl_bytes)
    with no_nl.open("r+b") as fh:
        fh.readline()
        saved = fh.tell()
        with pytest.raises(ValueError, match="shard"):
            atif.EventWriter(fh, mode="a", auto_seq=True)
        assert fh.tell() == saved
    assert no_nl.read_bytes() == no_nl_bytes

    # start_seq <= recovered_max_seq (found after saved_pos) restores cursor on binary and text.
    with bad_hdr.open("r+b") as fh:
        fh.readline()
        saved = fh.tell()
        with pytest.raises(ValueError, match="start_seq"):
            atif.EventWriter(fh, mode="a", auto_seq=True, start_seq=2)
        assert fh.tell() == saved
    assert bad_hdr.read_bytes() == bad_hdr_bytes

    with bad_hdr.open("r+", encoding="utf-8") as tfh:
        tfh.readline()
        saved_cookie = tfh.tell()
        with pytest.raises(ValueError, match="start_seq"):
            atif.EventWriter(tfh, mode="a", auto_seq=True, start_seq=2)
        assert tfh.tell() == saved_cookie
    assert bad_hdr.read_bytes() == bad_hdr_bytes

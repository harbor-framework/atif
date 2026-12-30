"""Tests for zero-dependency core ``atif`` and optional ``atif[pydantic]`` gating."""

from __future__ import annotations

import gzip
import importlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

import atif
from atif._optional import require_pydantic
from atif.errors import (
    AtifDecodeError,
    AtifError,
    LimitExceededError,
    MissingExtraError,
    UnsupportedFormatError,
    UnsupportedVersionError,
)
from atif.findings import Finding, Severity

HAS_PYDANTIC = importlib.util.find_spec("pydantic") is not None

_META_EVENTS: dict[str, Any] = {
    "type": "meta",
    "meta": {
        "schema_version": "ATIF-v2.0",
        "document_type": "events",
        "create_time": "2026-10-30T10:00:00Z",
    },
}
_META_TRAJ: dict[str, Any] = {
    "type": "meta",
    "meta": {
        "schema_version": "ATIF-v2.0",
        "document_type": "trajectories",
    },
}


def _ev_dict(
    event_id: str,
    *,
    trajectory_id: str = "t1",
    seq: int | None = None,
    text: str = "hi",
    session_id: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event_id": event_id,
        "timestamp": "2026-10-30T10:00:01Z",
        "step": {"source": "user", "content": [{"text": text}]},
    }
    if seq is not None:
        event["seq"] = seq
    rec: dict[str, Any] = {
        "type": "event",
        "trajectory_id": trajectory_id,
        "event": event,
    }
    if session_id is not None:
        rec["session_id"] = session_id
    return rec


def _ndjson(*records: dict[str, Any]) -> bytes:
    return (
        "\n".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) for r in records).encode(
            "utf-8"
        )
        + b"\n"
    )


def _assert_missing_pydantic(exc: BaseException) -> None:
    assert isinstance(exc, MissingExtraError)
    assert isinstance(exc, ImportError)
    assert isinstance(exc, AtifError)
    assert exc.package == "pydantic"
    assert exc.extra == "pydantic"
    assert "atif[pydantic]" in str(exc)


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


def test_core_imports_never_load_pydantic() -> None:
    """Core modules import cleanly without loading ``pydantic``."""
    import atif.blobs
    import atif.codec
    import atif.errors
    import atif.findings

    assert atif.MissingExtraError is MissingExtraError
    assert atif.iter_raw_records is atif.codec.iter_raw_records
    assert atif.write_raw_records is atif.codec.write_raw_records
    assert atif.blobs.BlobStore is not None
    assert atif.findings.Finding is Finding
    assert atif.errors.AtifError is AtifError
    if not HAS_PYDANTIC:
        assert "pydantic" not in sys.modules

    proc = _run_python(
        "import sys\n"
        "import atif, atif.errors, atif.findings, atif.blobs, atif.codec\n"
        "_ = (atif.MissingExtraError, atif.EventWriter, atif.iter_raw_records, "
        "atif.write_raw_records, atif.detect_format, atif.BlobStore, atif.Finding)\n"
        "assert 'pydantic' not in sys.modules, 'pydantic was imported'\n"
        "assert 'pydantic_core' not in sys.modules, 'pydantic_core was imported'\n"
    )
    assert proc.returncode == 0, proc.stderr


def test_missing_extra_error_and_require_pydantic_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``MissingExtraError`` formats cleanly and ``require_pydantic`` preserves unrelated errors."""
    err_plain = MissingExtraError(package="pydantic", extra="pydantic")
    _assert_missing_pydantic(err_plain)
    assert err_plain.feature is None
    assert "required but is not installed" in str(err_plain)
    assert "uv pip install 'atif[pydantic]'" in str(err_plain)
    assert "uv add 'atif[pydantic]'" in str(err_plain)

    err_feat = MissingExtraError(
        package="pydantic", extra="pydantic", feature="atif.v2", hint="See README."
    )
    assert err_feat.feature == "atif.v2"
    assert "required for atif.v2 but is not installed" in str(err_feat)
    assert str(err_feat).endswith("See README.")

    def _raise_pydantic_core(_name: str) -> Any:
        raise ModuleNotFoundError("No module named 'pydantic_core'", name="pydantic_core._pydantic")

    monkeypatch.setattr(importlib, "import_module", _raise_pydantic_core)
    with pytest.raises(MissingExtraError) as exc_info:
        require_pydantic("atif.v2")
    _assert_missing_pydantic(exc_info.value)
    assert exc_info.value.feature == "atif.v2"

    def _raise_unrelated(_name: str) -> Any:
        raise ModuleNotFoundError("No module named 'unrelated_dep'", name="unrelated_dep")

    monkeypatch.setattr(importlib, "import_module", _raise_unrelated)
    with pytest.raises(ModuleNotFoundError) as other_info:
        require_pydantic("atif.v2")
    assert not isinstance(other_info.value, MissingExtraError)
    assert other_info.value.name == "unrelated_dep"


def test_event_writer_mapping_basic_proxy_and_auto_seq(tmp_path: Path) -> None:
    """``EventWriter`` handles dicts, read-only ``MappingProxyType``, sessions, extensions, seq."""
    path = tmp_path / "events.atif-e.jsonl"
    ev1 = _ev_dict("e1", text="hello")
    ev2 = _ev_dict("e2", seq=5, text="explicit")
    ev3 = _ev_dict("e3", text="after-explicit")
    sess_proxy = types.MappingProxyType(
        {
            "type": "event",
            "session_id": "s1",
            "event": types.MappingProxyType(
                {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "session": types.MappingProxyType({"title": "demo"}),
                }
            ),
        }
    )
    ext = {
        "type": "extension",
        "extension": {"namespace": "com.example.note", "data": {"ok": True}},
    }
    header_ext = types.MappingProxyType({"com.example.hdr": types.MappingProxyType({"version": 1})})

    with atif.EventWriter(
        path,
        create_time="2026-10-30T10:00:00Z",
        extensions=header_ext,
        auto_seq=True,
        mode="x",
    ) as writer:
        writer.write(sess_proxy)
        writer.write(ev1)

        # Failed writes must leave file untouched and must NOT advance auto_seq.
        before = path.read_bytes()
        with pytest.raises(ValueError, match="Non-finite float"):
            writer.write(
                {
                    "type": "event",
                    "trajectory_id": "t1",
                    "event": {
                        "event_id": "e-nan",
                        "timestamp": "2026-10-30T10:00:01Z",
                        "extensions": {"com.example.x": {"bad": float("nan")}},
                    },
                }
            )
        with pytest.raises(ValueError, match="trajectory_id"):
            writer.write({"type": "event", "event": {"event_id": "e-noid"}})
        assert path.read_bytes() == before

        writer.write(ext)
        writer.write(ev2)
        writer.write(ev3)

    # Caller dicts were never mutated by auto_seq.
    assert "seq" not in ev1["event"]
    assert "seq" not in ev3["event"]

    records = list(atif.iter_raw_records(path))
    assert records[0] == {
        "type": "meta",
        "meta": {
            "schema_version": "ATIF-v2.0",
            "document_type": "events",
            "create_time": "2026-10-30T10:00:00Z",
            "extensions": {"com.example.hdr": {"version": 1}},
        },
    }
    assert records[1]["session_id"] == "s1"
    assert records[1]["event"]["seq"] == 1
    assert records[2]["event"]["seq"] == 2
    assert records[3] == ext
    assert records[4]["event"]["seq"] == 5
    assert records[5]["event"]["seq"] == 6

    # mode="x" refuses existing path; mode="w" overwrites cleanly.
    with pytest.raises(FileExistsError):
        atif.EventWriter(path, mode="x")
    with atif.EventWriter(path, mode="w", auto_seq=True, start_seq=4) as writer:
        writer.write(_ev_dict("e-fresh"))
    fresh = list(atif.iter_raw_records(path))
    assert len(fresh) == 2
    assert fresh[1]["event"]["seq"] == 4


@pytest.mark.parametrize("suffix", [".atif-e.jsonl", ".atif-e.jsonl.gz"])
def test_event_writer_resume_and_streams_zero_dep(tmp_path: Path, suffix: str) -> None:
    """``EventWriter`` resumes ``mode='a'`` + ``auto_seq`` on plain/gzip files and streams."""
    path = tmp_path / f"run{suffix}"
    with atif.EventWriter(path, auto_seq=True) as w1:
        w1.write(_ev_dict("e1"))
        w1.write(_ev_dict("e2"))
    with atif.EventWriter(path, auto_seq=True) as w2:
        w2.write(_ev_dict("e3"))
    with atif.EventWriter(path, auto_seq=True, start_seq=10) as w3:
        w3.write(_ev_dict("e4"))
    with pytest.raises(ValueError, match="start_seq"):
        atif.EventWriter(path, auto_seq=True, start_seq=10)
    with pytest.raises(AtifDecodeError, match="schema_version"):
        atif.EventWriter(path, schema_version="ATIF-v2.1")

    recs = list(atif.iter_raw_records(path))
    assert [(r["event"]["event_id"], r["event"]["seq"]) for r in recs[1:]] == [
        ("e1", 1),
        ("e2", 2),
        ("e3", 3),
        ("e4", 10),
    ]

    # BytesIO, StringIO, and r+b (including append resume on mid-file and EOF streams).
    bbuf = io.BytesIO()
    with atif.EventWriter(bbuf, auto_seq=True) as bw:
        bw.write(_ev_dict("b1"))
        bw.write(_ev_dict("b2"))
    bbuf.seek(0)
    assert bbuf.readline()
    with atif.EventWriter(bbuf, auto_seq=True, mode="a") as bw2:
        bw2.write(_ev_dict("b3"))
    brecs = list(atif.iter_raw_records(io.BytesIO(bbuf.getvalue())))
    assert [(r["event"]["event_id"], r["event"]["seq"]) for r in brecs[1:]] == [
        ("b1", 1),
        ("b2", 2),
        ("b3", 3),
    ]

    sbuf = io.StringIO()
    with atif.EventWriter(sbuf, auto_seq=True) as sw:
        sw.write(_ev_dict("s1"))
        sw.write(_ev_dict("s2"))
    sbuf.seek(0)
    assert sbuf.readline()
    with atif.EventWriter(sbuf, auto_seq=True, mode="a") as sw2:
        sw2.write(_ev_dict("s3"))
    srecs = list(atif.iter_raw_records(io.StringIO(sbuf.getvalue())))
    assert [(r["event"]["event_id"], r["event"]["seq"]) for r in srecs[1:]] == [
        ("s1", 1),
        ("s2", 2),
        ("s3", 3),
    ]

    mid_path = tmp_path / f"mid{suffix}"
    with atif.EventWriter(mid_path, auto_seq=True) as mw1:
        mw1.write(_ev_dict("m1"))
        mw1.write(_ev_dict("m2"))
    compress_opt = "gzip" if suffix.endswith(".gz") else "none"
    with mid_path.open("r+b") as fh:
        assert fh.read(12) if compress_opt == "gzip" else fh.readline()
        with atif.EventWriter(fh, auto_seq=True, mode="a", compress=compress_opt) as mw2:
            mw2.write(_ev_dict("m3"))
    mrecs = list(atif.iter_raw_records(mid_path))
    assert [(r["event"]["event_id"], r["event"]["seq"]) for r in mrecs[1:]] == [
        ("m1", 1),
        ("m2", 2),
        ("m3", 3),
    ]

    with pytest.raises(ValueError, match="gzip"):
        atif.EventWriter(io.StringIO(), compress="gzip")


def test_event_writer_validation_errors_zero_dep(tmp_path: Path) -> None:
    """``EventWriter`` validates header args, envelopes, seq types, and strict JSON rules."""
    for bad_sv in ("ATIF-v1.8", "ATIF-v3.0", "bad", 123):
        with pytest.raises(ValueError, match="schema_version"):
            atif.EventWriter(io.BytesIO(), schema_version=bad_sv)  # ty: ignore[invalid-argument-type]

    for bad_ts in ("not-a-timestamp", "2026-10-30T10:00:00Z\ud800", 123):
        with pytest.raises(ValueError):
            atif.EventWriter(io.BytesIO(), create_time=bad_ts)  # ty: ignore[invalid-argument-type]

    for bad_ext in ("nope", {1: {}}, {"com.example.x": "not-a-map"}):
        with pytest.raises(ValueError, match="extensions"):
            atif.EventWriter(io.BytesIO(), extensions=bad_ext)  # ty: ignore[invalid-argument-type]

    # Unterminated tail refused on append.
    crashed = tmp_path / "crashed.atif-e.jsonl"
    crashed.write_bytes(_ndjson(_META_EVENTS) + b'{"type":"event","partial')
    with pytest.raises(ValueError, match="shard"):
        atif.EventWriter(crashed)

    buf = io.BytesIO()
    with atif.EventWriter(buf, auto_seq=True) as writer:
        # Invalid record types in Mapping.
        for bad_type in ("meta", "step", "trajectory", "", None, 42):
            with pytest.raises(ValueError, match="type"):
                writer.write({"type": bad_type})

        # Missing or non-mapping event / extension payloads.
        for bad_payload in (
            {"type": "event", "trajectory_id": "t1"},
            {"type": "event", "trajectory_id": "t1", "event": "oops"},
            {"type": "extension"},
            {"type": "extension", "extension": [1, 2]},
        ):
            with pytest.raises(ValueError):
                writer.write(bad_payload)

        # Envelope identifier violations.
        for bad_env in (
            {"type": "event", "event": {"event_id": "e1"}},
            {"type": "event", "trajectory_id": "", "event": {"event_id": "e1"}},
            {"type": "event", "trajectory_id": 99, "event": {"event_id": "e1"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "session_id": 99,
                "event": {"event_id": "e1"},
            },
            {"type": "event", "event": {"event_id": "e1", "session": {"title": "x"}}},
            {
                "type": "event",
                "session_id": "",
                "event": {"event_id": "e1", "session": {"title": "x"}},
            },
            {
                "type": "event",
                "session_id": "s1",
                "trajectory_id": "t1",
                "event": {"event_id": "e1", "session": {"title": "x"}},
            },
        ):
            with pytest.raises(ValueError):
                writer.write(bad_env)

        # Invalid seq values (bool, str, float).
        for bad_seq in (True, False, "1", 1.5):
            with pytest.raises(ValueError, match="seq"):
                writer.write(
                    {
                        "type": "event",
                        "trajectory_id": "t1",
                        "event": {"event_id": "e1", "seq": bad_seq},
                    }
                )

        # Non-finite floats and lone surrogates -> ValueError.
        for bad_val in (float("nan"), float("inf"), float("-inf"), "bad\ud800"):
            with pytest.raises(ValueError):
                writer.write(_ev_dict("e1", text=bad_val))  # ty: ignore[invalid-argument-type]
        with pytest.raises(ValueError, match="surrogate"):
            writer.write(
                {
                    "type": "extension",
                    "extension": {"namespace": "com.example.s", "data": {"k\udc00": 1}},
                }
            )

        # Non-string keys and non-JSON values -> TypeError.
        with pytest.raises(TypeError, match="must be str"):
            writer.write(
                {
                    "type": "extension",
                    "extension": {"namespace": "com.example.k", "data": {1: "v"}},
                }
            )
        for bad_obj in (Path("/tmp/x"), {1, 2}, (1, 2), object()):
            with pytest.raises(TypeError):
                writer.write(
                    {
                        "type": "extension",
                        "extension": {"namespace": "com.example.o", "data": {"v": bad_obj}},
                    }
                )

        # Non-mapping inputs -> TypeError mentioning Mapping.
        for non_map in (123, "hello", [], object()):
            with pytest.raises(TypeError, match="Mapping"):
                writer.write(non_map)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("compress", ["none", "gzip"])
def test_event_writer_and_iter_raw_records_live_pipe(compress: str) -> None:
    """Flushed records stream immediately across an open pipe (plain and gzip) before EOF."""
    r_fd, w_fd = os.pipe()
    rf = os.fdopen(r_fd, "rb")
    wf = os.fdopen(w_fd, "wb", buffering=0)
    writer = atif.EventWriter(wf, compress=compress, auto_seq=True)  # ty: ignore[invalid-argument-type]
    try:
        writer.write(_ev_dict("e1", text="first"))
        it = atif.iter_raw_records(rf)
        got: list[dict[str, Any]] = []
        errs: list[BaseException] = []

        def _pull(count: int) -> None:
            try:
                for _ in range(count):
                    got.append(next(it))
            except BaseException as exc:
                errs.append(exc)

        t1 = threading.Thread(target=_pull, args=(2,), daemon=True)
        t1.start()
        t1.join(timeout=2.0)
        assert not t1.is_alive(), "iter_raw_records() blocked waiting for EOF"
        assert not errs
        assert [r["type"] for r in got] == ["meta", "event"]
        assert got[1]["event"]["seq"] == 1

        writer.write(_ev_dict("e2", text="second"))
        t2 = threading.Thread(target=_pull, args=(1,), daemon=True)
        t2.start()
        t2.join(timeout=2.0)
        assert not t2.is_alive(), "iter_raw_records() blocked on second flushed event"
        assert not errs
        assert got[2]["event"]["event_id"] == "e2"
        assert got[2]["event"]["seq"] == 2

        writer.close()
        wf.close()
        assert list(it) == []
    finally:
        writer.close()
        if not wf.closed:
            wf.close()
        rf.close()


def test_iter_raw_records_write_raw_records_and_detect_format(tmp_path: Path) -> None:
    """Raw reader/writer and ``detect_format`` cover round-trips, recovery, policies, and errors."""
    ev1 = _ev_dict("e1", seq=1, text="alpha")
    ev2 = _ev_dict("e2", seq=2, text="beta")
    items = [_META_EVENTS, types.MappingProxyType(ev1), ev2]

    plain_path = tmp_path / "out.atif-e.jsonl"
    gz_path = tmp_path / "out.atif-e.jsonl.gz"
    atif.write_raw_records(items, plain_path, atomic=True)
    atif.write_raw_records(items, gz_path, atomic=True)

    assert atif.detect_format(plain_path) == atif.DetectedFormat(
        kind="v2_events", schema_version="ATIF-v2.0", headerless=False, compression="none"
    )
    assert atif.detect_format(gz_path) == atif.DetectedFormat(
        kind="v2_events", schema_version="ATIF-v2.0", headerless=False, compression="gzip"
    )
    assert list(atif.iter_raw_records(plain_path)) == [_META_EVENTS, ev1, ev2]
    assert list(atif.iter_raw_records(gz_path)) == [_META_EVENTS, ev1, ev2]

    # write_raw_records error checks.
    with pytest.raises(TypeError, match="Mapping"):
        atif.write_raw_records(["not-a-map"], io.BytesIO())  # ty: ignore[invalid-argument-type]
    for bad in ({}, {"type": ""}, {"type": 7}):
        with pytest.raises(ValueError, match="type"):
            atif.write_raw_records([bad], io.BytesIO())
    for bad in ({"type": "event", "x": float("inf")}, {"type": "event", "x": "\ud800"}):
        with pytest.raises(ValueError):
            atif.write_raw_records([bad], io.BytesIO())
    with pytest.raises(TypeError, match="must be str"):
        bad_key_rec: dict[Any, Any] = {"type": "event", 1: "x"}
        atif.write_raw_records([bad_key_rec], io.BytesIO())

    # Raw reader does not coerce protojson string ints.
    proto_ev = _ev_dict("ep")
    proto_ev["event"]["seq"] = "7"
    raw_recs = list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS, proto_ev))))
    assert raw_recs[1]["event"]["seq"] == "7"

    # Headerless events -> reader-headerless-stream.
    hl_findings: list[Finding] = []
    hl = list(atif.iter_raw_records(io.BytesIO(_ndjson(ev1, ev2)), on_finding=hl_findings.append))
    assert hl == [ev1, ev2]
    assert [f.rule_id for f in hl_findings] == ["reader-headerless-stream"]

    # Repeated compatible meta -> skipped with reader-repeated-meta; mismatches raise with line.
    rep_findings: list[Finding] = []
    rep = list(
        atif.iter_raw_records(
            io.BytesIO(_ndjson(_META_EVENTS, ev1, _META_EVENTS, ev2)),
            on_finding=rep_findings.append,
        )
    )
    assert rep == [_META_EVENTS, ev1, ev2]
    assert [f.rule_id for f in rep_findings] == ["reader-repeated-meta"]

    meta_v21 = {"type": "meta", "meta": {"schema_version": "ATIF-v2.1", "document_type": "events"}}
    with pytest.raises(AtifDecodeError, match="schema_version") as sv_err:
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS, ev1, meta_v21))))
    assert sv_err.value.line == 3

    with pytest.raises(AtifDecodeError, match="document_type") as dt_err:
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS, ev1, _META_TRAJ))))
    assert dt_err.value.line == 3

    # Duplicate meta in trajectories raises.
    with pytest.raises(AtifDecodeError) as dup_err:
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_TRAJ, _META_TRAJ))))
    assert dup_err.value.line == 2

    # Truncated final line -> reader-truncated-tail; mid-stream corrupt raises with line.
    trunc_findings: list[Finding] = []
    trunc = list(
        atif.iter_raw_records(
            io.BytesIO(_ndjson(_META_EVENTS, ev1) + b'{"type":"event","cut'),
            on_finding=trunc_findings.append,
        )
    )
    assert trunc == [_META_EVENTS, ev1]
    assert [f.rule_id for f in trunc_findings] == ["reader-truncated-tail"]
    assert trunc_findings[0].severity == Severity.WARNING

    with pytest.raises(AtifDecodeError) as mid_err:
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS) + b"{bad\n" + _ndjson(ev1))))
    assert mid_err.value.line == 2

    # Truncated gzip tail in events is tolerated; trajectories rejects it.
    trunc_gz = gzip.compress(_ndjson(_META_EVENTS, ev1, ev2), mtime=0)[:-10]
    gz_findings: list[Finding] = []
    gz_recs = list(atif.iter_raw_records(io.BytesIO(trunc_gz), on_finding=gz_findings.append))
    assert len(gz_recs) >= 2
    assert any(f.rule_id == "reader-truncated-tail" for f in gz_findings)

    # Unknown record policies: skip, preserve, error.
    unk = {"type": "future_rec", "v": 1}
    unk_bytes = _ndjson(_META_EVENTS, ev1, unk, ev2)
    skip_findings: list[Finding] = []
    assert list(atif.iter_raw_records(io.BytesIO(unk_bytes), on_finding=skip_findings.append)) == [
        _META_EVENTS,
        ev1,
        ev2,
    ]
    assert [f.rule_id for f in skip_findings] == ["reader-skipped-unknown-record"]
    assert list(atif.iter_raw_records(io.BytesIO(unk_bytes), unknown="preserve")) == [
        _META_EVENTS,
        ev1,
        unk,
        ev2,
    ]
    with pytest.raises(AtifDecodeError) as unk_err:
        list(atif.iter_raw_records(io.BytesIO(unk_bytes), unknown="error"))
    assert unk_err.value.line == 3

    # ReadLimits, v1 rejection, ATIF-v3.0, non-object JSON, bad type, NaN, surrogates.
    with pytest.raises(LimitExceededError):
        list(
            atif.iter_raw_records(
                io.BytesIO(_ndjson(_META_EVENTS, ev1)),
                limits=atif.ReadLimits(max_line_bytes=48),
            )
        )

    v1_bytes = json.dumps({"schema_version": "ATIF-v1.8", "steps": []}).encode("utf-8")
    with pytest.raises(UnsupportedFormatError):
        list(atif.iter_raw_records(io.BytesIO(v1_bytes)))
    with pytest.raises(UnsupportedFormatError):
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS)), format="v1_trajectory"))

    v3_bytes = b'{"type":"meta","meta":{"schema_version":"ATIF-v3.0","document_type":"events"}}\n'
    with pytest.raises(UnsupportedVersionError) as v3_err:
        list(atif.iter_raw_records(io.BytesIO(v3_bytes)))
    assert v3_err.value.schema_version == "ATIF-v3.0"
    with pytest.raises(UnsupportedVersionError):
        list(atif.iter_raw_records(io.BytesIO(v3_bytes), format="v2_events"))

    for bad_line in (b"[1,2]\n", b'"str"\n', b"42\n", b"{}\n", b'{"type":123}\n', b'{"type":""}\n'):
        with pytest.raises(AtifDecodeError) as bad_err:
            list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS) + bad_line)))
        assert bad_err.value.line == 2

    nan_line = b'{"type":"extension","extension":{"namespace":"com.x","data":{"v":NaN}}}\n'
    with pytest.raises(AtifDecodeError, match="RFC 8259") as nan_err:
        list(atif.iter_raw_records(io.BytesIO(_ndjson(_META_EVENTS) + nan_line)))
    assert nan_err.value.line == 2

    surr_line = b'{"type":"extension","extension":{"namespace":"com.x","data":{"s":"a\\ud800b"}}}\n'
    surr_findings: list[Finding] = []
    surr_recs = list(
        atif.iter_raw_records(
            io.BytesIO(_ndjson(_META_EVENTS) + surr_line), on_finding=surr_findings.append
        )
    )
    assert surr_recs[1]["extension"]["data"]["s"] == "a\ufffdb"
    assert [f.rule_id for f in surr_findings] == ["reader-replaced-surrogate"]


@pytest.mark.skipif(HAS_PYDANTIC, reason="requires environment without pydantic")
@pytest.mark.parametrize(
    "module_name",
    [
        "atif.v1",
        "atif.v1.trajectory",
        "atif.v1.validator",
        "atif.v2",
        "atif.v2.models",
        "atif.validation",
        "atif.hydration",
        "atif.consolidation",
        "atif.migration",
        "atif.normalization",
    ],
)
def test_pydantic_modules_raise_missing_extra_error(module_name: str) -> None:
    """Importing any Pydantic-backed module without ``pydantic`` raises ``MissingExtraError``."""
    with pytest.raises(MissingExtraError) as exc_info:
        importlib.import_module(module_name)
    _assert_missing_pydantic(exc_info.value)


@pytest.mark.skipif(HAS_PYDANTIC, reason="requires environment without pydantic")
def test_deprecated_v1_attr_and_typed_codec_raise_missing_extra_error(tmp_path: Path) -> None:
    """Deprecated ``atif.ToolCall`` and every typed codec function raise ``MissingExtraError``."""
    with (
        pytest.warns(DeprecationWarning, match=r"atif\.v1\.ToolCall"),
        pytest.raises(MissingExtraError) as tc_err,
    ):
        _ = atif.ToolCall  # ty: ignore[missing-attribute]
    _assert_missing_pydantic(tc_err.value)

    untouched = tmp_path / "should-not-exist.atif-e.jsonl"
    raw = _ndjson(_META_EVENTS)
    calls: list[Any] = [
        lambda: atif.parse_record(raw.strip()),
        lambda: atif.dump_record(object()),  # ty: ignore[invalid-argument-type]
        lambda: atif.iter_records(io.BytesIO(raw)),
        lambda: list(atif.iter_records(io.BytesIO(raw))),
        lambda: atif.write_records([], untouched),
        lambda: atif.load(io.BytesIO(raw)),
        lambda: atif.load_trajectories(io.BytesIO(raw)),
        lambda: atif.loads(raw),
        lambda: atif.dump(object(), io.BytesIO()),  # ty: ignore[invalid-argument-type]
        lambda: atif.dumps(object()),  # ty: ignore[invalid-argument-type]
    ]
    for fn in calls:
        with pytest.raises(MissingExtraError) as exc_info:
            fn()
        _assert_missing_pydantic(exc_info.value)
    assert not untouched.exists()


@pytest.mark.skipif(not HAS_PYDANTIC, reason="requires atif[pydantic] extra")
def test_mixed_writer_validation_and_lazy_no_import_when_pydantic_installed(tmp_path: Path) -> None:
    """Mixed dict/model writes validate cleanly, and raw I/O stays free of ``pydantic`` imports."""
    from atif import v2

    path = tmp_path / "mixed.atif-e.jsonl"
    with atif.EventWriter(path, create_time="2026-10-30T10:00:00Z", auto_seq=True) as writer:
        writer.write(
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "trajectory": {"agent": {"name": "demo"}},
                },
            }
        )
        writer.write(
            v2.EventRecord(
                trajectory_id="t1",
                event=v2.TrajectoryEvent(
                    event_id="e2",
                    timestamp="2026-10-30T10:00:02Z",
                    step=v2.StepEvent(source="user", content=[v2.ContentPartEvent(text="hi")]),
                ),
            )
        )
        writer.write(
            {
                "type": "extension",
                "extension": {"namespace": "com.example.raw", "data": {"n": 1}},
            }
        )
        writer.write(
            v2.ExtensionRecord(
                extension=v2.ExtensionPayload(namespace="com.example.typed", data={"n": 2})
            )
        )
        with pytest.raises(TypeError, match="Mapping"):
            writer.write(v2.MetaRecord(meta=v2.DocumentMeta(document_type="events")))  # ty: ignore[invalid-argument-type]

    records = list(atif.iter_records(path))
    assert len(records) == 5
    assert isinstance(records[0], v2.MetaRecord)
    assert isinstance(records[1], v2.EventRecord)
    assert isinstance(records[2], v2.EventRecord)
    assert isinstance(records[3], v2.ExtensionRecord)
    assert isinstance(records[4], v2.ExtensionRecord)
    assert [records[1].event.seq, records[2].event.seq] == [1, 2]
    assert atif.validate(path) == []

    # Even with pydantic installed, raw dict I/O + EventWriter(dict) must NOT import pydantic.
    proc = _run_python(
        "import io, sys, tempfile\n"
        "from pathlib import Path\n"
        "import atif\n"
        "with tempfile.TemporaryDirectory() as td:\n"
        "    p = Path(td) / 'ev.atif-e.jsonl'\n"
        "    ev = {'type': 'event', 'trajectory_id': 't1', 'event': {'event_id': 'e1', "
        "'timestamp': '2026-10-30T10:00:01Z'}}\n"
        "    with atif.EventWriter(p, auto_seq=True) as w:\n"
        "        w.write(ev)\n"
        "        try:\n"
        "            w.write(123)\n"
        "        except TypeError:\n"
        "            pass\n"
        "        else:\n"
        "            raise AssertionError('expected TypeError')\n"
        "    with atif.EventWriter(p, auto_seq=True, mode='a') as w2:\n"
        "        w2.write({**ev, 'event': {**ev['event'], 'event_id': 'e2'}})\n"
        "    assert atif.detect_format(p).kind == 'v2_events'\n"
        "    recs = list(atif.iter_raw_records(p))\n"
        "    assert len(recs) == 3 and recs[2]['event']['seq'] == 2\n"
        "    out = io.BytesIO()\n"
        "    atif.write_raw_records(recs, out)\n"
        "assert 'pydantic' not in sys.modules, 'pydantic was eagerly imported'\n"
        "assert 'atif.v2' not in sys.modules, 'atif.v2 was eagerly imported'\n"
    )
    assert proc.returncode == 0, proc.stderr


def test_adapters_zero_dep_and_convert_requires_pydantic(tmp_path: Path) -> None:
    """``atif.adapters`` emits ATIF-E events without importing ``pydantic``."""
    import atif.adapters

    assert {a.name for a in atif.adapters.list_adapters()} >= {
        "antigravity-cli",
        "claude-code",
        "codex",
        "cursor-cli",
        "opencode",
        "otel",
    }

    agy_line = (
        '{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT","status":"DONE",'
        '"created_at":"2026-10-30T10:00:00Z","content":"hi"}\n'
    )
    assert atif.adapters.detect_adapter_bytes(agy_line) == "antigravity-cli"
    agy_events = list(atif.adapters.iter_events_bytes(agy_line))
    assert any(ev.get("type") == "event" and "step" in ev.get("event", {}) for ev in agy_events)

    cc_line = (
        '{"type":"user","uuid":"u1","sessionId":"s1","timestamp":"2026-10-30T10:00:00Z",'
        '"message":{"role":"user","content":"hi"}}\n'
    )
    assert atif.adapters.detect_adapter_bytes(cc_line) == "claude-code"
    cc_events = list(
        atif.adapters.iter_events_bytes(
            cc_line,
            options=atif.adapters.ConvertOptions(model="gemini-4-neon", agent_version="1.0"),
        )
    )
    assert any(ev.get("type") == "event" and "step" in ev.get("event", {}) for ev in cc_events)

    cx_line = (
        '{"timestamp":"2026-10-30T10:00:00Z","type":"session_meta",'
        '"payload":{"id":"cx1","cwd":"/repo","cli_version":"0.1.0"}}\n'
        '{"timestamp":"2026-10-30T10:00:01Z","type":"response_item",'
        '"payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"hi"}]}}\n'
    )
    assert atif.adapters.detect_adapter_bytes(cx_line) == "codex"
    cx_events = list(atif.adapters.iter_events_bytes(cx_line))
    assert any(ev.get("type") == "event" and "step" in ev.get("event", {}) for ev in cx_events)

    oc_line = (
        '{"info":{"id":"ses_nopyd_1","projectID":"proj_1","time":{"created":1730282400000}},'
        '"messages":[{"id":"msg_1","type":"user","time":{"created":1730282400000},"text":"hi"}]}\n'
    )
    assert atif.adapters.detect_adapter_bytes(oc_line) == "opencode"
    oc_events = list(atif.adapters.iter_events_bytes(oc_line))
    assert any(ev.get("type") == "event" and "step" in ev.get("event", {}) for ev in oc_events)

    proc = _run_python(
        "import io, sys, atif.adapters\n"
        f"evs = list(atif.adapters.iter_events_bytes({cc_line!r}))\n"
        "assert evs\n"
        f"agy_evs = list(atif.adapters.iter_events_bytes({agy_line!r}))\n"
        "assert agy_evs\n"
        f"oc_evs = list(atif.adapters.iter_events_bytes({oc_line!r}))\n"
        "assert oc_evs\n"
        "out = io.BytesIO()\n"
        f"res = atif.adapters.convert_stream(io.BytesIO({cc_line.encode()!r}), out, "
        "from_format='claude-code', to_format='atif-e@2.0')\n"
        "assert res.records_written >= 1 and out.getvalue()\n"
        "oc_out = io.BytesIO()\n"
        f"oc_res = atif.adapters.convert_stream(io.BytesIO({oc_line.encode()!r}), oc_out, "
        "from_format='opencode', to_format='atif-e@2.0')\n"
        "assert oc_res.records_written >= 1 and oc_out.getvalue()\n"
        "assert 'pydantic' not in sys.modules\n"
        "assert 'pydantic_core' not in sys.modules\n"
    )
    assert proc.returncode == 0, proc.stderr

    oc_db = tmp_path / "opencode.db"
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(oc_db)) as conn:
        fixture = Path(__file__).parent / "adapters/fixtures/opencode/captures/v2_media_db.sql"
        conn.executescript(fixture.read_text(encoding="utf-8"))
    with atif.adapters.open_store("opencode", location=oc_db) as store:
        refs = store.discover()
        assert len(refs) == 1
        assert any("step" in r.get("event", {}) for r in store.iter_events(refs[0]))
        if not HAS_PYDANTIC:
            with pytest.raises(MissingExtraError) as store_exc:
                store.load(refs[0])
            _assert_missing_pydantic(store_exc.value)

    if not HAS_PYDANTIC:
        with pytest.raises(MissingExtraError) as exc_info:
            atif.adapters.load_bytes(cc_line)
        _assert_missing_pydantic(exc_info.value)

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

"""End-to-end tests for the unified ATIF v2.0 hub, third-party & local adapters, and CLI."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO

import pytest

import atif
from atif import adapters
from atif.adapters import (
    ATIF_V1_FORMAT,
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    AdapterRegistry,
    ConvertOptions,
    ConvertResult,
    Exporter,
    Finding,
    Importer,
    PathExporter,
    PathImporter,
    SessionRef,
    Severity,
    SimpleSessionStore,
    write_event_stream,
)
from atif.cli import main as cli_main
from atif.errors import AmbiguousAdapterError, UnsupportedFormatError
from atif.v2.documents import AtifTrajectoriesDocument

FIXTURES = Path(__file__).parent / "fixtures"


class AcmeAdapter:
    """Third-party bidirectional + SimpleSessionStore adapter with zero base-class inheritance."""

    format = "acme"
    supported_versions = ">=1.0,<2.0"
    emits_format = ATIF_V2_EVENTS_FORMAT
    export_versions = ("1.3", "1.4")

    def __init__(self, *, root: Path | None = None, emit_error: bool = False) -> None:
        self._root = root
        self._emit_error = emit_error

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        del filename
        return b'"acme_run"' in sample[:2048]

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        findings: list[Finding] = []
        rows = [json.loads(line) for line in source if line.strip()]
        if not rows:
            return ConvertResult(records_written=0)

        def events() -> Iterator[dict[str, Any]]:
            tid = rows[0]["acme_run"]
            yield {
                "type": "event",
                "trajectory_id": tid,
                "event": {
                    "event_id": "ev-0",
                    "timestamp": rows[0]["ts"],
                    "trajectory": {"agent": {"name": "acme"}},
                },
            }
            for idx, row in enumerate(rows, start=1):
                if row.get("deprecated_field"):
                    findings.append(
                        Finding(
                            rule_id="acme-deprecated-field",
                            severity=Severity.WARNING,
                            message="Ignored deprecated_field on import",
                            line=idx,
                        )
                    )
                yield {
                    "type": "event",
                    "trajectory_id": tid,
                    "event": {
                        "event_id": f"ev-{idx}",
                        "timestamp": row["ts"],
                        "step": {
                            "source": row["role"],
                            "content": [{"text": row["text"]}],
                            "extensions": {"com.acme.agent": {"internal_tag": row.get("tag")}},
                        },
                    },
                }

        return write_event_stream(destination, events(), findings=findings, options=options)

    def export_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        target_version: str | None = None,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        del options
        findings: list[Finding] = []
        if self._emit_error:
            findings.append(
                Finding(
                    rule_id="acme-export-error",
                    severity=Severity.ERROR,
                    message="Simulated hard export finding",
                )
            )
        ver = target_version or "1.4"
        count = 0
        for raw in source:
            if not raw.strip():
                continue
            rec = json.loads(raw)
            if rec.get("type") != "step":
                continue
            step = rec["step"]
            acme_ext = (step.get("extensions") or {}).get("com.acme.agent")
            if acme_ext is None:
                findings.append(
                    Finding(
                        rule_id="acme-missing-extension",
                        severity=Severity.WARNING,
                        message="Missing com.acme.agent extension; using default tag",
                        step_id=step.get("step_id"),
                    )
                )
            text = "".join(
                part.get("text", "") for part in step.get("content", []) if isinstance(part, dict)
            )
            out = {
                "acme_run": rec.get("trajectory_id", "traj-1"),
                "wire_version": ver,
                "role": step["source"],
                "text": text,
                "tag": (acme_ext or {}).get("internal_tag", "default"),
                "ts": step.get("start_time") or "2026-10-30T10:00:00Z",
            }
            destination.write(json.dumps(out).encode("utf-8") + b"\n")
            count += 1
        return ConvertResult(records_written=count, findings=tuple(findings))

    def discover(self, root: Path | None = None) -> Iterator[SessionRef]:
        base = root or self._root
        if base is None or not base.is_dir():
            return
        for path in sorted(base.glob("*.jsonl")):
            yield SessionRef(session_id=path.stem, path=path)


def _sample_acme_bytes(*, deprecated: bool = False) -> bytes:
    rows: list[dict[str, Any]] = [
        {
            "acme_run": "run-42",
            "role": "user",
            "text": "Hello Acme",
            "tag": "vip-1",
            "ts": "2026-10-30T10:00:00Z",
        },
        {
            "acme_run": "run-42",
            "role": "agent",
            "text": "Hi there!",
            "tag": "vip-2",
            "ts": "2026-10-30T10:00:01Z",
            **({"deprecated_field": True} if deprecated else {}),
        },
    ]
    return ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")


def test_third_party_acme_roundtrip_and_unregistered_local_usage(tmp_path: Path) -> None:
    """An unregistered third-party adapter works across convert, load, dump, stream, and store."""
    sessions_dir = tmp_path / "acme_sessions"
    sessions_dir.mkdir()
    src = sessions_dir / "sess-42.jsonl"
    src.write_bytes(_sample_acme_bytes(deprecated=True))

    acme = AcmeAdapter(root=sessions_dir)
    assert isinstance(acme, Importer)
    assert isinstance(acme, Exporter)
    assert isinstance(acme, SimpleSessionStore)

    # 1. Lossless A -> ATIF v2.0 -> A round-trip using unregistered instance directly!
    atif_path = tmp_path / "run.atif.jsonl"
    res_in = adapters.convert(src, atif_path, from_format=acme)
    assert res_in.from_format == "acme"
    assert res_in.to_format == ATIF_V2_FORMAT
    assert res_in.adapter_ids == ("acme",)
    assert [f.rule_id for f in res_in.findings] == ["acme-deprecated-field"]
    assert atif.validate(atif_path) == []

    exported = tmp_path / "roundtrip.acme.jsonl"
    res_out = adapters.convert(atif_path, exported, from_format=ATIF_V2_FORMAT, to_format=acme)
    assert res_out.from_format == ATIF_V2_FORMAT
    assert res_out.to_format == "acme@1.4"
    assert res_out.findings == ()  # lossless because com.acme.agent extension round-tripped!
    rows = [json.loads(line) for line in exported.read_text(encoding="utf-8").splitlines()]
    assert [r["tag"] for r in rows] == ["vip-1", "vip-2"]
    assert all(r["wire_version"] == "1.4" for r in rows)

    # 2. Typed load() / load_bytes() / dump() / dump_bytes() with findings callback.
    seen: list[Finding] = []
    doc = adapters.load(src, from_format=acme, on_finding=seen.append)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert [f.rule_id for f in seen] == ["acme-deprecated-field"]
    assert doc.meta.extensions == {
        adapters.ADAPTER_EXTENSION_NAMESPACE: {"name": "acme", "version": "0.0.0"}
    }

    doc_from_bytes = adapters.load_bytes(_sample_acme_bytes(), from_format=acme)
    assert len(doc_from_bytes.trajectories[0].steps) == 2

    dumped_path = tmp_path / "dumped.acme.jsonl"
    dump_res = adapters.dump(doc, dumped_path, to_format=acme)
    assert dump_res.records_written == 2
    assert dump_res.findings == ()

    dumped_raw = adapters.dump_bytes(doc, to_format=acme)
    assert b'"vip-1"' in dumped_raw and b'"vip-2"' in dumped_raw

    # 3. BinaryIO-only adapter (no iter_events method) still works in iter_events()!
    evs = list(adapters.iter_events(src, from_format=acme))
    assert len(evs) == 3

    # 4. SimpleSessionStore works directly in open_store(acme)!
    with adapters.open_store(acme) as store:
        refs = store.discover()
        assert [r.session_id for r in refs] == ["sess-42"]
        loaded = store.load("sess-42")
        assert len(loaded.trajectories[0].steps) == 2
        out_from_store = tmp_path / "store_out.atif.jsonl"
        store_res = store.convert("sess-42", out_from_store)
        assert store_res.to_format == ATIF_V2_FORMAT
        assert out_from_store.exists()

    # 5. Same-file overwrite is refused cleanly.
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        adapters.convert(src, src, from_format=acme)


def test_cross_harness_hubbing_merges_findings_and_v1_hub_conversions(tmp_path: Path) -> None:
    """A -> B hubs through ATIF v2.0, aggregates findings, and supports ATIF v1.x on the hub."""
    reg = AdapterRegistry.default()
    reg.register(AcmeAdapter())

    cc_fixture = FIXTURES / "claude_code" / "minimal.jsonl"
    out_acme = tmp_path / "from_cc.acme.jsonl"
    res = reg.convert(cc_fixture, out_acme, from_format="claude-code", to_format="acme@1.3")
    assert res.from_format == "claude-code"
    assert res.to_format == "acme@1.3"
    assert res.adapter_ids == ("claude-code", "acme")
    assert res.records_written >= 3
    # Every step lacks com.acme.agent extension -> structured warnings recorded!
    assert len(res.warnings) == res.records_written
    assert all(f.rule_id == "acme-missing-extension" for f in res.warnings)
    rows = [json.loads(line) for line in out_acme.read_text(encoding="utf-8").splitlines()]
    assert all(r["wire_version"] == "1.3" and r["tag"] == "default" for r in rows)

    # Native -> ATIF v1.8 (hubbed via ATIF v2.0) -> Acme (hubbed back via ATIF v2.0)!
    v1_path = tmp_path / "cc.trajectory.json"
    v1_res = reg.convert(cc_fixture, v1_path, from_format="claude-code", to_format=ATIF_V1_FORMAT)
    assert v1_res.to_format == ATIF_V1_FORMAT
    assert v1_res.adapter_ids == ("claude-code", "atif-v1")
    assert atif.detect_format(v1_path).kind == "v1_trajectory"

    v1_to_acme = tmp_path / "v1_to_acme.jsonl"
    v1_acme_res = reg.convert(v1_path, v1_to_acme, to_format="acme@1.4")  # auto-detects atif@1.8!
    assert v1_acme_res.from_format.startswith("atif@1.")
    assert v1_acme_res.to_format == "acme@1.4"
    assert v1_acme_res.adapter_ids == ("atif-v1", "acme")
    assert v1_to_acme.exists()

    # Stream-to-stream cross-harness conversion also works in memory.
    dst_buf = io.BytesIO()
    with cc_fixture.open("rb") as src_fh:
        sres = reg.convert_stream(src_fh, dst_buf, from_format="claude-code", to_format="acme@1.4")
    assert sres.adapter_ids == ("claude-code", "acme")
    assert b'"wire_version": "1.4"' in dst_buf.getvalue()


def test_version_split_plugins_and_resolution_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PEP 440 ranges select exact versioned plugins and reject out-of-range or ambiguous calls."""

    def _make_ver_adapter(tag: str, ver_spec: str | None) -> Any:
        class _VerAdapter:
            format = "custom-harness"
            supported_versions = ver_spec
            emits_format = ATIF_V2_EVENTS_FORMAT

            def import_stream(
                self,
                source: BinaryIO,
                destination: BinaryIO,
                *,
                options: ConvertOptions | None = None,
            ) -> ConvertResult:
                del source
                return write_event_stream(
                    destination,
                    [
                        {
                            "type": "event",
                            "trajectory_id": f"t-{tag}",
                            "event": {
                                "event_id": "e1",
                                "timestamp": "2026-10-30T10:00:00Z",
                                "trajectory": {"agent": {"name": tag}},
                            },
                        },
                        {
                            "type": "event",
                            "trajectory_id": f"t-{tag}",
                            "event": {
                                "event_id": "e2",
                                "timestamp": "2026-10-30T10:00:01Z",
                                "step": {"source": "user", "content": [{"text": tag}]},
                            },
                        },
                    ],
                    options=options,
                )

        return _VerAdapter()

    class _FakeEP:
        def __init__(self, name: str, obj: Any) -> None:
            self.name = name
            self.value = f"ext_pkg:{name}"
            self._obj = obj
            self.dist = SimpleNamespace(version="1.0.0")

        def load(self) -> Any:
            return self._obj

    eps = (
        _FakeEP("custom-harness-old", _make_ver_adapter("old", ">=0.100.0,<0.177.0")),
        _FakeEP("custom-harness-new", _make_ver_adapter("new", ">=0.177.0,<0.200.0")),
        _FakeEP("custom-harness-exact", _make_ver_adapter("exact", "0.178.1")),
    )
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": eps if group == adapters.ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    try:
        # Range selection
        doc_old = adapters.load_bytes("x", from_format="custom-harness@0.150.0")
        assert doc_old.trajectories[0].trajectory_id == "t-old"

        doc_new = adapters.load_bytes("x", from_format="custom-harness@0.178.0")
        assert doc_new.trajectories[0].trajectory_id == "t-new"

        # Exact version beats bounded range
        doc_exact = adapters.load_bytes("x", from_format="custom-harness@0.178.1")
        assert doc_exact.trajectories[0].trajectory_id == "t-exact"

        # Out-of-range version fails clearly
        with pytest.raises(UnsupportedFormatError, match="matches version '0.250.0'"):
            adapters.load_bytes("x", from_format="custom-harness@0.250.0")

        # Unpinned version with multiple bounded plugins and no unbounded default is ambiguous
        with pytest.raises(AmbiguousAdapterError):
            adapters.load_bytes("x", from_format="custom-harness")
    finally:
        monkeypatch.setattr(metadata, "entry_points", lambda *, group="": ())
        adapters.reset_registry_cache()

    # Unsupported export version fails clearly
    reg = AdapterRegistry()
    reg.register(AcmeAdapter())
    with pytest.raises(UnsupportedFormatError, match="supported export versions"):
        reg.get_exporter("acme@9.9")


def test_path_importer_path_exporter_and_direct_v2_emits_fast_paths(tmp_path: Path) -> None:
    """PathImporter/PathExporter fast paths and emits_format='atif@2.0' bypass extra layers."""
    calls: list[str] = []

    class _NativeRustLikeAdapter:
        format = "rust-fast"
        emits_format = ATIF_V2_FORMAT
        export_versions = ("2.0",)

        def import_path(
            self, source: Path, destination: Path, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            del options
            calls.append(f"import_path:{source.name}")
            meta = {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            }
            traj = {
                "type": "trajectory",
                "trajectory_id": "t-rs",
                "trajectory": {"agent": {"name": "rust-fast"}, "step_count": 1, "first_step_id": 1},
            }
            step = {
                "type": "step",
                "trajectory_id": "t-rs",
                "step": {
                    "step_id": 1,
                    "source": "user",
                    "content": [
                        {"type": "text", "text": source.read_text(encoding="utf-8").strip()}
                    ],
                },
            }
            destination.write_text(
                "\n".join(json.dumps(r) for r in (meta, traj, step)) + "\n", encoding="utf-8"
            )
            return ConvertResult(records_written=3)

        def export_path(
            self,
            source: Path,
            destination: Path,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del options
            calls.append(f"export_path:{target_version}")
            lines = [json.loads(ln) for ln in source.read_text(encoding="utf-8").splitlines() if ln]
            steps = [ln["step"]["content"][0]["text"] for ln in lines if ln.get("type") == "step"]
            destination.write_text("\n".join(steps) + "\n", encoding="utf-8")
            return ConvertResult(records_written=len(steps))

    adapter = _NativeRustLikeAdapter()
    assert isinstance(adapter, PathImporter)
    assert isinstance(adapter, PathExporter)

    reg = AdapterRegistry()
    reg.register(adapter)
    reg.register(AcmeAdapter())

    src = tmp_path / "native.txt"
    src.write_text("hello from rust fast path\n", encoding="utf-8")
    atif_out = tmp_path / "out.atif.jsonl"

    res = reg.convert(src, atif_out, from_format="rust-fast", to_format=ATIF_V2_FORMAT)
    assert calls == ["import_path:native.txt"]
    assert res.records_written == 3

    # PathExporter fast path triggers on atif@2.0 -> rust-fast!
    native_out = tmp_path / "exported.txt"
    exp_res = reg.convert(atif_out, native_out, from_format=ATIF_V2_FORMAT, to_format="rust-fast")
    assert calls[-1] == "export_path:2.0"
    assert exp_res.records_written == 1
    assert native_out.read_text(encoding="utf-8").strip() == "hello from rust fast path"

    # PathImporter-only adapter also works in load() and cross-harness A -> B!
    doc = reg.load(src, from_format="rust-fast")
    assert doc.trajectories[0].steps[0].content[0].text == "hello from rust fast path"

    acme_out = tmp_path / "rs_to_acme.jsonl"
    cross_res = reg.convert(src, acme_out, from_format="rust-fast", to_format="acme@1.4")
    assert cross_res.adapter_ids == ("rust-fast", "acme")
    assert b"hello from rust fast path" in acme_out.read_bytes()


def test_cli_export_cross_harness_and_findings_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI supports --from/--to export, A->B cross-harness, stderr warnings, and error exit 1."""
    from atif.adapters.registry import _DEFAULT_REGISTRY

    cc = tmp_path / "cc.jsonl"
    cc.write_bytes((FIXTURES / "claude_code" / "minimal.jsonl").read_bytes())

    _DEFAULT_REGISTRY.register(AcmeAdapter())
    try:
        # Cross-harness CLI: claude-code -> acme@1.3 -> stdout, warnings on stderr, exit 0!
        assert cli_main(["convert", str(cc), "--from", "claude-code", "--to", "acme@1.3"]) == 0
        cap = capsys.readouterr()
        assert "warning [acme-missing-extension]" in cap.err
        out_rows = [json.loads(line) for line in cap.out.splitlines() if line.strip()]
        assert out_rows and all(r["wire_version"] == "1.3" for r in out_rows)

        # Auto-detect ATIF v2.0 input on export!
        atif_file = tmp_path / "trace.atif.jsonl"
        assert cli_main(["convert", str(cc), "-o", str(atif_file)]) == 0
        capsys.readouterr()
        acme_file = tmp_path / "exported.acme.jsonl"
        assert cli_main(["convert", str(atif_file), "--to", "acme@1.4", "-o", str(acme_file)]) == 0
        cap = capsys.readouterr()
        assert "detected format: atif@2.0" in cap.err
        assert acme_file.exists()

        # Sync directly into a target format (--to acme@1.4)!
        sync_in = tmp_path / "sync_in"
        sync_in.mkdir()
        (sync_in / "s1.jsonl").write_bytes(cc.read_bytes())
        sync_out = tmp_path / "sync_out"
        assert (
            cli_main(
                [
                    "sync",
                    "--from",
                    "claude-code",
                    "--to",
                    "acme@1.4",
                    "--in",
                    str(sync_in),
                    "--out",
                    str(sync_out),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (sync_out / "s1.acme.jsonl").exists()

        # Severity.ERROR finding causes CLI convert to exit 1.
        _DEFAULT_REGISTRY.register(AcmeAdapter(emit_error=True))
        assert cli_main(["convert", str(atif_file), "--from", "atif@2.0", "--to", "acme@1.4"]) == 1
        assert "error [acme-export-error]" in capsys.readouterr().err
    finally:
        _DEFAULT_REGISTRY._local.clear()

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

import gzip
import io
import json
import threading
import warnings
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
    assert res_in.adapter_ids == ("acme:local",)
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
    assert res.adapter_ids == ("claude-code:builtin", "acme:local")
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
    assert v1_res.adapter_ids == ("claude-code:builtin", "atif-v1")
    assert atif.detect_format(v1_path).kind == "v1_trajectory"

    v1_to_acme = tmp_path / "v1_to_acme.jsonl"
    v1_acme_res = reg.convert(v1_path, v1_to_acme, to_format="acme@1.4")  # auto-detects atif@1.8!
    assert v1_acme_res.from_format.startswith("atif@1.")
    assert v1_acme_res.to_format == "acme@1.4"
    assert v1_acme_res.adapter_ids == ("atif-v1", "acme:local")
    assert v1_to_acme.exists()

    # Stream-to-stream cross-harness conversion also works in memory.
    dst_buf = io.BytesIO()
    with cc_fixture.open("rb") as src_fh:
        sres = reg.convert_stream(src_fh, dst_buf, from_format="claude-code", to_format="acme@1.4")
    assert sres.adapter_ids == ("claude-code:builtin", "acme:local")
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

        # Unpinned version with multiple version-split plugins auto-picks the highest range.
        doc_auto = adapters.load_bytes("x", from_format="custom-harness")
        assert doc_auto.trajectories[0].trajectory_id == "t-new"
    finally:
        monkeypatch.setattr(metadata, "entry_points", lambda *, group="": ())
        adapters.reset_registry_cache()

    # Exact range tie across two plugins raises AmbiguousAdapterError.
    tied_eps = (
        _FakeEP("custom-harness-a", _make_ver_adapter("a", ">=1.0,<2.0")),
        _FakeEP("custom-harness-b", _make_ver_adapter("b", ">=1.0,<2.0")),
    )
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": tied_eps if group == adapters.ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    try:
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
    assert cross_res.adapter_ids == ("rust-fast:local", "acme:local")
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


def test_capability_shadowing_and_lazy_plugin_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An Importer-only plugin must not hide a built-in SessionStore or Detectable."""

    class _RustImporterOnly:
        format = "claude-code"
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
                        "trajectory_id": "t-rust-cc",
                        "event": {
                            "event_id": "e1",
                            "timestamp": "2026-10-30T10:00:00Z",
                            "trajectory": {"agent": {"name": "claude-code-rust"}},
                        },
                    },
                    {
                        "type": "event",
                        "trajectory_id": "t-rust-cc",
                        "event": {
                            "event_id": "e2",
                            "timestamp": "2026-10-30T10:00:01Z",
                            "step": {"source": "user", "content": [{"text": "from rust"}]},
                        },
                    },
                ],
                options=options,
            )

    class _PluginStoreOnly:
        format = "store-only-plugin"

        def discover(self, location: Any = None) -> list[SessionRef]:
            del location
            return [SessionRef(agent=self.format, session_id="s-plugin")]

    loaded_flags: dict[str, bool] = {"rust": False, "store": False}

    class _FakeEP:
        def __init__(self, name: str, key: str, obj: Any) -> None:
            self.name = name
            self.value = f"third_party:{name}"
            self._key = key
            self._obj = obj
            self.dist = SimpleNamespace(version="0.9.0")

        def load(self) -> Any:
            loaded_flags[self._key] = True
            return self._obj

    rust_imp = _RustImporterOnly()
    store_plugin = _PluginStoreOnly()
    eps = (
        _FakeEP("claude-code", "rust", rust_imp),
        _FakeEP("store-only-plugin", "store", store_plugin),
    )
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": eps if group == adapters.ENTRY_POINT_GROUP else (),
    )
    reg = AdapterRegistry.default()

    # Lazy list_adapters / list_stores do NOT import plugins by default.
    lazy_list = {a.format: a for a in reg.list_adapters()}
    assert loaded_flags == {"rust": False, "store": False}
    assert lazy_list["store-only-plugin"].loaded is False
    assert lazy_list["store-only-plugin"].capabilities == ()
    assert "store-only-plugin" not in {s.format for s in reg.list_stores()}

    # Explicit load=True discovers unloaded plugin stores and merges capabilities cleanly.
    eager_stores = {s.format: s for s in reg.list_stores(load=True)}
    assert "store-only-plugin" in eager_stores
    assert "claude-code" in eager_stores
    assert loaded_flags["store"] is True

    # Plugin Importer wins for import, while built-in SessionStore & Detectable still work!
    assert reg.get_importer("claude-code") is rust_imp
    assert reg.get_session_store("claude-code").format == "claude-code"
    cc_bytes = (FIXTURES / "claude_code" / "minimal.jsonl").read_bytes()
    assert reg.detect_bytes(cc_bytes) == "claude-code"
    # Both the plugin importer and built-in store remain visible in list_adapters(load=True).
    cc_entries = [a for a in reg.list_adapters(load=True) if a.format == "claude-code"]
    assert {a.source for a in cc_entries} == {"builtin", "plugin"}
    assert {"import", "store"} <= {c for a in cc_entries for c in a.capabilities}

    # Disambiguated adapter_ids distinguish entry-point plugins from built-ins/locals.
    out_file = tmp_path / "rust_cc.atif.jsonl"
    res = reg.convert(
        FIXTURES / "claude_code" / "minimal.jsonl", out_file, from_format="claude-code"
    )
    assert res.adapter_ids == ("claude-code:plugin",)

    # Registering two local adapters with distinct capabilities does not clobber the other.
    local_reg = AdapterRegistry()
    local_reg.register(rust_imp)
    local_reg.register(_PluginStoreOnly())
    local_store_cc = _PluginStoreOnly()
    local_store_cc.format = "claude-code"
    local_reg.register(local_store_cc)
    assert local_reg.get_importer("claude-code") is rust_imp
    assert local_reg.get_session_store("claude-code") is local_store_cc


def test_broken_plugin_isolated_in_scans_but_raises_when_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken third-party plugin warns during scans without breaking discovery/detection."""

    class _BrokenEP:
        name = "aaa-broken"
        value = "broken_pkg:adapter"
        dist = SimpleNamespace(version="0.1.0")

        def load(self) -> Any:
            raise ImportError("missing native lib")

    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (_BrokenEP(),) if group == adapters.ENTRY_POINT_GROUP else (),
    )
    reg = AdapterRegistry.default()
    cc_bytes = (FIXTURES / "claude_code" / "minimal.jsonl").read_bytes()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        detected = reg.detect_bytes(cc_bytes)
        stores = reg.list_stores(load=True)
        listed = reg.list_adapters(load=True)
    assert detected == "claude-code"
    assert any(s.format == "claude-code" for s in stores)
    assert any(a.format == "aaa-broken" and not a.loaded for a in listed)
    assert any(
        issubclass(w.category, RuntimeWarning) and "aaa-broken" in str(w.message) for w in caught
    )

    # Naming the broken plugin explicitly still surfaces the underlying load error.
    with pytest.raises(ImportError, match="missing native lib"):
        reg.get_adapter("aaa-broken")


def test_version_matching_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify exporter-only filtering, empty export_versions, and canonicalized overrides."""

    class _ExporterOnly:
        format = "exp-only"
        export_versions = ("1.0",)

        def export_stream(
            self,
            source: BinaryIO,
            destination: BinaryIO,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del source, destination, target_version, options
            return ConvertResult(records_written=0)

    class _UnversionedExporter:
        format = "unver-exp"
        export_versions: tuple[str, ...] = ()

        def export_stream(
            self,
            source: BinaryIO,
            destination: BinaryIO,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del source, destination, target_version, options
            return ConvertResult(records_written=0)

    reg = AdapterRegistry()
    reg.register(_ExporterOnly())
    reg.register(_UnversionedExporter())

    # Exporter-only adapter must NOT match arbitrary pinned versions via None supported_versions.
    assert reg.get_adapter("exp-only@1.0").format == "exp-only"
    with pytest.raises(UnsupportedFormatError, match="supports version '9.9'"):
        reg.get_adapter("exp-only@9.9")

    # Empty export_versions=() must reject pinned target versions while allowing unpinned export.
    exp, ver = reg.get_exporter("unver-exp")
    assert exp.format == "unver-exp" and ver is None
    with pytest.raises(UnsupportedFormatError, match="unversioned only"):
        reg.get_exporter("unver-exp@1.0")

    # Whitespace-normalized supported_versions: local '>=1.0, <2.0' overrides plugin '>=1.0,<2.0'.
    class _SpecImp:
        format = "spec-norm"
        emits_format = ATIF_V2_EVENTS_FORMAT

        def __init__(self, spec: str, tag: str) -> None:
            self.supported_versions = spec
            self.tag = tag

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            del source, destination, options
            return ConvertResult()

    class _SpecEP:
        name = "spec-norm"
        value = "pkg:spec"
        dist = SimpleNamespace(version="1.0.0")

        def __init__(self, obj: Any) -> None:
            self._obj = obj

        def load(self) -> Any:
            return self._obj

    plugin_imp = _SpecImp(">=1.0,<2.0", "plugin")
    local_imp = _SpecImp(">=1.0, <2.0", "local")
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (_SpecEP(plugin_imp),) if group == adapters.ENTRY_POINT_GROUP else (),
    )
    reg2 = AdapterRegistry.default()
    reg2.register(local_imp)
    assert reg2.get_importer("spec-norm@1.5") is local_imp


def test_dual_importer_and_path_importer_uses_import_path_for_directory(tmp_path: Path) -> None:
    """Adapters implementing both Importer and PathImporter must receive import_path() for dirs."""
    calls: list[str] = []

    class _DualDirAdapter:
        format = "dual-dir"
        emits_format = ATIF_V2_EVENTS_FORMAT

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            del source, destination, options
            calls.append("import_stream")
            raise AssertionError("import_stream should not be called for a directory")

        def import_path(
            self, source: Path, destination: Path, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            calls.append(f"import_path:{source.is_dir()}")
            payload = (source / "msg.txt").read_text(encoding="utf-8").strip()
            with destination.open("wb") as fh:
                return write_event_stream(
                    fh,
                    [
                        {
                            "type": "event",
                            "trajectory_id": "t-dir",
                            "event": {
                                "event_id": "e1",
                                "timestamp": "2026-10-30T10:00:00Z",
                                "trajectory": {"agent": {"name": "dual-dir"}},
                            },
                        },
                        {
                            "type": "event",
                            "trajectory_id": "t-dir",
                            "event": {
                                "event_id": "e2",
                                "timestamp": "2026-10-30T10:00:01Z",
                                "step": {"source": "user", "content": [{"text": payload}]},
                            },
                        },
                    ],
                    options=options,
                )

    session_dir = tmp_path / "sess_bundle"
    session_dir.mkdir()
    (session_dir / "msg.txt").write_text("from dir bundle\n", encoding="utf-8")

    reg = AdapterRegistry()
    reg.register(_DualDirAdapter())

    out_file = tmp_path / "dir_out.atif.jsonl"
    res = reg.convert(session_dir, out_file, from_format="dual-dir", to_format=ATIF_V2_FORMAT)
    assert calls == ["import_path:True"]
    assert res.records_written >= 3

    doc = reg.load(session_dir, from_format="dual-dir")
    assert doc.trajectories[0].steps[0].content[0].text == "from dir bundle"


def test_streaming_atif_events_passthrough_and_parse_findings() -> None:
    """convert_stream(..., to_format='atif-e@2.0') streams directly without full buffering."""
    observed_dest_len_during_write: list[int] = []

    class _StreamingCheckAdapter:
        format = "stream-check"
        emits_format = ATIF_V2_EVENTS_FORMAT

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            del source, options
            line1 = (
                json.dumps(
                    {
                        "type": "meta",
                        "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
                    }
                ).encode("utf-8")
                + b"\n"
            )
            line2 = (
                json.dumps(
                    {
                        "type": "event",
                        "trajectory_id": "t-stream",
                        "event": {
                            "event_id": "e1",
                            "timestamp": "2026-10-30T10:00:00Z",
                            "step": {"source": "user", "content": [{"text": "streamed"}]},
                        },
                    }
                ).encode("utf-8")
                + b"\n"
            )
            destination.write(line1)
            destination.write(line2)
            # If engine buffered into a separate BytesIO, outer destination would still be empty.
            observed_dest_len_during_write.append(len(outer_dest.getvalue()))
            return ConvertResult(records_written=2)

    outer_dest = io.BytesIO()
    res = adapters.convert_stream(
        io.BytesIO(b"input"),
        outer_dest,
        from_format=_StreamingCheckAdapter(),
        to_format=ATIF_V2_EVENTS_FORMAT,
    )
    assert observed_dest_len_during_write == [len(outer_dest.getvalue())]
    assert observed_dest_len_during_write[0] > 0
    assert res.records_written == 2

    # Malformed line emitted by an adapter surfaces a structured parse finding in load_bytes().
    class _MalformedEmitter:
        format = "bad-json-emitter"
        emits_format = ATIF_V2_EVENTS_FORMAT

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            del source, options
            destination.write(b"{not-valid-json\n")
            destination.write(
                json.dumps(
                    {
                        "type": "event",
                        "trajectory_id": "t-1",
                        "event": {
                            "event_id": "e1",
                            "timestamp": "2026-10-30T10:00:00Z",
                            "step": {"source": "user", "content": [{"text": "ok"}]},
                        },
                    }
                ).encode("utf-8")
                + b"\n"
            )
            return ConvertResult(records_written=1)

    seen_findings: list[Finding] = []
    doc = adapters.load_bytes(
        b"in", from_format=_MalformedEmitter(), on_finding=seen_findings.append
    )
    assert len(doc.trajectories) == 1
    assert any(f.rule_id == "adapter-invalid-event-json" for f in seen_findings)


def test_empty_otel_envelope_succeeds_while_garbage_raises(tmp_path: Path) -> None:
    """Explicit from_format='otel' allows empty OTLP envelopes cleanly but rejects non-OTLP data."""
    empty_spans = tmp_path / "empty_spans.json"
    empty_spans.write_text('{"resourceSpans": []}\n', encoding="utf-8")
    out_ev = tmp_path / "empty.atif-e.jsonl"
    res = adapters.convert(empty_spans, out_ev, from_format="otel", to_format=ATIF_V2_EVENTS_FORMAT)
    assert res.records_written == 0

    doc = adapters.load_bytes(b'{"resourceLogs": []}\n', from_format="otel")
    assert doc.trajectories == []

    assert list(adapters.iter_events_bytes(b'{"resourceSpans": []}\n', from_format="otel")) == []

    with pytest.raises(UnsupportedFormatError, match="OTLP"):
        adapters.load_bytes(b'{"not_otlp": true}\n', from_format="otel")


def test_normalizer_rejected_on_events_and_runs_on_export_fast_paths(tmp_path: Path) -> None:
    """normalizer= rejects atif-e@2.0 and bypasses fast paths on atif@2.0 -> native."""
    from atif.v2.canonical_actions import CanonicalAction
    from atif.v2.models import Action

    class _CustomNormalizer:
        def normalize(self, action: Action) -> CanonicalAction | None:
            del action
            return CanonicalAction.model_validate(
                {
                    "type": "shell_command",
                    "shell_command": {"command": "normalized-sentinel-cmd"},
                }
            )

    cc_fixture = FIXTURES / "claude_code" / "minimal.jsonl"
    with pytest.raises(ValueError, match="normalizer="):
        adapters.convert(
            cc_fixture,
            tmp_path / "ev.atif-e.jsonl",
            from_format="claude-code",
            to_format=ATIF_V2_EVENTS_FORMAT,
            normalizer=_CustomNormalizer(),
        )
    with pytest.raises(ValueError, match="normalizer="):
        adapters.convert_stream(
            io.BytesIO(cc_fixture.read_bytes()),
            io.BytesIO(),
            from_format="claude-code",
            to_format=ATIF_V2_EVENTS_FORMAT,
            normalizer=_CustomNormalizer(),
        )

    # Create an ATIF v2.0 file with a tool action, then export via BOTH stream & PathExporter
    # with normalizer=... and verify the exporter receives the normalized canonical action!
    atif_src = tmp_path / "with_action.atif.jsonl"
    adapters.convert(cc_fixture, atif_src, from_format="claude-code", to_format=ATIF_V2_FORMAT)

    seen_stream_cmds: list[str] = []
    seen_path_cmds: list[str] = []

    class _StreamExporter:
        format = "norm-stream-exp"
        export_versions = ("1.0",)

        def export_stream(
            self,
            source: BinaryIO,
            destination: BinaryIO,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del target_version, options
            raw = source.read().decode("utf-8")
            for ln in raw.splitlines():
                rec = json.loads(ln)
                if rec.get("type") == "step":
                    for act in rec["step"].get("actions") or []:
                        canon = act.get("canonical") or {}
                        if canon.get("type") == "shell_command":
                            seen_stream_cmds.append(canon["shell_command"]["command"])
            destination.write(b"ok\n")
            return ConvertResult(records_written=1)

    class _PathOnlyExporter:
        format = "norm-path-exp"
        export_versions = ("1.0",)

        def export_path(
            self,
            source: Path,
            destination: Path,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del target_version, options
            for ln in source.read_text(encoding="utf-8").splitlines():
                rec = json.loads(ln)
                if rec.get("type") == "step":
                    for act in rec["step"].get("actions") or []:
                        canon = act.get("canonical") or {}
                        if canon.get("type") == "shell_command":
                            seen_path_cmds.append(canon["shell_command"]["command"])
            destination.write_text("ok\n", encoding="utf-8")
            return ConvertResult(records_written=1)

    adapters.convert(
        atif_src,
        tmp_path / "exp_stream.txt",
        from_format=ATIF_V2_FORMAT,
        to_format=_StreamExporter(),
        normalizer=_CustomNormalizer(),
    )
    assert seen_stream_cmds and all(c == "normalized-sentinel-cmd" for c in seen_stream_cmds)

    adapters.convert(
        atif_src,
        tmp_path / "exp_path.txt",
        from_format=ATIF_V2_FORMAT,
        to_format=_PathOnlyExporter(),
        normalizer=_CustomNormalizer(),
    )
    assert seen_path_cmds and all(c == "normalized-sentinel-cmd" for c in seen_path_cmds)


def test_store_load_preserves_findings_and_load_all_forwards_on_finding(tmp_path: Path) -> None:
    """Dual EventIteratorAdapter+Importer stores must not drop findings in OpenedStore.load()."""

    class _DualFindingStore:
        format = "finding-store"
        emits_format = ATIF_V2_EVENTS_FORMAT

        def __init__(self, path: Path) -> None:
            self._path = path

        def discover(self, location: Any = None) -> list[SessionRef]:
            del location
            return [SessionRef(agent=self.format, session_id="s1", path=self._path)]

        def iter_events(
            self, source: BinaryIO, *, options: ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del source, options
            yield {
                "type": "event",
                "trajectory_id": "t-f",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "step": {"source": "user", "content": [{"text": "hi"}]},
                },
            }

        def import_stream(
            self, source: BinaryIO, destination: BinaryIO, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            res = write_event_stream(destination, self.iter_events(source, options=options))
            return ConvertResult(
                records_written=res.records_written,
                findings=(
                    Finding(
                        rule_id="dual-store-warning",
                        severity=Severity.WARNING,
                        message="emitted from import_stream",
                    ),
                ),
            )

    src = tmp_path / "s1.log"
    src.write_text("dummy\n", encoding="utf-8")
    store_adapter = _DualFindingStore(src)
    reg = AdapterRegistry()
    reg.register(store_adapter)

    seen_single: list[Finding] = []
    with reg.open_store("finding-store") as opened:
        doc = opened.load("s1", on_finding=seen_single.append)
    assert len(doc.trajectories) == 1
    assert [f.rule_id for f in seen_single] == ["dual-store-warning"]

    seen_all: list[Finding] = []
    docs = list(reg.load_all("finding-store", on_finding=seen_all.append))
    assert len(docs) == 1
    assert [f.rule_id for f in seen_all] == ["dual-store-warning"]


def test_public_detect_source_thread_safety_and_path_adapter_bytes_helpers(tmp_path: Path) -> None:
    """Verify public detect_source(), concurrent registry safety, and PathAdapter bytes helpers."""
    cc_fixture = FIXTURES / "claude_code" / "minimal.jsonl"
    assert str(adapters.detect_source(cc_fixture)) == "claude-code"
    assert str(adapters.detect_source_bytes(cc_fixture.read_bytes())) == "claude-code"

    v2_path = tmp_path / "t.atif.jsonl"
    adapters.convert(cc_fixture, v2_path, from_format="claude-code", to_format=ATIF_V2_FORMAT)
    assert str(adapters.detect_source(v2_path)) == ATIF_V2_FORMAT
    assert str(adapters.detect_source_bytes(v2_path.read_bytes())) == ATIF_V2_FORMAT

    ev_path = tmp_path / "e.atif-e.jsonl"
    adapters.convert(
        cc_fixture, ev_path, from_format="claude-code", to_format=ATIF_V2_EVENTS_FORMAT
    )
    assert str(adapters.detect_source(ev_path)) == ATIF_V2_EVENTS_FORMAT

    v1_path = tmp_path / "v1.trajectory.json"
    adapters.convert(cc_fixture, v1_path, from_format="claude-code", to_format=ATIF_V1_FORMAT)
    assert str(adapters.detect_source(v1_path)).startswith("atif@1.")
    assert adapters.detect_source_bytes(b"totally unrecognized bytes") is None

    # PathImporter / PathExporter work across load_bytes, dump_bytes, iter_events_bytes, stream.
    class _PathOnlyBidirectional:
        format = "path-bi"
        emits_format = ATIF_V2_EVENTS_FORMAT
        export_versions = ("1.0",)

        def import_path(
            self, source: Path, destination: Path, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            text = source.read_text(encoding="utf-8").strip()
            with destination.open("wb") as fh:
                return write_event_stream(
                    fh,
                    [
                        {
                            "type": "event",
                            "trajectory_id": "t-pb",
                            "event": {
                                "event_id": "e1",
                                "timestamp": "2026-10-30T10:00:00Z",
                                "step": {"source": "user", "content": [{"text": text}]},
                            },
                        }
                    ],
                    options=options,
                )

        def export_path(
            self,
            source: Path,
            destination: Path,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del target_version, options
            texts = [
                json.loads(ln)["step"]["content"][0]["text"]
                for ln in source.read_text(encoding="utf-8").splitlines()
                if ln and json.loads(ln).get("type") == "step"
            ]
            destination.write_text("|".join(texts), encoding="utf-8")
            return ConvertResult(records_written=len(texts))

    pb = _PathOnlyBidirectional()
    doc = adapters.load_bytes(b"via-path-importer\n", from_format=pb)
    assert doc.trajectories[0].steps[0].content[0].text == "via-path-importer"
    assert adapters.dump_bytes(doc, to_format=pb) == b"via-path-importer"
    assert len(list(adapters.iter_events_bytes(b"via-path-importer\n", from_format=pb))) == 1
    out_buf = io.BytesIO()
    adapters.convert_stream(
        io.BytesIO(b"via-path-importer\n"), out_buf, from_format=pb, to_format=pb
    )
    assert out_buf.getvalue() == b"via-path-importer"

    # Thread-safety smoke test: concurrent reads, registrations, and cache resets.
    reg = AdapterRegistry.default()
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            for _ in range(15):
                reg.list_adapters()
                reg.get_adapter("claude-code")
                if idx % 2 == 0:
                    reg.reset_cache()
                else:
                    reg.register(AcmeAdapter())
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_convert_and_dump_gzip_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify deterministic .gz output and .gz ATIF input across adapters.convert/dump."""
    cc_fixture = FIXTURES / "claude_code" / "minimal.jsonl"

    v2_gz_a = tmp_path / "a.atif.jsonl.gz"
    v2_gz_b = tmp_path / "b.atif.jsonl.gz"
    adapters.convert(cc_fixture, v2_gz_a, from_format="claude-code", to_format=ATIF_V2_FORMAT)
    adapters.convert(cc_fixture, v2_gz_b, from_format="claude-code", to_format=ATIF_V2_FORMAT)
    raw_a = v2_gz_a.read_bytes()
    assert raw_a[:2] == b"\x1f\x8b"
    assert raw_a[4:8] == b"\x00\x00\x00\x00"
    assert raw_a == v2_gz_b.read_bytes()
    assert atif.detect_format(v2_gz_a).kind == "v2_trajectories"

    ev_gz = tmp_path / "ev.atif-e.jsonl.gz"
    adapters.convert(cc_fixture, ev_gz, from_format="claude-code", to_format=ATIF_V2_EVENTS_FORMAT)
    assert ev_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(ev_gz).kind == "v2_events"

    v1_gz = tmp_path / "v1.trajectory.json.gz"
    adapters.convert(cc_fixture, v1_gz, from_format="claude-code", to_format=ATIF_V1_FORMAT)
    assert v1_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(v1_gz).kind == "v1_trajectory"

    doc = adapters.load(cc_fixture, from_format="claude-code")
    dumped_gz = tmp_path / "dumped.atif.jsonl.gz"
    adapters.dump(doc, dumped_gz)
    assert dumped_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert dumped_gz.read_bytes()[4:8] == b"\x00\x00\x00\x00"

    # Gzipped ATIF inputs decompress cleanly in identity and exporter fast paths.
    plain_v2 = tmp_path / "plain.atif.jsonl"
    adapters.convert(v2_gz_a, plain_v2)
    assert not plain_v2.read_bytes().startswith(b"\x1f\x8b")
    assert plain_v2.read_bytes() == gzip.decompress(raw_a)

    plain_ev = tmp_path / "plain.atif-e.jsonl"
    adapters.convert(ev_gz, plain_ev, to_format=ATIF_V2_EVENTS_FORMAT)
    assert not plain_ev.read_bytes().startswith(b"\x1f\x8b")
    assert plain_ev.read_bytes() == gzip.decompress(ev_gz.read_bytes())

    reg = AdapterRegistry.default()
    reg.register(AcmeAdapter())
    acme_out = tmp_path / "acme.jsonl"
    reg.convert(v2_gz_a, acme_out, to_format="acme@1.4")
    assert not acme_out.read_bytes().startswith(b"\x1f\x8b")
    assert acme_out.read_text(encoding="utf-8").strip()

    # PathImporter and PathExporter honor .gz destinations and gzipped ATIF inputs.
    class _PathOnlyGzip:
        format = "path-gz"
        emits_format = ATIF_V2_EVENTS_FORMAT
        export_versions = ("1.0",)

        def import_path(
            self, source: Path, destination: Path, *, options: ConvertOptions | None = None
        ) -> ConvertResult:
            text = source.read_text(encoding="utf-8").strip()
            with destination.open("wb") as fh:
                return write_event_stream(
                    fh,
                    [
                        {
                            "type": "event",
                            "trajectory_id": "t-pgz",
                            "event": {
                                "event_id": "e1",
                                "timestamp": "2026-10-30T10:00:00Z",
                                "step": {"source": "user", "content": [{"text": text}]},
                            },
                        }
                    ],
                    options=options,
                )

        def export_path(
            self,
            source: Path,
            destination: Path,
            *,
            target_version: str | None = None,
            options: ConvertOptions | None = None,
        ) -> ConvertResult:
            del target_version, options
            step_ids = [
                str(json.loads(ln)["step"]["step_id"])
                for ln in source.read_text(encoding="utf-8").splitlines()
                if ln and json.loads(ln).get("type") == "step"
            ]
            destination.write_text("|".join(step_ids), encoding="utf-8")
            return ConvertResult(records_written=len(step_ids))

    pgz = _PathOnlyGzip()
    src_txt = tmp_path / "in.txt"
    src_txt.write_text("hello-gzip\n", encoding="utf-8")
    path_ev_gz = tmp_path / "path.atif-e.jsonl.gz"
    adapters.convert(src_txt, path_ev_gz, from_format=pgz, to_format=ATIF_V2_EVENTS_FORMAT)
    assert path_ev_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert atif.detect_format(path_ev_gz).kind == "v2_events"

    path_exp_gz = tmp_path / "path.out.gz"
    adapters.convert(v2_gz_a, path_exp_gz, to_format=pgz)
    assert path_exp_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert gzip.decompress(path_exp_gz.read_bytes()).decode("utf-8") == "1|2|3"

    # Fast path B (uncompressed ATIF -> PathExporter -> .gz) and run_dump -> PathExporter -> .gz.
    path_exp_fast_gz = tmp_path / "path_fast.out.gz"
    adapters.convert(plain_v2, path_exp_fast_gz, to_format=pgz)
    assert path_exp_fast_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert gzip.decompress(path_exp_fast_gz.read_bytes()).decode("utf-8") == "1|2|3"

    path_dump_gz = tmp_path / "path_dump.out.gz"
    adapters.dump(doc, path_dump_gz, to_format=pgz)
    assert path_dump_gz.read_bytes()[:2] == b"\x1f\x8b"
    assert gzip.decompress(path_dump_gz.read_bytes()).decode("utf-8") == "1|2|3"

    # Multi-trajectory stream downgrade error points callers to `atif convert`, not `atif migrate`.
    v1_single = atif.downgrade_to_v1(doc)[0]
    with monkeypatch.context() as mp:
        mp.setattr(atif, "downgrade_to_v1", lambda _d, **_kw: [v1_single, v1_single])
        with pytest.raises(ValueError, match="atif convert --to atif@1 -o FILE"):
            adapters.convert_stream(
                io.BytesIO(plain_v2.read_bytes()),
                io.BytesIO(),
                from_format=ATIF_V2_FORMAT,
                to_format=ATIF_V1_FORMAT,
            )

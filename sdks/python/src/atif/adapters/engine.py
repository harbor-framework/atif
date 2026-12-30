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

"""Hub-and-spoke conversion engine routing all adapter I/O through ATIF v2.0."""

from __future__ import annotations

import gzip
import io
import json
import os
import secrets
import shutil
import tempfile
import zlib
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from atif.adapters._common.events import consolidate_events, iter_apply_hints
from atif.adapters.discovery import OpenedStore, open_store_session
from atif.adapters.formats import (
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    FormatSpec,
    parse_format_spec,
    version_sort_key,
)
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    BytesSource,
    ConvertOptions,
    ConvertResult,
    EventIteratorAdapter,
    Exporter,
    Importer,
    PathExporter,
    PathImporter,
    PathLike,
    SessionRef,
    SessionStore,
    SimpleSessionStore,
    StoreSession,
    StreamSource,
    adapter_accepts_format,
    adapter_allow_empty_output,
    adapter_emits_format,
    adapter_export_versions,
    adapter_runtime_id,
    get_adapter_info,
    has_step_or_action_events,
)
from atif.adapters.registry import (
    AdapterRegistry,
    _coerce_bytes,
    _read_detect_sample_from_binary,
    _stream_filename,
)
from atif.adapters.streams import (
    ContentSniffingBinaryIO,
    PrefixedBinaryIO,
    TrackingBinaryIO,
    strip_canonical_from_event,
)
from atif.errors import AmbiguousAdapterError, AtifDecodeError, UnsupportedFormatError
from atif.findings import Finding, Severity

if TYPE_CHECKING:
    from atif.normalization import ActionNormalizer
    from atif.v2.documents import AtifTrajectoriesDocument


def _emit_findings(
    findings: Iterable[Finding], on_finding: Callable[[Finding], None] | None
) -> None:
    if on_finding is None:
        return
    for item in findings:
        on_finding(item)


def _provenance_extensions(
    adapter: Any, *, registry: AdapterRegistry | None = None
) -> dict[str, dict[str, str]]:
    info = registry.info_for(adapter) if registry is not None else get_adapter_info(adapter)
    return {
        ADAPTER_EXTENSION_NAMESPACE: {
            "name": info.format,
            "version": info.version,
        }
    }


def _count_doc_records(doc: AtifTrajectoriesDocument) -> int:
    # Line-1 meta + sessions + per-trajectory header/steps + extensions + unknown records.
    total = 1 + len(doc.sessions) + len(doc.extensions) + len(doc.unknown_records)
    for entry in doc.trajectories:
        total += 1 + len(entry.steps)
    return total


def _resolve_target(
    registry: AdapterRegistry,
    to_format: str | Exporter | PathExporter,
) -> tuple[FormatSpec, Exporter | PathExporter | None, str | None]:
    """Return ``(canonical_target_spec, exporter_or_none, concrete_target_version)``."""
    if isinstance(to_format, str):
        spec = parse_format_spec(to_format, canonicalize_atif=True)
        if spec.is_atif:
            return spec, None, spec.version
        exporter, target_ver = registry.get_exporter(to_format)
        resolved_spec = FormatSpec(spec.format, target_ver)
        return resolved_spec, exporter, target_ver
    if isinstance(to_format, (Exporter, PathExporter)):
        info = get_adapter_info(to_format)
        vers = adapter_export_versions(to_format)
        target_ver = max(vers, key=version_sort_key) if vers else None
        return FormatSpec(info.format, target_ver), to_format, target_ver
    raise TypeError(
        f"to_format must be a format specifier string or an Exporter/PathExporter, "
        f"got {type(to_format).__name__}."
    )


def _resolve_explicit_source(
    registry: AdapterRegistry,
    from_format: str | Importer | PathImporter,
) -> tuple[FormatSpec, Importer | PathImporter | None]:
    """Return ``(source_spec, importer_or_none)`` for an explicit ``from_format``."""
    if isinstance(from_format, str):
        spec = parse_format_spec(from_format, canonicalize_atif=True)
        if spec.is_atif:
            return spec, None
        importer = registry.get_importer(from_format)
        return spec, importer
    if isinstance(from_format, (Importer, PathImporter)):
        info = get_adapter_info(from_format)
        return FormatSpec(info.format, None), from_format
    raise TypeError(
        f"from_format must be a format specifier string, Importer/PathImporter, or None; "
        f"got {type(from_format).__name__}."
    )


def _create_umask_temp_file(directory: Path) -> Path:
    """Create a unique temp file in ``directory`` respecting the process ``umask``."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for _ in range(32):
        candidate = directory / f".atif-tmp-{secrets.token_hex(8)}"
        try:
            fd = os.open(candidate, flags, 0o666)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise OSError(f"Failed to create unique temporary file in {directory}")


def _atomic_file_write(
    destination: Path,
    write_fn: Callable[[Path], ConvertResult],
) -> ConvertResult:
    if destination.exists() and destination.is_dir():
        raise ValueError(f"Destination path must be a file, not a directory: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _create_umask_temp_file(destination.parent)
    try:
        result = write_fn(tmp_path)
        os.replace(tmp_path, destination)
        return result
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _is_gzip_path(path: Path) -> bool:
    return path.name.lower().endswith(".gz")


def _is_gzip_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def _maybe_gunzip_bytes(raw: bytes) -> bytes:
    if not raw.startswith(b"\x1f\x8b"):
        return raw
    try:
        return gzip.decompress(raw)
    except (EOFError, OSError, zlib.error) as exc:
        raise AtifDecodeError(f"Truncated or corrupt gzip stream: {exc}", line=1) from exc


@contextmanager
def _open_output_binary(path: Path, *, compress_gzip: bool) -> Generator[BinaryIO, None, None]:
    with path.open("wb") as raw_fh:
        if compress_gzip:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz:
                yield cast(BinaryIO, gz)
        else:
            yield raw_fh


def _compress_file_to_gzip(src_path: Path, dst_path: Path) -> None:
    with src_path.open("rb") as in_fh, _open_output_binary(dst_path, compress_gzip=True) as out_fh:
        shutil.copyfileobj(in_fh, out_fh)


def atomic_write_bytes(destination: Path, data: bytes, *, compress_gzip: bool = False) -> None:
    """Atomically write ``data`` to ``destination`` respecting the process ``umask``.

    When ``compress_gzip`` is ``True``, writes deterministic gzip output
    (``mtime=0``, ``filename=""``).
    """

    def _write(tmp_path: Path) -> ConvertResult:
        with _open_output_binary(tmp_path, compress_gzip=compress_gzip) as out_fh:
            out_fh.write(data)
        return ConvertResult()

    _atomic_file_write(destination, _write)


def _check_not_same_path(src: Path, dst: Path) -> None:
    if src.resolve() == dst.resolve():
        raise ValueError(
            f"Refusing to overwrite source file {src}; choose a different destination."
        )


def _parse_emitted_atif_events(
    raw_bytes: bytes,
    *,
    findings_out: list[Finding] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Read an ATIF-E NDJSON byte buffer into ``(meta_extensions, event_records)`` (zero-dep)."""
    meta_ext: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    if not raw_bytes.strip():
        return meta_ext, events
    for lineno, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            rec = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if findings_out is not None:
                findings_out.append(
                    Finding(
                        rule_id="adapter-invalid-event-json",
                        severity=Severity.ERROR,
                        message=f"Invalid JSON in emitted ATIF-E stream: {exc}",
                        line=lineno,
                    )
                )
            continue
        if not isinstance(rec, dict):
            if findings_out is not None:
                findings_out.append(
                    Finding(
                        rule_id="adapter-invalid-event-json",
                        severity=Severity.ERROR,
                        message="Emitted ATIF-E record must be a JSON object.",
                        line=lineno,
                    )
                )
            continue
        if rec.get("type") == "meta":
            meta = rec.get("meta")
            if isinstance(meta, Mapping):
                exts = meta.get("extensions")
                if isinstance(exts, Mapping):
                    for k, v in exts.items():
                        if isinstance(k, str) and isinstance(v, Mapping):
                            meta_ext[k] = dict(v)
        else:
            events.append(rec)
    return meta_ext, events


def _ensure_nonempty_events_content(
    events: Sequence[Mapping[str, Any]],
    *,
    saw_nonempty_input: bool,
    adapter: Any,
) -> None:
    if (
        saw_nonempty_input
        and not adapter_allow_empty_output(adapter)
        and not has_step_or_action_events(events)
    ):
        fmt = get_adapter_info(adapter).format
        raise UnsupportedFormatError(
            f"Adapter {fmt!r} produced no step or action events from non-empty input."
        )


def _import_native_to_atif_stream(
    importer: Importer | PathImporter,
    source: BinaryIO,
    destination: BinaryIO,
    *,
    options: ConvertOptions,
    registry: AdapterRegistry | None = None,
    initial_nonempty: bool = False,
    source_path: Path | None = None,
    sniff_content: bool = True,
) -> ConvertResult:
    """Run ``importer`` streaming directly to ``destination`` without full-output buffering.

    Prefers :meth:`PathImporter.import_path` when ``source_path`` is already on disk (required
    for directory inputs and zero-GIL native file I/O). When ``sniff_content=True``, wraps
    ``destination`` in :class:`ContentSniffingBinaryIO` so bytes flow straight through while
    validating that at least one step/action record is emitted on non-empty input.
    """
    info = registry.info_for(importer) if registry is not None else get_adapter_info(importer)
    emits = adapter_emits_format(importer)
    allow_empty = adapter_allow_empty_output(importer)
    rt_id = adapter_runtime_id(info)

    # Prefer PathImporter when we have a real on-disk source (especially directories), or when
    # the adapter only implements PathImporter.
    use_path_importer = isinstance(importer, PathImporter) and (
        (source_path is not None and (source_path.is_dir() or not isinstance(importer, Importer)))
        or not isinstance(importer, Importer)
    )
    if use_path_importer:
        assert isinstance(importer, PathImporter)
        with tempfile.TemporaryDirectory(prefix="atif-path-imp-") as tmpdir:
            tmp_dir = Path(tmpdir)
            if source_path is not None:
                in_path = source_path
                saw_nonempty = True if source_path.is_dir() else source_path.stat().st_size > 0
            else:
                raw_in = source.read()
                saw_nonempty = bool(raw_in.strip())
                in_path = tmp_dir / (
                    Path(options.filename).name if options.filename else "input.bin"
                )
                in_path.write_bytes(raw_in)
            out_path = tmp_dir / "output.jsonl"
            res = importer.import_path(in_path, out_path, options=options)
            raw = out_path.read_bytes() if out_path.exists() else b""
            if sniff_content and saw_nonempty and not allow_empty:
                sniffer = ContentSniffingBinaryIO(destination, emits_format=emits)
                sniffer.write(raw)
                sniffer.finalize()
                if not sniffer.saw_content:
                    raise UnsupportedFormatError(
                        f"Adapter {info.format!r} produced no step or action events from "
                        "non-empty input."
                    )
            else:
                destination.write(raw)
            return ConvertResult(
                records_written=res.records_written,
                findings=res.findings,
                from_format=res.from_format or info.format,
                to_format=emits,
                adapter_ids=res.adapter_ids or (rt_id,),
            )

    assert isinstance(importer, Importer)
    tracker = TrackingBinaryIO(source, initial_nonempty=initial_nonempty)
    if sniff_content and not allow_empty:
        sniffer = ContentSniffingBinaryIO(destination, emits_format=emits)
        res = importer.import_stream(
            cast(BinaryIO, tracker), cast(BinaryIO, sniffer), options=options
        )
        sniffer.finalize()
        if tracker.saw_nonwhitespace and not sniffer.saw_content:
            raise UnsupportedFormatError(
                f"Adapter {info.format!r} produced no step or action events from non-empty input."
            )
    else:
        res = importer.import_stream(cast(BinaryIO, tracker), destination, options=options)
    return ConvertResult(
        records_written=res.records_written,
        findings=res.findings,
        from_format=res.from_format or info.format,
        to_format=emits,
        adapter_ids=res.adapter_ids or (rt_id,),
    )


def _consolidate_to_document(
    events: Iterable[dict[str, Any]],
    *,
    meta_extensions: Mapping[str, Mapping[str, Any]] | None,
    self_contained: bool,
    normalizer: ActionNormalizer | None,
) -> AtifTrajectoriesDocument:
    doc = consolidate_events(
        events,
        bundle=True,
        self_contained=self_contained,
        meta_extensions=meta_extensions,
    )
    if normalizer is not None:
        from atif.normalization import normalize_document_actions

        doc = normalize_document_actions(doc, normalizer, overwrite=True)
    return doc


def _load_source_to_v2_doc(
    source_spec: FormatSpec,
    importer: Importer | PathImporter | None,
    stream: BinaryIO,
    *,
    options: ConvertOptions,
    self_contained: bool,
    normalizer: ActionNormalizer | None,
    registry: AdapterRegistry | None = None,
    initial_nonempty: bool = False,
    source_path: Path | None = None,
) -> tuple[AtifTrajectoriesDocument, list[Finding], tuple[str, ...]]:
    """Bring ANY source format onto the ATIF v2.0 trajectories hub."""
    import atif

    findings: list[Finding] = []

    if source_spec.is_atif_v2_trajectories:
        doc = atif.load_trajectories(stream, on_finding=findings.append)
        if normalizer is not None:
            from atif.normalization import normalize_document_actions

            doc = normalize_document_actions(doc, normalizer, overwrite=True)
        return doc, findings, ()

    if source_spec.is_atif_v2_events:
        loaded = atif.load(stream, format="v2_events", on_finding=findings.append)
        doc = atif.hydrate(
            atif.consolidate(loaded, self_contained=self_contained),  # ty: ignore[invalid-argument-type]
            recompute=False,
        )
        if normalizer is not None:
            from atif.normalization import normalize_document_actions

            doc = normalize_document_actions(doc, normalizer, overwrite=True)
        return doc, findings, ("atif-consolidator",)

    if source_spec.is_atif_v1:
        v1_traj = atif.load(stream, format="v1_trajectory", on_finding=findings.append)
        doc = atif.upgrade_v1(
            v1_traj,  # ty: ignore[invalid-argument-type]
            normalizer=normalizer,
            on_finding=findings.append,
        )
        return doc, findings, ("atif-v1",)

    assert importer is not None
    info = registry.info_for(importer) if registry is not None else get_adapter_info(importer)
    rt_id = adapter_runtime_id(info)
    eff_opts = (
        replace(options, normalize=False)
        if normalizer is not None and options.normalize
        else options
    )
    emits = adapter_emits_format(importer)

    # Fast path for adapters whose iter_events() is lossless (no findings dropped) and
    # source is not a directory requiring PathImporter.
    if (
        isinstance(importer, EventIteratorAdapter)
        and getattr(importer, "_fast_iter_events", False)
        and emits == ATIF_V2_EVENTS_FORMAT
        and not (source_path is not None and source_path.is_dir())
    ):
        tracker = TrackingBinaryIO(stream, initial_nonempty=initial_nonempty)
        raw_iter = importer.iter_events(cast(BinaryIO, tracker), options=eff_opts)
        hinted = iter_apply_hints(
            raw_iter, model=eff_opts.model, agent_version=eff_opts.agent_version
        )
        events = [rec if eff_opts.normalize else strip_canonical_from_event(rec) for rec in hinted]
        _ensure_nonempty_events_content(
            events, saw_nonempty_input=tracker.saw_nonwhitespace, adapter=importer
        )
        doc = _consolidate_to_document(
            events,
            meta_extensions=_provenance_extensions(importer, registry=registry),
            self_contained=self_contained,
            normalizer=normalizer,
        )
        return doc, findings, (rt_id,)

    # Stream / PathImporter path: single pass into BytesIO, parsed ONCE (preserving parse findings).
    buf = io.BytesIO()
    tracker_in = TrackingBinaryIO(stream, initial_nonempty=initial_nonempty)
    imp_res = _import_native_to_atif_stream(
        importer,
        cast(BinaryIO, tracker_in),
        buf,
        options=eff_opts,
        registry=registry,
        initial_nonempty=initial_nonempty,
        source_path=source_path,
        sniff_content=False,
    )
    findings.extend(imp_res.findings)
    raw_atif = buf.getvalue()
    saw_nonempty = tracker_in.saw_nonwhitespace or (
        source_path is not None
        and (source_path.is_dir() or (source_path.exists() and source_path.stat().st_size > 0))
    )

    if emits == ATIF_V2_FORMAT:
        if saw_nonempty and not raw_atif.strip() and not adapter_allow_empty_output(importer):
            raise UnsupportedFormatError(
                f"Adapter {info.format!r} produced no step or action events from non-empty input."
            )
        doc = atif.load_trajectories(io.BytesIO(raw_atif), on_finding=findings.append)
        if normalizer is not None:
            from atif.normalization import normalize_document_actions

            doc = normalize_document_actions(doc, normalizer, overwrite=True)
        return doc, findings, imp_res.adapter_ids or (rt_id,)

    meta_ext, events = _parse_emitted_atif_events(raw_atif, findings_out=findings)
    _ensure_nonempty_events_content(events, saw_nonempty_input=saw_nonempty, adapter=importer)
    for ns, payload in _provenance_extensions(importer, registry=registry).items():
        meta_ext.setdefault(ns, payload)
    doc = _consolidate_to_document(
        events,
        meta_extensions=meta_ext,
        self_contained=self_contained,
        normalizer=normalizer,
    )
    return doc, findings, imp_res.adapter_ids or (rt_id,)


def _export_from_v2_bytes(
    target_spec: FormatSpec,
    exporter: Exporter | PathExporter | None,
    target_version: str | None,
    v2_bytes: bytes,
    destination: BinaryIO,
    *,
    options: ConvertOptions,
    registry: AdapterRegistry | None = None,
    doc: AtifTrajectoriesDocument | None = None,
) -> ConvertResult:
    """Export ATIF v2.0 trajectories bytes (or loaded doc) into ``target_spec``."""
    import atif

    if target_spec.is_atif_v2_trajectories:
        destination.write(v2_bytes)
        records = _count_doc_records(doc) if doc is not None else v2_bytes.count(b"\n")
        return ConvertResult(
            records_written=records,
            to_format=ATIF_V2_FORMAT,
        )

    if target_spec.is_atif_v1:
        findings: list[Finding] = []
        v2_doc = doc if doc is not None else atif.load_trajectories(io.BytesIO(v2_bytes))
        v1_list = atif.downgrade_to_v1(v2_doc, on_finding=findings.append)
        if not v1_list:
            raise ValueError("No trajectories found to downgrade to ATIF v1.")
        if len(v1_list) > 1:
            raise ValueError(
                f"Document contains {len(v1_list)} trajectories, but ATIF v1.x stores one "
                "trajectory per file. Use atif.downgrade_to_v1() or "
                "'atif convert --to atif@1 -o FILE'."
            )
        raw_v1 = atif.dumps(v1_list[0])
        destination.write(raw_v1)
        return ConvertResult(
            records_written=1,
            findings=tuple(findings),
            to_format=str(target_spec),
            adapter_ids=("atif-v1",),
        )

    assert exporter is not None
    info = registry.info_for(exporter) if registry is not None else get_adapter_info(exporter)
    rt_id = adapter_runtime_id(info)
    if isinstance(exporter, Exporter):
        exp_res = exporter.export_stream(
            io.BytesIO(v2_bytes),
            destination,
            target_version=target_version,
            options=options,
        )
        return ConvertResult(
            records_written=exp_res.records_written,
            findings=exp_res.findings,
            to_format=str(target_spec),
            adapter_ids=exp_res.adapter_ids or (rt_id,),
        )

    with tempfile.TemporaryDirectory(prefix="atif-path-exp-") as tmpdir:
        tmp_dir = Path(tmpdir)
        in_path = tmp_dir / "input.atif.jsonl"
        out_path = tmp_dir / "output.bin"
        in_path.write_bytes(v2_bytes)
        exp_res = exporter.export_path(
            in_path, out_path, target_version=target_version, options=options
        )
        if out_path.exists():
            destination.write(out_path.read_bytes())
        return ConvertResult(
            records_written=exp_res.records_written,
            findings=exp_res.findings,
            to_format=str(target_spec),
            adapter_ids=exp_res.adapter_ids or (rt_id,),
        )


def _resolve_stream_source(
    registry: AdapterRegistry,
    source: BinaryIO,
    *,
    from_format: str | Importer | PathImporter | None,
    filename: str | None,
) -> tuple[FormatSpec, Importer | PathImporter | None, BinaryIO, bool]:
    """Resolve source format from explicit ``from_format`` or auto-detect via prefix peek."""
    if from_format is not None:
        spec, importer = _resolve_explicit_source(registry, from_format)
        return spec, importer, source, False

    seekable = bool(getattr(source, "seekable", lambda: False)())
    if seekable:
        pos = source.tell()
        sample = _read_detect_sample_from_binary(source, filename=filename, restore_pos=False)
        source.seek(pos)
        replayed: BinaryIO = source
    else:
        sample = _read_detect_sample_from_binary(source, filename=filename, restore_pos=False)
        replayed = cast(BinaryIO, PrefixedBinaryIO(sample, source))

    initial_nonempty = bool(sample.strip())
    detected = registry.detect_source_bytes(sample, filename=filename)
    if detected is None:
        target = f" for {filename}" if filename else ""
        raise UnsupportedFormatError(
            f"Could not auto-detect format{target}; pass from_format=<name> explicitly."
        )
    if detected.is_atif:
        return detected, None, replayed, initial_nonempty
    importer = registry.get_importer(str(detected))
    return detected, importer, replayed, initial_nonempty


def run_convert_stream(
    registry: AdapterRegistry,
    source: BinaryIO,
    destination: BinaryIO,
    *,
    from_format: str | Importer | PathImporter | None = None,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    source_path: Path | None = None,
) -> ConvertResult:
    """Execute hub-and-spoke conversion from binary stream ``source`` to ``destination``."""
    import atif

    opts = options or ConvertOptions()
    eff_name = opts.filename or _stream_filename(source)
    eff_opts = opts if opts.filename == eff_name else replace(opts, filename=eff_name)

    target_spec, exporter, target_ver = _resolve_target(registry, to_format)
    if target_spec.is_atif_v2_events and normalizer is not None:
        raise ValueError(
            f"normalizer= requires consolidated trajectories ({ATIF_V2_FORMAT}) and cannot be "
            f"used with to_format={ATIF_V2_EVENTS_FORMAT!r}; use ConvertOptions(normalize=False) "
            "to disable built-in canonical action enrichment."
        )

    source_spec, importer, stream, initial_nonempty = _resolve_stream_source(
        registry, source, from_format=from_format, filename=eff_name
    )

    # Zero-dependency fast path 1: native -> atif-e@2.0 (true streaming, zero output buffering).
    if target_spec.is_atif_v2_events:
        if source_spec.is_atif_v2_events:
            raw = _maybe_gunzip_bytes(stream.read())
            destination.write(raw)
            return ConvertResult(
                records_written=raw.count(b"\n"),
                from_format=ATIF_V2_EVENTS_FORMAT,
                to_format=ATIF_V2_EVENTS_FORMAT,
            )
        if source_spec.is_atif:
            raise UnsupportedFormatError(
                f"Cannot convert {source_spec} directly to {ATIF_V2_EVENTS_FORMAT}; "
                f"target {ATIF_V2_FORMAT} instead."
            )
        assert importer is not None
        if adapter_emits_format(importer) != ATIF_V2_EVENTS_FORMAT:
            raise UnsupportedFormatError(
                f"Adapter {get_adapter_info(importer).format!r} emits {ATIF_V2_FORMAT}, "
                f"not {ATIF_V2_EVENTS_FORMAT}."
            )
        res = _import_native_to_atif_stream(
            importer,
            stream,
            destination,
            options=eff_opts,
            registry=registry,
            initial_nonempty=initial_nonempty,
            source_path=source_path,
            sniff_content=True,
        )
        return ConvertResult(
            records_written=res.records_written,
            findings=res.findings,
            from_format=str(source_spec),
            to_format=ATIF_V2_EVENTS_FORMAT,
            adapter_ids=res.adapter_ids,
        )

    # Zero-dep fast path 2: atif@2.0 -> native Exporter (bypassed when normalizer is provided).
    if (
        exporter is not None
        and normalizer is None
        and (
            (
                source_spec.is_atif_v2_trajectories
                and adapter_accepts_format(exporter) == ATIF_V2_FORMAT
            )
            or (
                source_spec.is_atif_v2_events
                and adapter_accepts_format(exporter) == ATIF_V2_EVENTS_FORMAT
            )
        )
    ):
        raw_atif = _maybe_gunzip_bytes(stream.read())
        exp_res = _export_from_v2_bytes(
            target_spec,
            exporter,
            target_ver,
            raw_atif,
            destination,
            options=eff_opts,
            registry=registry,
        )
        return ConvertResult(
            records_written=exp_res.records_written,
            findings=exp_res.findings,
            from_format=str(source_spec),
            to_format=str(target_spec),
            adapter_ids=exp_res.adapter_ids,
        )

    # Zero-dep fast path 3: atif@2.0 -> atif@2.0 identity copy when no normalizer requested.
    if (
        source_spec.is_atif_v2_trajectories
        and target_spec.is_atif_v2_trajectories
        and normalizer is None
    ):
        raw_atif = _maybe_gunzip_bytes(stream.read())
        destination.write(raw_atif)
        return ConvertResult(
            records_written=raw_atif.count(b"\n"),
            from_format=ATIF_V2_FORMAT,
            to_format=ATIF_V2_FORMAT,
        )

    # Special case: native A -> native B where B accepts raw atif-e@2.0 directly.
    if (
        exporter is not None
        and importer is not None
        and adapter_accepts_format(exporter) == ATIF_V2_EVENTS_FORMAT
        and adapter_emits_format(importer) == ATIF_V2_EVENTS_FORMAT
        and normalizer is None
    ):
        mid = io.BytesIO()
        hop1 = _import_native_to_atif_stream(
            importer,
            stream,
            mid,
            options=eff_opts,
            registry=registry,
            initial_nonempty=initial_nonempty,
            source_path=source_path,
            sniff_content=True,
        )
        hop2 = _export_from_v2_bytes(
            target_spec,
            exporter,
            target_ver,
            mid.getvalue(),
            destination,
            options=eff_opts,
            registry=registry,
        )
        return ConvertResult(
            records_written=hop2.records_written,
            findings=hop1.findings + hop2.findings,
            from_format=str(source_spec),
            to_format=str(target_spec),
            adapter_ids=hop1.adapter_ids + hop2.adapter_ids,
        )

    # Standard hub path: bring source to ATIF v2.0 trajectories document, then export to target.
    doc, hop1_findings, hop1_ids = _load_source_to_v2_doc(
        source_spec,
        importer,
        stream,
        options=eff_opts,
        self_contained=self_contained,
        normalizer=normalizer,
        registry=registry,
        initial_nonempty=initial_nonempty,
        source_path=source_path,
    )
    v2_bytes = atif.dumps(doc)
    hop2 = _export_from_v2_bytes(
        target_spec,
        exporter,
        target_ver,
        v2_bytes,
        destination,
        options=eff_opts,
        registry=registry,
        doc=doc,
    )
    return ConvertResult(
        records_written=hop2.records_written,
        findings=tuple(hop1_findings) + hop2.findings,
        from_format=str(source_spec),
        to_format=str(target_spec),
        adapter_ids=hop1_ids + hop2.adapter_ids,
    )


def run_convert_file(
    registry: AdapterRegistry,
    source: PathLike,
    destination: PathLike,
    *,
    from_format: str | Importer | PathImporter | None = None,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
) -> ConvertResult:
    """Execute hub-and-spoke conversion from ``source`` file to ``destination`` file atomically."""
    src_path = Path(source).expanduser()
    dst_path = Path(destination).expanduser()
    if not src_path.exists():
        raise FileNotFoundError(f"Source path does not exist: {src_path}")
    _check_not_same_path(src_path, dst_path)

    opts = options or ConvertOptions()
    eff_opts = opts if opts.filename is not None else replace(opts, filename=str(src_path))
    target_spec, exporter, target_ver = _resolve_target(registry, to_format)

    if target_spec.is_atif_v2_events and normalizer is not None:
        raise ValueError(
            f"normalizer= requires consolidated trajectories ({ATIF_V2_FORMAT}) and cannot be "
            f"used with to_format={ATIF_V2_EVENTS_FORMAT!r}; use ConvertOptions(normalize=False) "
            "to disable built-in canonical action enrichment."
        )

    if from_format is not None:
        source_spec, importer = _resolve_explicit_source(registry, from_format)
    else:
        if src_path.is_dir():
            raise UnsupportedFormatError(
                f"Cannot auto-detect format for directory {src_path}; pass from_format=<name>."
            )
        detected = registry.detect_source(src_path)
        if detected is None:
            raise UnsupportedFormatError(
                f"Could not auto-detect format for {src_path}; pass from_format=<name> explicitly."
            )
        source_spec = detected
        importer = None if detected.is_atif else registry.get_importer(str(detected))

    if importer is not None and callable(
        get_sources := getattr(importer, "source_files_for_path", None)
    ):
        for backing in get_sources(src_path):
            _check_not_same_path(backing, dst_path)

    is_gz = _is_gzip_path(dst_path)

    # Fast path A: PathImporter direct write when target matches adapter's emits_format.
    if (
        importer is not None
        and isinstance(importer, PathImporter)
        and str(target_spec) == adapter_emits_format(importer)
        and normalizer is None
        and not self_contained
    ):
        info = registry.info_for(importer)
        rt_id = adapter_runtime_id(info)

        def _write_via_path_importer(tmp_path: Path) -> ConvertResult:
            if is_gz:
                with tempfile.TemporaryDirectory(prefix="atif-path-imp-gz-") as tmpdir:
                    raw_out = Path(tmpdir) / "output.bin"
                    raw_out.touch()
                    res = importer.import_path(src_path, raw_out, options=eff_opts)
                    _compress_file_to_gzip(raw_out, tmp_path)
            else:
                res = importer.import_path(src_path, tmp_path, options=eff_opts)
            return ConvertResult(
                records_written=res.records_written,
                findings=res.findings,
                from_format=str(source_spec),
                to_format=str(target_spec),
                adapter_ids=res.adapter_ids or (rt_id,),
            )

        return _atomic_file_write(dst_path, _write_via_path_importer)

    # Fast path B: PathExporter direct write when source matches and no normalizer requested.
    if (
        exporter is not None
        and isinstance(exporter, PathExporter)
        and normalizer is None
        and not _is_gzip_file(src_path)
        and (
            (
                source_spec.is_atif_v2_trajectories
                and adapter_accepts_format(exporter) == ATIF_V2_FORMAT
            )
            or (
                source_spec.is_atif_v2_events
                and adapter_accepts_format(exporter) == ATIF_V2_EVENTS_FORMAT
            )
        )
    ):
        info = registry.info_for(exporter)
        rt_id = adapter_runtime_id(info)

        def _write_via_path_exporter(tmp_path: Path) -> ConvertResult:
            if is_gz:
                with tempfile.TemporaryDirectory(prefix="atif-path-exp-gz-") as tmpdir:
                    raw_out = Path(tmpdir) / "output.bin"
                    raw_out.touch()
                    res = exporter.export_path(
                        src_path, raw_out, target_version=target_ver, options=eff_opts
                    )
                    _compress_file_to_gzip(raw_out, tmp_path)
            else:
                res = exporter.export_path(
                    src_path, tmp_path, target_version=target_ver, options=eff_opts
                )
            return ConvertResult(
                records_written=res.records_written,
                findings=res.findings,
                from_format=str(source_spec),
                to_format=str(target_spec),
                adapter_ids=res.adapter_ids or (rt_id,),
            )

        return _atomic_file_write(dst_path, _write_via_path_exporter)

    if src_path.is_dir() and not (importer is not None and isinstance(importer, PathImporter)):
        raise IsADirectoryError(
            f"Source path is a directory ({src_path}), and adapter does not implement PathImporter."
        )

    def _write_via_stream(tmp_path: Path) -> ConvertResult:
        resolved_from: str | Importer | PathImporter = (
            importer if importer is not None else str(source_spec)
        )
        if src_path.is_dir():
            with _open_output_binary(tmp_path, compress_gzip=is_gz) as out_fh:
                return run_convert_stream(
                    registry,
                    io.BytesIO(),
                    out_fh,
                    from_format=resolved_from,
                    to_format=to_format,
                    options=eff_opts,
                    self_contained=self_contained,
                    normalizer=normalizer,
                    source_path=src_path,
                )
        with (
            src_path.open("rb") as in_fh,
            _open_output_binary(tmp_path, compress_gzip=is_gz) as out_fh,
        ):
            return run_convert_stream(
                registry,
                in_fh,
                out_fh,
                from_format=resolved_from,
                to_format=to_format,
                options=eff_opts,
                self_contained=self_contained,
                normalizer=normalizer,
                source_path=src_path,
            )

    return _atomic_file_write(dst_path, _write_via_stream)


def _open_stream_source(
    source: StreamSource, *, options: ConvertOptions
) -> tuple[BinaryIO, ConvertOptions, bool, Path | None, Callable[[], None] | None]:
    if isinstance(source, (bytes, bytearray)):
        raise TypeError(
            "Expected a file path or open stream; "
            "use load_bytes() / iter_events_bytes() for raw bytes."
        )
    if isinstance(source, (str, os.PathLike)):
        path = Path(source).expanduser()
        eff_opts = options if options.filename is not None else replace(options, filename=str(path))
        if path.is_dir():
            return io.BytesIO(), eff_opts, True, path, None
        fh = path.open("rb")
        return fh, eff_opts, False, path, fh.close
    if isinstance(source, io.TextIOBase):
        eff_name = options.filename or _stream_filename(source)
        eff_opts = options if options.filename == eff_name else replace(options, filename=eff_name)
        raw = source.read().encode("utf-8")
        return io.BytesIO(raw), eff_opts, bool(raw.strip()), None, None
    if hasattr(source, "read"):
        eff_name = options.filename or _stream_filename(source)
        eff_opts = options if options.filename == eff_name else replace(options, filename=eff_name)
        return cast(BinaryIO, source), eff_opts, False, None, None
    raise TypeError(
        f"Expected a file path (str | os.PathLike) or open stream; got {type(source).__name__}."
    )


def run_load(
    registry: AdapterRegistry,
    source: StreamSource,
    *,
    from_format: str | Importer | PathImporter | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> AtifTrajectoriesDocument:
    """Load ``source`` path or open stream into a strongly typed ``AtifTrajectoriesDocument``."""
    opts = options or ConvertOptions()
    bin_stream, eff_opts, initial_nonempty, src_path, close_fn = _open_stream_source(
        source, options=opts
    )
    try:
        if src_path is not None and src_path.is_dir():
            if from_format is None:
                raise UnsupportedFormatError(
                    f"Cannot auto-detect format for directory {src_path}; pass from_format=<name>."
                )
            source_spec, importer = _resolve_explicit_source(registry, from_format)
            if not (importer is not None and isinstance(importer, PathImporter)):
                raise IsADirectoryError(
                    f"Source path is a directory ({src_path}), and adapter does not implement "
                    "PathImporter."
                )
            stream = bin_stream
        else:
            source_spec, importer, stream, peek_nonempty = _resolve_stream_source(
                registry, bin_stream, from_format=from_format, filename=eff_opts.filename
            )
            initial_nonempty = initial_nonempty or peek_nonempty

        doc, findings, _ = _load_source_to_v2_doc(
            source_spec,
            importer,
            stream,
            options=eff_opts,
            self_contained=self_contained,
            normalizer=normalizer,
            registry=registry,
            initial_nonempty=initial_nonempty,
            source_path=src_path,
        )
        _emit_findings(findings, on_finding)
        return doc
    finally:
        if close_fn is not None:
            close_fn()


def run_load_bytes(
    registry: AdapterRegistry,
    data: BytesSource,
    *,
    from_format: str | Importer | PathImporter | None = None,
    options: ConvertOptions | None = None,
    self_contained: bool = False,
    normalizer: ActionNormalizer | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> AtifTrajectoriesDocument:
    """Load an in-memory payload into an ``AtifTrajectoriesDocument``."""
    raw = _coerce_bytes(data)
    return run_load(
        registry,
        io.BytesIO(raw),
        from_format=from_format,
        options=options,
        self_contained=self_contained,
        normalizer=normalizer,
        on_finding=on_finding,
    )


def run_dump(
    registry: AdapterRegistry,
    document: AtifTrajectoriesDocument,
    destination: PathLike,
    *,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
) -> ConvertResult:
    """Export an ``AtifTrajectoriesDocument`` atomically to ``destination`` in ``to_format``."""
    import atif

    dst_path = Path(destination).expanduser()
    opts = options or ConvertOptions()
    target_spec, exporter, target_ver = _resolve_target(registry, to_format)
    v2_bytes = atif.dumps(document)

    is_gz = _is_gzip_path(dst_path)

    def _write(tmp_path: Path) -> ConvertResult:
        if exporter is not None and isinstance(exporter, PathExporter):
            with tempfile.TemporaryDirectory(prefix="atif-dump-exp-") as tmpdir:
                in_path = Path(tmpdir) / "doc.atif.jsonl"
                in_path.write_bytes(v2_bytes)
                info = registry.info_for(exporter)
                rt_id = adapter_runtime_id(info)
                if is_gz:
                    raw_out = Path(tmpdir) / "output.bin"
                    raw_out.touch()
                    res = exporter.export_path(
                        in_path, raw_out, target_version=target_ver, options=opts
                    )
                    _compress_file_to_gzip(raw_out, tmp_path)
                else:
                    res = exporter.export_path(
                        in_path, tmp_path, target_version=target_ver, options=opts
                    )
                return ConvertResult(
                    records_written=res.records_written,
                    findings=res.findings,
                    from_format=ATIF_V2_FORMAT,
                    to_format=str(target_spec),
                    adapter_ids=res.adapter_ids or (rt_id,),
                )
        with _open_output_binary(tmp_path, compress_gzip=is_gz) as fh:
            res = _export_from_v2_bytes(
                target_spec,
                exporter,
                target_ver,
                v2_bytes,
                fh,
                options=opts,
                registry=registry,
                doc=document,
            )
            return ConvertResult(
                records_written=res.records_written,
                findings=res.findings,
                from_format=ATIF_V2_FORMAT,
                to_format=str(target_spec),
                adapter_ids=res.adapter_ids,
            )

    return _atomic_file_write(dst_path, _write)


def run_dump_bytes(
    registry: AdapterRegistry,
    document: AtifTrajectoriesDocument,
    *,
    to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
    options: ConvertOptions | None = None,
    on_finding: Callable[[Finding], None] | None = None,
) -> bytes:
    """Export an ``AtifTrajectoriesDocument`` to ``bytes`` in ``to_format``."""
    import atif

    opts = options or ConvertOptions()
    target_spec, exporter, target_ver = _resolve_target(registry, to_format)
    v2_bytes = atif.dumps(document)
    buf = io.BytesIO()
    res = _export_from_v2_bytes(
        target_spec,
        exporter,
        target_ver,
        v2_bytes,
        buf,
        options=opts,
        registry=registry,
        doc=document,
    )
    _emit_findings(res.findings, on_finding)
    return buf.getvalue()


def _wrap_event_iterator(
    raw_events: Iterable[dict[str, Any]],
    *,
    adapter_name: str,
    options: ConvertOptions,
    is_nonempty: Callable[[], bool],
    allow_empty: bool = False,
    on_close: Callable[[], None] | None = None,
) -> Iterator[dict[str, Any]]:
    saw_content = False
    try:
        stream = iter_apply_hints(
            raw_events, model=options.model, agent_version=options.agent_version
        )
        for rec in stream:
            out = rec if options.normalize else strip_canonical_from_event(rec)
            if not saw_content and out.get("type") == "event":
                ev = out.get("event")
                if isinstance(ev, Mapping) and ("step" in ev or "action" in ev):
                    saw_content = True
            yield out
        if is_nonempty() and not saw_content and not allow_empty:
            raise UnsupportedFormatError(
                f"Adapter {adapter_name!r} produced no step or action events from non-empty input."
            )
    finally:
        if on_close is not None:
            on_close()


def run_iter_events(
    registry: AdapterRegistry,
    source: StreamSource,
    *,
    from_format: str | Importer | PathImporter | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF-E ``EventRecord`` dicts from a path or open stream (zero-dependency)."""
    import atif

    opts = options or ConvertOptions()
    bin_stream, eff_opts, initial_nonempty, src_path, close_fn = _open_stream_source(
        source, options=opts
    )
    try:
        source_spec, importer, stream, peek_nonempty = _resolve_stream_source(
            registry, bin_stream, from_format=from_format, filename=eff_opts.filename
        )
        initial_nonempty = initial_nonempty or peek_nonempty
        if source_spec.is_atif_v2_events:
            tracker = TrackingBinaryIO(stream, initial_nonempty=initial_nonempty)

            def _gen_raw() -> Iterator[dict[str, Any]]:
                for rec in atif.iter_raw_records(cast(BinaryIO, tracker)):
                    if rec.get("type") != "meta":
                        yield rec

            return _wrap_event_iterator(
                _gen_raw(),
                adapter_name=ATIF_V2_EVENTS_FORMAT,
                options=eff_opts,
                is_nonempty=lambda: tracker.saw_nonwhitespace,
                on_close=close_fn,
            )
        if source_spec.is_atif:
            raise UnsupportedFormatError(
                f"Cannot stream raw events from {source_spec}; use load() or convert() instead."
            )
        assert importer is not None
        info = get_adapter_info(importer)
        allow_empty = adapter_allow_empty_output(importer)

        if isinstance(importer, EventIteratorAdapter) and not (
            src_path is not None and src_path.is_dir()
        ):
            tracker = TrackingBinaryIO(stream, initial_nonempty=initial_nonempty)
            raw_iter = importer.iter_events(cast(BinaryIO, tracker), options=eff_opts)
            return _wrap_event_iterator(
                raw_iter,
                adapter_name=info.format,
                options=eff_opts,
                is_nonempty=lambda: tracker.saw_nonwhitespace,
                allow_empty=allow_empty,
                on_close=close_fn,
            )

        # Fallback for BinaryIO -> BinaryIO or PathImporter-only adapters.
        def _gen_from_import_stream() -> Iterator[dict[str, Any]]:
            buf = io.BytesIO()
            _import_native_to_atif_stream(
                importer,
                stream,
                buf,
                options=eff_opts,
                initial_nonempty=initial_nonempty,
                source_path=src_path,
                sniff_content=True,
            )
            raw = buf.getvalue()
            if not raw.strip():
                return
            _, parsed_events = _parse_emitted_atif_events(raw)
            yield from parsed_events

        return _wrap_event_iterator(
            _gen_from_import_stream(),
            adapter_name=info.format,
            options=eff_opts,
            is_nonempty=lambda: False,  # already validated by _import_native_to_atif_stream
            allow_empty=allow_empty,
            on_close=close_fn,
        )
    except BaseException:
        if close_fn is not None:
            close_fn()
        raise


def run_iter_events_bytes(
    registry: AdapterRegistry,
    data: BytesSource,
    *,
    from_format: str | Importer | PathImporter | None = None,
    options: ConvertOptions | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream ATIF-E ``EventRecord`` dicts from an in-memory payload (zero-dependency)."""
    raw = _coerce_bytes(data)
    return run_iter_events(registry, io.BytesIO(raw), from_format=from_format, options=options)


def run_open_store(
    registry: AdapterRegistry,
    format: str | SessionStore | SimpleSessionStore,
    *,
    location: PathLike | None = None,
) -> AbstractContextManager[OpenedStore]:
    """Open an ergonomic :class:`OpenedStore` context manager for a registered or local store."""
    store: SessionStore | SimpleSessionStore
    if isinstance(format, str):
        store = registry.get_session_store(format)
    elif isinstance(format, (SessionStore, SimpleSessionStore)):
        store = format
    else:
        raise TypeError(
            f"Expected a format string or SessionStore/SimpleSessionStore, "
            f"got {type(format).__name__}."
        )

    def _iter_ref(
        st: SessionStore | SimpleSessionStore,
        sess: StoreSession,
        ref: SessionRef,
        *,
        options: ConvertOptions | None = None,
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        return _wrap_event_iterator(
            sess.iter_events(ref, options=opts),
            adapter_name=get_adapter_info(st).format,
            options=opts,
            is_nonempty=lambda: (ref.size or 0) > 0,
            allow_empty=adapter_allow_empty_output(st),
        )

    def _load_ref(
        st: SessionStore | SimpleSessionStore,
        sess: StoreSession,
        ref: SessionRef,
        *,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
        on_finding: Callable[[Finding], None] | None = None,
    ) -> AtifTrajectoriesDocument:
        opts = options or ConvertOptions()
        if normalizer is not None and opts.normalize:
            opts = replace(opts, normalize=False)
        # Match _load_source_to_v2_doc(): only take iter_events() shortcut when marked lossless.
        import_session_fn = getattr(sess, "import_session", None)
        use_fast_iter = isinstance(st, EventIteratorAdapter) and getattr(
            st, "_fast_iter_events", False
        )
        if callable(import_session_fn) and not use_fast_iter:
            buf = io.BytesIO()
            res = cast(ConvertResult, import_session_fn(ref, buf, options=opts))
            findings = list(res.findings)
            meta_ext, events = _parse_emitted_atif_events(buf.getvalue(), findings_out=findings)
            _ensure_nonempty_events_content(
                events,
                saw_nonempty_input=(ref.size or 0) > 0,
                adapter=st,
            )
            for ns, payload in _provenance_extensions(st, registry=registry).items():
                meta_ext.setdefault(ns, payload)
            doc = _consolidate_to_document(
                events,
                meta_extensions=meta_ext,
                self_contained=self_contained,
                normalizer=normalizer,
            )
            _emit_findings(findings, on_finding)
            return doc

        events = _iter_ref(st, sess, ref, options=opts)
        return _consolidate_to_document(
            events,
            meta_extensions=_provenance_extensions(st, registry=registry),
            self_contained=self_contained,
            normalizer=normalizer,
        )

    def _convert_ref(
        st: SessionStore | SimpleSessionStore,
        sess: StoreSession,
        ref: SessionRef,
        destination: PathLike,
        *,
        from_format: str | Importer | PathImporter | None = None,
        to_format: str | Exporter | PathExporter = ATIF_V2_FORMAT,
        options: ConvertOptions | None = None,
        self_contained: bool = False,
        normalizer: ActionNormalizer | None = None,
    ) -> ConvertResult:
        opts = options or ConvertOptions()
        for src in ref.source_files():
            _check_not_same_path(src, Path(destination).expanduser())
        if ref.path is not None and (
            from_format is not None or isinstance(st, (Importer, PathImporter))
        ):
            eff_from: str | Importer | PathImporter = (
                from_format if from_format is not None else cast(Importer | PathImporter, st)
            )
            return run_convert_file(
                registry,
                ref.path,
                destination,
                from_format=eff_from,
                to_format=to_format,
                options=opts,
                self_contained=self_contained,
                normalizer=normalizer,
            )
        target_spec, _, _ = _resolve_target(registry, to_format)
        info = registry.info_for(st)
        rt_id = adapter_runtime_id(info)
        if target_spec.is_atif_v2_events:
            if normalizer is not None:
                raise ValueError(
                    f"normalizer= requires consolidated trajectories ({ATIF_V2_FORMAT}) and cannot "
                    f"be used with to_format={ATIF_V2_EVENTS_FORMAT!r}."
                )
            from atif.adapters.streams import write_event_stream

            dst_path = Path(destination).expanduser()
            is_gz = _is_gzip_path(dst_path)

            def _write_ev(tmp_path: Path) -> ConvertResult:
                with _open_output_binary(tmp_path, compress_gzip=is_gz) as fh:
                    res = write_event_stream(
                        fh,
                        _iter_ref(st, sess, ref, options=opts),
                        options=opts,
                        meta_extensions=_provenance_extensions(st, registry=registry),
                    )
                return ConvertResult(
                    records_written=res.records_written,
                    findings=res.findings,
                    from_format=info.format,
                    to_format=ATIF_V2_EVENTS_FORMAT,
                    adapter_ids=(rt_id,),
                )

            return _atomic_file_write(dst_path, _write_ev)

        hop1_findings: list[Finding] = []
        doc = _load_ref(
            st,
            sess,
            ref,
            options=opts,
            self_contained=self_contained,
            normalizer=normalizer,
            on_finding=hop1_findings.append,
        )
        hop2 = run_dump(registry, doc, destination, to_format=to_format, options=opts)
        return ConvertResult(
            records_written=hop2.records_written,
            findings=tuple(hop1_findings) + hop2.findings,
            from_format=info.format,
            to_format=hop2.to_format,
            adapter_ids=(rt_id,) + hop2.adapter_ids,
        )

    @contextmanager
    def _ctx() -> Generator[OpenedStore, None, None]:
        with open_store_session(store, location) as sess:
            yield OpenedStore(
                store=store,
                session=sess,
                load_ref_fn=_load_ref,
                convert_ref_fn=_convert_ref,
                iter_ref_fn=_iter_ref,
            )

    return _ctx()


def _discover_from_store(
    store: SessionStore | SimpleSessionStore,
    locations: Sequence[PathLike | None],
) -> list[SessionRef]:
    refs: list[SessionRef] = []
    seen: set[str] = set()
    fmt = get_adapter_info(store).format
    for loc in locations:
        with open_store_session(store, loc) as sess:
            for ref in sess.discover():
                dedup_key = (
                    f"path:{os.path.realpath(ref.path)}"
                    if ref.path is not None
                    else f"id:{ref.agent or fmt}:{ref.session_id}"
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                refs.append(ref if ref.agent else replace(ref, agent=fmt))
    return refs


def run_discover_sessions(
    registry: AdapterRegistry,
    from_format: str | SessionStore | SimpleSessionStore | None = None,
    *,
    location: PathLike | None = None,
    roots: Sequence[PathLike] | None = None,
    limit: int | None = None,
) -> list[SessionRef]:
    """Discover sessions sorted newest-first across registered or provided session stores."""
    if location is not None and roots is not None:
        raise ValueError("Pass either location= or roots=, not both.")
    explicit_locs: list[PathLike | None] = (
        [location] if location is not None else (list(roots) if roots is not None else [None])
    )
    has_explicit = location is not None or roots is not None

    results: list[SessionRef] = []
    if from_format is not None:
        store = (
            registry.get_session_store(from_format) if isinstance(from_format, str) else from_format
        )
        results.extend(_discover_from_store(store, explicit_locs))
    elif not has_explicit:
        seen_paths: set[str] = set()
        seen_formats: set[str] = set()
        for _, info, adapter in registry._all_loaded_adapters():
            if not isinstance(adapter, (SessionStore, SimpleSessionStore)):
                continue
            if info.format in seen_formats:
                continue
            seen_formats.add(info.format)
            for ref in _discover_from_store(adapter, [None]):
                if ref.path is not None:
                    rp = os.path.realpath(ref.path)
                    if rp in seen_paths:
                        continue
                    seen_paths.add(rp)
                results.append(ref)
    else:
        seen_paths = set()
        seen_formats = set()
        detected_cache: dict[str, str | None] = {}
        for _, info, adapter in registry._all_loaded_adapters():
            if not isinstance(adapter, (SessionStore, SimpleSessionStore)):
                continue
            if info.format in seen_formats:
                continue
            seen_formats.add(info.format)
            fmt = info.format
            for ref in _discover_from_store(adapter, explicit_locs):
                if ref.path is None:
                    results.append(ref)
                    continue
                rp = os.path.realpath(ref.path)
                if rp in seen_paths:
                    continue
                if rp not in detected_cache:
                    try:
                        detected_cache[rp] = registry.detect(ref.path)
                    except AmbiguousAdapterError:
                        detected_cache[rp] = None
                if detected_cache[rp] == fmt:
                    seen_paths.add(rp)
                    results.append(replace(ref, agent=fmt))

    results.sort(key=lambda r: (r.modified_at or 0.0, str(r.path or r.session_id)), reverse=True)
    if limit is not None and limit >= 0:
        return results[:limit]
    return results


__all__ = [
    "atomic_write_bytes",
    "run_convert_file",
    "run_convert_stream",
    "run_discover_sessions",
    "run_dump",
    "run_dump_bytes",
    "run_iter_events",
    "run_iter_events_bytes",
    "run_load",
    "run_load_bytes",
    "run_open_store",
]

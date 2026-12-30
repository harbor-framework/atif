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

"""Standalone ``atif`` command-line interface.

The ``convert`` command follows a uniform Unix filter contract: accept ``-`` for
stdin, write the output stream to stdout by default (or to ``-o FILE``, writing
deterministic gzip when ending in ``.gz``), and emit diagnostics/findings/errors
to stderr.

Exit codes:
    - ``0``: success (valid document, identical diff, or clean conversion/sync).
    - ``1``: runtime/data failure (validation findings, diff differences, corrupt or
      unrecognized input, conversion error findings, missing optional extra, write failure,
      or sync failure).
    - ``2``: CLI usage error or missing/unreadable input source.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import atif
from atif import adapters
from atif.adapters.engine import (
    _compress_file_to_gzip,
    _create_umask_temp_file,
    _is_gzip_path,
    atomic_write_bytes,
)
from atif.adapters.formats import (
    ATIF_V2_EVENTS_FORMAT,
    ATIF_V2_FORMAT,
    FormatSpec,
    parse_format_spec,
)
from atif.adapters.protocol import (
    adapter_default_locations,
    get_adapter_info,
)
from atif.errors import AtifError, MissingExtraError, UnsupportedFormatError
from atif.findings import Finding, Severity, has_errors

_ATIF_GZ_SUFFIXES = (".atif-e.jsonl.gz", ".atif.jsonl.gz", ".trajectory.json.gz")
_ATIF_SUFFIXES = (*_ATIF_GZ_SUFFIXES, ".atif-e.jsonl", ".atif.jsonl", ".trajectory.json")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class _CliUsageError(Exception):
    """Raised for invalid CLI arguments or missing/unreadable input sources (exit 2)."""


def _format_mtime(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_atif_stem(path: Path) -> str:
    name = path.name
    for suffix in _ATIF_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)] or "trajectory"
    return path.stem or "trajectory"


def _safe_session_filename(session_id: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", session_id.strip()).strip("._-")
    return cleaned or "session"


def _has_trailing_sep(raw: str) -> bool:
    return raw.endswith(("/", os.sep)) or (bool(os.altsep) and raw.endswith(os.altsep))


def _read_stdin_bytes() -> bytes:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return bytes(buf.read())
    return sys.stdin.read().encode("utf-8")


def _write_stdout_bytes(data: bytes) -> None:
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(data)
        buf.flush()
    else:
        sys.stdout.write(data.decode("utf-8"))
        sys.stdout.flush()


def _require_input_file(raw: str, *, dir_hint: str = "") -> Path:
    path = Path(raw).expanduser()
    if not path.exists():
        raise _CliUsageError(f"input file does not exist: {path}")
    if path.is_dir():
        suffix = f"; {dir_hint}" if dir_hint else ""
        raise _CliUsageError(f"input path is a directory: {path}{suffix}")
    return path


def _require_output_file(raw: str | None, *, flag: str = "-o") -> Path | None:
    if raw is None:
        return None
    if not raw.strip():
        raise _CliUsageError(f"{flag} must not be empty")
    path = Path(raw).expanduser()
    if _has_trailing_sep(raw) or path.is_dir():
        raise _CliUsageError(f"{flag} path must be a file, not a directory: {path}")
    return path


def _check_not_same_file(dest: Path, src: Path | None) -> None:
    if src is not None and dest.resolve() == src.resolve():
        raise _CliUsageError(f"refusing to overwrite input file {src}; choose a different path")


def _check_ref_sources(ref: adapters.SessionRef, *dests: Path | None) -> None:
    for dest in dests:
        if dest is not None:
            for src in ref.source_files():
                _check_not_same_file(dest, src)


def _write_document(doc: Any, dest: Path | None) -> None:
    if dest is None:
        _write_stdout_bytes(atif.dumps(doc))
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.dump(doc, dest)


def _print_findings_stderr(findings: Sequence[Finding]) -> None:
    for f in findings:
        loc = f" (line {f.line})" if f.line is not None else ""
        print(f"{f.severity.value.lower()} [{f.rule_id}]{loc}: {f.message}", file=sys.stderr)


def _parse_cli_format(raw: str, *, flag: str) -> FormatSpec:
    try:
        return parse_format_spec(raw, canonicalize_atif=True)
    except (ValueError, UnsupportedFormatError) as exc:
        raise _CliUsageError(f"invalid {flag} value {raw!r}: {exc}") from exc


def _require_known_adapter_format(raw: str) -> str:
    spec = _parse_cli_format(raw, flag="--from")
    if spec.is_atif:
        raise _CliUsageError(f"expected a harness adapter name, got ATIF format {raw!r}")
    try:
        adapters.get_adapter(raw)
    except UnsupportedFormatError as exc:
        raise _CliUsageError(str(exc)) from exc
    return spec.format


def _cmd_agents(args: argparse.Namespace) -> int:
    if args.name:
        try:
            adapter = adapters.get_adapter(args.name)
        except (ValueError, UnsupportedFormatError) as exc:
            raise _CliUsageError(str(exc)) from exc
        info = get_adapter_info(adapter)
        locations = adapter_default_locations(adapter)
        existing = [str(p) for p in adapters.existing_locations(adapter)] if locations else []
        payload = {
            "format": info.format,
            "name": info.format,
            "label": info.label,
            "version": info.version,
            "source": info.source,
            "description": info.description,
            "capabilities": list(info.capabilities),
            "supported_versions": info.supported_versions,
            "export_versions": list(info.export_versions),
            "emits_format": info.emits_format,
            "log_roots": list(locations),
            "existing_roots": existing,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        caps = ", ".join(info.capabilities) or "none"
        print(f"{info.format} ({info.label}) v{info.version} [{info.source}] ({caps})")
        if info.description:
            print(f"  {info.description}")
        if info.supported_versions:
            print(f"  import versions: {info.supported_versions}")
        if info.export_versions:
            print(f"  export versions: {', '.join(info.export_versions)}")
        if locations:
            print(f"  log roots: {', '.join(locations)}")
            print(f"  detected:  {', '.join(existing) if existing else 'none'}")
        return 0

    registered = adapters.list_adapters()
    if args.json:
        builtin_only = adapters.AdapterRegistry(include_builtins=True, include_entry_points=False)
        rows: list[dict[str, Any]] = []
        for a in registered:
            store = builtin_only.find_session_store(a.format) if a.source == "builtin" else None
            locs = list(adapter_default_locations(store)) if store is not None else []
            rows.append(
                {
                    "format": a.format,
                    "name": a.format,
                    "label": a.label,
                    "version": a.version,
                    "source": a.source,
                    "loaded": a.loaded,
                    "capabilities": list(a.capabilities) if a.loaded else None,
                    "supported_versions": a.supported_versions,
                    "export_versions": list(a.export_versions),
                    "log_roots": locs,
                }
            )
        print(json.dumps(rows, indent=2))
        return 0
    for a in registered:
        caps = ",".join(a.capabilities) if a.loaded and a.capabilities else "unloaded plugin"
        print(f"{a.format:14s}  {a.label:14s}  v{a.version}  ({a.source}; {caps})")
    return 0


def _cmd_sessions(args: argparse.Namespace) -> int:
    if args.limit < 0:
        raise _CliUsageError("--limit must be >= 0")
    if args.from_format and args.agent:
        raise _CliUsageError("pass either --from FORMAT or positional AGENT, not both")
    raw_fmt = args.from_format or args.agent
    fmt = _require_known_adapter_format(raw_fmt) if raw_fmt else None
    if fmt is not None and adapters.find_session_store(fmt) is None:
        if args.json:
            print("[]")
        else:
            print("No local sessions found.")
        return 0
    sessions = adapters.discover_sessions(fmt, limit=args.limit)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "agent": s.agent,
                        "session_id": s.session_id,
                        "path": str(s.path) if s.path is not None else None,
                        "modified": (
                            _format_mtime(s.modified_at) if s.modified_at is not None else None
                        ),
                        "size": s.size,
                    }
                    for s in sessions
                ],
                indent=2,
            )
        )
        return 0
    if not sessions:
        print("No local sessions found.")
        return 0
    for s in sessions:
        mod = _format_mtime(s.modified_at) if s.modified_at is not None else "-"
        size = s.size if s.size is not None else 0
        loc = str(s.path) if s.path is not None else "-"
        print(f"{mod}  {s.agent:12s}  {s.session_id}  {size:9d}B  {loc}")
    return 0


def _convert_with_events_sidecar(
    source_bytes: bytes | None,
    source_path: Path | None,
    *,
    from_format: str,
    out_file: Path | None,
    events_out: Path,
    options: adapters.ConvertOptions,
    self_contained: bool,
) -> adapters.ConvertResult:
    """Run the importer once into ATIF-E events, consolidate to ATIF v2.0, and write atomically."""
    if source_path is not None:
        events_out.parent.mkdir(parents=True, exist_ok=True)
        tmp_ev = _create_umask_temp_file(events_out.parent)
        try:
            ev_res = adapters.convert(
                source_path,
                tmp_ev,
                from_format=from_format,
                to_format=ATIF_V2_EVENTS_FORMAT,
                options=options,
            )
            if out_file is not None:
                cons_res = adapters.convert(
                    tmp_ev,
                    out_file,
                    from_format=ATIF_V2_EVENTS_FORMAT,
                    to_format=ATIF_V2_FORMAT,
                    options=options,
                    self_contained=self_contained,
                )
            else:
                traj_buf = io.BytesIO()
                with tmp_ev.open("rb") as ev_fh:
                    cons_res = adapters.convert_stream(
                        ev_fh,
                        traj_buf,
                        from_format=ATIF_V2_EVENTS_FORMAT,
                        to_format=ATIF_V2_FORMAT,
                        options=options,
                        self_contained=self_contained,
                    )
                _write_stdout_bytes(traj_buf.getvalue())
            if _is_gzip_path(events_out):
                tmp_ev_gz = _create_umask_temp_file(events_out.parent)
                try:
                    _compress_file_to_gzip(tmp_ev, tmp_ev_gz)
                    os.replace(tmp_ev_gz, events_out)
                except BaseException:
                    with suppress(OSError):
                        tmp_ev_gz.unlink(missing_ok=True)
                    raise
                with suppress(OSError):
                    tmp_ev.unlink(missing_ok=True)
            else:
                os.replace(tmp_ev, events_out)
        except BaseException:
            with suppress(OSError):
                tmp_ev.unlink(missing_ok=True)
            raise
        return adapters.ConvertResult(
            records_written=cons_res.records_written,
            findings=ev_res.findings + cons_res.findings,
            from_format=ev_res.from_format,
            to_format=ATIF_V2_FORMAT,
            adapter_ids=ev_res.adapter_ids + cons_res.adapter_ids,
        )

    assert source_bytes is not None
    ev_buf = io.BytesIO()
    ev_res = adapters.convert_stream(
        io.BytesIO(source_bytes),
        ev_buf,
        from_format=from_format,
        to_format=ATIF_V2_EVENTS_FORMAT,
        options=options,
    )
    ev_bytes = ev_buf.getvalue()
    traj_buf = io.BytesIO()
    cons_res = adapters.convert_stream(
        io.BytesIO(ev_bytes),
        traj_buf,
        from_format=ATIF_V2_EVENTS_FORMAT,
        to_format=ATIF_V2_FORMAT,
        options=options,
        self_contained=self_contained,
    )
    # Write both files only after consolidation succeeds (no partial sidecar on error).
    if out_file is not None:
        atomic_write_bytes(out_file, traj_buf.getvalue(), compress_gzip=_is_gzip_path(out_file))
    else:
        _write_stdout_bytes(traj_buf.getvalue())
    atomic_write_bytes(events_out, ev_bytes, compress_gzip=_is_gzip_path(events_out))
    return adapters.ConvertResult(
        records_written=cons_res.records_written,
        findings=ev_res.findings + cons_res.findings,
        from_format=ev_res.from_format,
        to_format=ATIF_V2_FORMAT,
        adapter_ids=ev_res.adapter_ids + cons_res.adapter_ids,
    )


def _cmd_convert(args: argparse.Namespace) -> int:
    modes = sum(bool(x) for x in (args.input is not None, args.latest, args.session is not None))
    if modes == 0:
        raise _CliUsageError("provide a file path (or '-'), --latest, or --session ID")
    if modes > 1:
        raise _CliUsageError("pass only one of a file path/'-', --latest, or --session ID")

    to_spec = _parse_cli_format(args.to_format, flag="--to")
    if args.events_out is not None and not to_spec.is_atif_v2_trajectories:
        raise _CliUsageError(f"--events-out is only valid with --to {ATIF_V2_FORMAT}")

    from_spec = _parse_cli_format(args.from_format, flag="--from") if args.from_format else None
    if from_spec is not None and not from_spec.is_atif:
        # Validate unknown harness eagerly as exit code 2.
        try:
            adapters.get_adapter(args.from_format)
        except UnsupportedFormatError as exc:
            raise _CliUsageError(str(exc)) from exc
    if not to_spec.is_atif:
        try:
            adapters.get_exporter(args.to_format)
        except UnsupportedFormatError as exc:
            raise _CliUsageError(str(exc)) from exc

    out_file = _require_output_file(args.output, flag="-o")
    events_out = _require_output_file(args.events_out, flag="--events-out")
    if (
        out_file is not None
        and events_out is not None
        and out_file.resolve() == events_out.resolve()
    ):
        raise _CliUsageError("-o and --events-out must point to different files")

    opts = adapters.ConvertOptions(
        model=args.model or None,
        agent_version=args.agent_version or None,
    )

    # Mode 1: --session ID
    if args.session is not None:
        if from_spec is None or from_spec.is_atif:
            raise _CliUsageError("--session requires --from FORMAT (a harness with a SessionStore)")
        store = adapters.find_session_store(from_spec.format)
        if store is None:
            raise _CliUsageError(f"adapter {from_spec.format!r} does not provide a session store")
        with adapters.open_store(store) as opened:
            refs = opened.discover()
            ref = next((r for r in refs if r.session_id == args.session), None)
            if ref is None:
                raise _CliUsageError(
                    f"session {args.session!r} not found for adapter {from_spec.format!r}"
                )
            _check_ref_sources(ref, out_file, events_out)
            if to_spec.is_atif_v1:
                v1_findings: list[Finding] = []
                if ref.path is not None:
                    doc = adapters.load(
                        ref.path,
                        from_format=args.from_format,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=v1_findings.append,
                    )
                else:
                    doc = opened.load(
                        ref,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=v1_findings.append,
                    )
                return _downgrade_and_write_v1(
                    doc, out_file=out_file, src=ref.path, findings=v1_findings
                )
            if events_out is not None and ref.path is not None:
                result = _convert_with_events_sidecar(
                    None,
                    ref.path,
                    from_format=args.from_format,
                    out_file=out_file,
                    events_out=events_out,
                    options=opts,
                    self_contained=args.self_contained,
                )
            elif out_file is not None:
                result = opened.convert(
                    ref,
                    out_file,
                    from_format=args.from_format,
                    to_format=args.to_format,
                    options=opts,
                    self_contained=args.self_contained,
                )
                if events_out is not None:
                    opened.convert(
                        ref,
                        events_out,
                        from_format=args.from_format,
                        to_format=ATIF_V2_EVENTS_FORMAT,
                        options=opts,
                    )
            else:
                out_buf = io.BytesIO()
                if ref.path is not None:
                    with ref.path.open("rb") as in_fh:
                        result = adapters.convert_stream(
                            in_fh,
                            out_buf,
                            from_format=args.from_format,
                            to_format=args.to_format,
                            options=opts,
                            self_contained=args.self_contained,
                        )
                elif to_spec.is_atif_v2_events:
                    events = opened.iter_events(ref, options=opts)
                    result = adapters.write_event_stream(
                        out_buf,
                        events,
                        options=opts,
                        meta_extensions=adapters.adapter_meta_extensions(store),
                    )
                else:
                    findings: list[Finding] = []
                    doc = opened.load(
                        ref,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=findings.append,
                    )
                    raw_out = adapters.dump_bytes(
                        doc, to_format=args.to_format, options=opts, on_finding=findings.append
                    )
                    out_buf.write(raw_out)
                    result = adapters.ConvertResult(
                        findings=tuple(findings),
                        from_format=from_spec.format,
                        to_format=str(to_spec),
                    )
                if events_out is not None:
                    opened.convert(
                        ref,
                        events_out,
                        from_format=args.from_format,
                        to_format=ATIF_V2_EVENTS_FORMAT,
                        options=opts,
                    )
                _write_stdout_bytes(out_buf.getvalue())
        _print_findings_stderr(result.findings)
        return 1 if result.has_errors else 0

    # Mode 2: --latest
    if args.latest:
        if from_spec is not None:
            if from_spec.is_atif:
                raise _CliUsageError("--latest requires a harness adapter with a SessionStore")
            if adapters.find_session_store(from_spec.format) is None:
                raise _CliUsageError(
                    f"adapter {from_spec.format!r} does not provide a session store"
                )
        found = adapters.discover_sessions(from_spec.format if from_spec else None, limit=1)
        if not found:
            raise _CliUsageError("no matching local session found")
        ref = found[0]
        resolved_fmt = args.from_format or ref.agent
        if args.from_format is None:
            print(f"detected adapter: {ref.agent} ({ref.session_id})", file=sys.stderr)
        _check_ref_sources(ref, out_file, events_out)
        with adapters.open_store(ref.agent) as opened:
            if to_spec.is_atif_v1:
                v1_findings = []
                if ref.path is not None:
                    doc = adapters.load(
                        ref.path,
                        from_format=resolved_fmt,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=v1_findings.append,
                    )
                else:
                    doc = opened.load(
                        ref,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=v1_findings.append,
                    )
                return _downgrade_and_write_v1(
                    doc, out_file=out_file, src=ref.path, findings=v1_findings
                )
            if events_out is not None and ref.path is not None:
                result = _convert_with_events_sidecar(
                    None,
                    ref.path,
                    from_format=resolved_fmt,
                    out_file=out_file,
                    events_out=events_out,
                    options=opts,
                    self_contained=args.self_contained,
                )
            elif out_file is not None:
                result = opened.convert(
                    ref,
                    out_file,
                    from_format=resolved_fmt,
                    to_format=args.to_format,
                    options=opts,
                    self_contained=args.self_contained,
                )
                if events_out is not None:
                    opened.convert(
                        ref,
                        events_out,
                        from_format=resolved_fmt,
                        to_format=ATIF_V2_EVENTS_FORMAT,
                        options=opts,
                    )
            else:
                out_buf = io.BytesIO()
                if ref.path is not None:
                    with ref.path.open("rb") as in_fh:
                        result = adapters.convert_stream(
                            in_fh,
                            out_buf,
                            from_format=resolved_fmt,
                            to_format=args.to_format,
                            options=opts,
                            self_contained=args.self_contained,
                        )
                elif to_spec.is_atif_v2_events:
                    events = opened.iter_events(ref, options=opts)
                    result = adapters.write_event_stream(
                        out_buf,
                        events,
                        options=opts,
                        meta_extensions=adapters.adapter_meta_extensions(ref.agent),
                    )
                else:
                    findings = []
                    doc = opened.load(
                        ref,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=findings.append,
                    )
                    raw_out = adapters.dump_bytes(
                        doc, to_format=args.to_format, options=opts, on_finding=findings.append
                    )
                    out_buf.write(raw_out)
                    result = adapters.ConvertResult(
                        findings=tuple(findings),
                        from_format=ref.agent,
                        to_format=str(to_spec),
                    )
                if events_out is not None:
                    opened.convert(
                        ref,
                        events_out,
                        from_format=resolved_fmt,
                        to_format=ATIF_V2_EVENTS_FORMAT,
                        options=opts,
                    )
                _write_stdout_bytes(out_buf.getvalue())
        _print_findings_stderr(result.findings)
        return 1 if result.has_errors else 0

    # Mode 3: stdin ('-')
    if args.input == "-":
        raw = _read_stdin_bytes()
        resolved_from: str | None = args.from_format
        if resolved_from is None:
            detected = adapters.detect_source_bytes(raw)
            if detected is None:
                raise UnsupportedFormatError(
                    "Could not auto-detect format from stdin; pass --from FORMAT."
                )
            resolved_from = str(detected)
            print(f"detected format: {resolved_from} (<stdin>)", file=sys.stderr)
        if to_spec.is_atif_v1:
            v1_findings = []
            doc = adapters.load_bytes(
                raw,
                from_format=resolved_from,
                options=opts,
                self_contained=args.self_contained,
                on_finding=v1_findings.append,
            )
            return _downgrade_and_write_v1(doc, out_file=out_file, src=None, findings=v1_findings)
        if events_out is not None:
            result = _convert_with_events_sidecar(
                raw,
                None,
                from_format=resolved_from,
                out_file=out_file,
                events_out=events_out,
                options=opts,
                self_contained=args.self_contained,
            )
        else:
            out_buf = io.BytesIO()
            result = adapters.convert_stream(
                io.BytesIO(raw),
                out_buf,
                from_format=resolved_from,
                to_format=args.to_format,
                options=opts,
                self_contained=args.self_contained,
            )
            if out_file is not None:
                atomic_write_bytes(
                    out_file, out_buf.getvalue(), compress_gzip=_is_gzip_path(out_file)
                )
            else:
                _write_stdout_bytes(out_buf.getvalue())
        _print_findings_stderr(result.findings)
        return 1 if result.has_errors else 0

    # Mode 4: file path
    src_path = _require_input_file(
        args.input,
        dir_hint="use 'atif sync --from FORMAT --in DIR --out OUT' for directories",
    )
    if out_file is not None:
        _check_not_same_file(out_file, src_path)
    if events_out is not None:
        _check_not_same_file(events_out, src_path)

    # Verify input is readable eagerly so input read OSError maps to exit 2, while
    # output write OSError maps to exit 1.
    try:
        with src_path.open("rb") as _probe_fh:
            _probe_fh.read(1)
    except OSError as exc:
        raise _CliUsageError(f"cannot read {src_path}: {exc}") from exc

    resolved_from = args.from_format
    if resolved_from is None:
        try:
            detected = adapters.detect_source(src_path)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {src_path}: {exc}") from exc
        if detected is None:
            raise UnsupportedFormatError(
                f"Could not auto-detect format for {src_path}; pass --from FORMAT."
            )
        resolved_from = str(detected)
        print(f"detected format: {resolved_from} ({src_path.name})", file=sys.stderr)

    if (out_file is not None or events_out is not None) and not parse_format_spec(
        resolved_from, canonicalize_atif=True
    ).is_atif:
        with suppress(LookupError, UnsupportedFormatError):
            importer = adapters.get_importer(resolved_from)
            if callable(get_sources := getattr(importer, "source_files_for_path", None)):
                for backing in get_sources(src_path):
                    if out_file is not None:
                        _check_not_same_file(out_file, backing)
                    if events_out is not None:
                        _check_not_same_file(events_out, backing)

    if to_spec.is_atif_v1:
        v1_findings = []
        doc = adapters.load(
            src_path,
            from_format=resolved_from,
            options=opts,
            self_contained=args.self_contained,
            on_finding=v1_findings.append,
        )
        return _downgrade_and_write_v1(doc, out_file=out_file, src=src_path, findings=v1_findings)

    if events_out is not None:
        result = _convert_with_events_sidecar(
            None,
            src_path,
            from_format=resolved_from,
            out_file=out_file,
            events_out=events_out,
            options=opts,
            self_contained=args.self_contained,
        )
    elif out_file is not None:
        result = adapters.convert(
            src_path,
            out_file,
            from_format=resolved_from,
            to_format=args.to_format,
            options=opts,
            self_contained=args.self_contained,
        )
    else:
        out_buf = io.BytesIO()
        with src_path.open("rb") as in_fh:
            result = adapters.convert_stream(
                in_fh,
                out_buf,
                from_format=resolved_from,
                to_format=args.to_format,
                options=opts,
                self_contained=args.self_contained,
            )
        _write_stdout_bytes(out_buf.getvalue())

    _print_findings_stderr(result.findings)
    return 1 if result.has_errors else 0


def _sync_suffix_for_target(target_spec: FormatSpec) -> str:
    if target_spec.is_atif_v2_events:
        return ".atif-e.jsonl"
    if target_spec.is_atif_v2_trajectories:
        return ".atif.jsonl"
    if target_spec.is_atif_v1:
        return ".trajectory.json"
    return f".{target_spec.format}.jsonl"


def _sync_dest_path(
    ref: adapters.SessionRef,
    *,
    out_dir: Path,
    in_dir: Path | None,
    suffix: str,
    used: set[Path],
) -> Path:
    if ref.path is not None and in_dir is not None:
        try:
            rel = ref.path.resolve().relative_to(in_dir.resolve())
            base_dir = out_dir / rel.parent
            stem = _strip_atif_stem(ref.path)
            cand = base_dir / f"{stem}{suffix}"
        except ValueError:
            base_dir = out_dir
            stem = _safe_session_filename(ref.session_id)
            cand = base_dir / f"{stem}{suffix}"
    else:
        base_dir = out_dir
        stem = _safe_session_filename(ref.session_id)
        cand = base_dir / f"{stem}{suffix}"

    idx = 2
    while cand.resolve() in used:
        cand = base_dir / f"{stem}-{idx}{suffix}"
        idx += 1
    used.add(cand.resolve())
    return cand


def _format_file_error(label: str, exc: BaseException) -> str:
    msg = str(exc)
    return msg if label in msg else f"{label}: {msg}"


def _cmd_sync(args: argparse.Namespace) -> int:
    fmt = _require_known_adapter_format(args.from_format)
    to_spec = _parse_cli_format(args.to_format, flag="--to")
    if args.events and not to_spec.is_atif_v2_trajectories:
        raise _CliUsageError(f"--events is only valid with --to {ATIF_V2_FORMAT}")
    if not to_spec.is_atif:
        try:
            adapters.get_exporter(args.to_format)
        except UnsupportedFormatError as exc:
            raise _CliUsageError(str(exc)) from exc
    if not args.out.strip():
        raise _CliUsageError("--out must not be empty")
    out_dir = Path(args.out).expanduser()
    if out_dir.exists() and not out_dir.is_dir():
        raise _CliUsageError(f"--out path must be a directory: {out_dir}")

    in_path: Path | None = None
    in_dir: Path | None = None
    if args.in_location is not None:
        in_path = Path(args.in_location).expanduser()
        if not in_path.exists():
            raise _CliUsageError(f"--in path does not exist: {in_path}")
        if in_path.is_dir():
            in_dir = in_path

    out_resolved = out_dir.resolve()
    excluded_out: Path | None = None
    if in_dir is not None:
        in_resolved = in_dir.resolve()
        if out_resolved != in_resolved and out_resolved.is_relative_to(in_resolved):
            excluded_out = out_resolved

    def _allowed(ref: adapters.SessionRef) -> bool:
        if excluded_out is None or ref.path is None:
            return True
        return not ref.path.resolve().is_relative_to(excluded_out)

    store = adapters.find_session_store(fmt)
    if store is not None:
        refs = [r for r in adapters.discover_sessions(fmt, location=in_path) if _allowed(r)]
    else:
        if in_dir is None:
            raise _CliUsageError(
                f"adapter {fmt!r} has no default session store; pass --in DIR or use 'atif convert'"
            )
        refs = [
            r
            for r in adapters.walk_session_files(in_dir, fmt, suffixes=(".jsonl", ".json"))
            if _allowed(r)
        ]

    if not refs:
        print(f"No matching {fmt} sessions found.", file=sys.stderr)
        return 1

    opts = adapters.ConvertOptions(
        model=args.model or None,
        agent_version=args.agent_version or None,
    )
    primary_suffix = _sync_suffix_for_target(to_spec)
    used_paths: set[Path] = set()
    converted = 0
    skipped = 0
    failed = 0

    def _convert_one(ref: adapters.SessionRef, dest: Path, ev_out: Path | None) -> None:
        nonlocal converted, failed
        for src in ref.source_files():
            for target in (dest, ev_out):
                if target is not None and target.resolve() == src.resolve():
                    raise ValueError(f"refusing to overwrite input file {src}")

        if to_spec.is_atif_v1:
            v1_findings: list[Finding] = []
            if store is not None and ref.path is None:
                with adapters.open_store(store, location=in_path) as opened:
                    doc = opened.load(
                        ref,
                        options=opts,
                        self_contained=args.self_contained,
                        on_finding=v1_findings.append,
                    )
            else:
                assert ref.path is not None
                doc = adapters.load(
                    ref.path,
                    from_format=args.from_format,
                    options=opts,
                    self_contained=args.self_contained,
                    on_finding=v1_findings.append,
                )
            v1_list = atif.downgrade_to_v1(doc, on_finding=v1_findings.append)
            if not v1_list:
                raise ValueError("No trajectories found to downgrade to ATIF v1.")
            _write_v1_list(v1_list, out_file=dest, src=ref.path)
            _print_findings_stderr(v1_findings)
            if has_errors(v1_findings):
                failed += 1
            else:
                converted += 1
            return

        if store is not None and ref.path is None:
            with adapters.open_store(store, location=in_path) as opened:
                if ev_out is not None:
                    opened.convert(ref, ev_out, to_format=ATIF_V2_EVENTS_FORMAT, options=opts)
                res = opened.convert(
                    ref,
                    dest,
                    to_format=args.to_format,
                    options=opts,
                    self_contained=args.self_contained,
                )
        else:
            assert ref.path is not None
            if ev_out is not None:
                adapters.convert(
                    ref.path,
                    ev_out,
                    from_format=args.from_format,
                    to_format=ATIF_V2_EVENTS_FORMAT,
                    options=opts,
                )
            res = adapters.convert(
                ref.path,
                dest,
                from_format=args.from_format,
                to_format=args.to_format,
                options=opts,
                self_contained=args.self_contained,
            )
        _print_findings_stderr(res.findings)
        if res.has_errors:
            failed += 1
        else:
            converted += 1

    for ref in refs:
        label = str(ref.path) if ref.path is not None else ref.session_id
        dest = _sync_dest_path(
            ref, out_dir=out_dir, in_dir=in_dir, suffix=primary_suffix, used=used_paths
        )
        ev_out = (
            dest.with_name(f"{_strip_atif_stem(dest)}.atif-e.jsonl")
            if args.events and to_spec.is_atif_v2_trajectories
            else None
        )
        try:
            _convert_one(ref, dest, ev_out)
        except MissingExtraError:
            raise
        except UnsupportedFormatError:
            skipped += 1
        except (AtifError, ValueError, OSError) as exc:
            print(f"error: {_format_file_error(label, exc)}", file=sys.stderr)
            failed += 1

    if skipped:
        print(f"note: skipped {skipped} empty or unrecognized session(s).", file=sys.stderr)
    print(f"synced {converted} session(s) to {out_dir}", file=sys.stderr)
    if failed:
        print(f"error: {failed} session(s) failed to sync.", file=sys.stderr)
        return 1
    return 0 if converted > 0 else 1


def _write_v1_list(v1_list: Sequence[Any], *, out_file: Path | None, src: Path | None) -> None:
    if len(v1_list) == 1:
        if out_file is not None:
            _check_not_same_file(out_file, src)
        _write_document(v1_list[0], out_file)
        return
    if out_file is None:
        raise ValueError(
            f"input contains {len(v1_list)} trajectories; pass -o FILE to write numbered v1 files"
        )
    raw_name = out_file.name
    lower_name = raw_name.lower()
    if lower_name.endswith(".trajectory.json.gz"):
        multi_stem = raw_name[: -len(".trajectory.json.gz")] or "trajectory"
        multi_suffix = raw_name[-len(".trajectory.json.gz") :]
    elif lower_name.endswith(".trajectory.json"):
        multi_stem = raw_name[: -len(".trajectory.json")] or "trajectory"
        multi_suffix = raw_name[-len(".trajectory.json") :]
    elif lower_name.endswith(".json.gz"):
        multi_stem = raw_name[: -len(".json.gz")] or "trajectory"
        gz_ext = raw_name[-len(".json.gz") :]
        multi_suffix = gz_ext if multi_stem == "trajectory" else f".trajectory{gz_ext}"
    elif lower_name == "trajectory.json":
        multi_stem = raw_name[: -len(".json")]
        multi_suffix = raw_name[-len(".json") :]
    elif lower_name.endswith(".gz"):
        multi_stem = raw_name[: -len(".gz")] or "trajectory"
        multi_suffix = f".trajectory.json{raw_name[-len('.gz') :]}"
    else:
        multi_stem = out_file.stem or "trajectory"
        multi_suffix = ".trajectory.json"
    dests = [
        out_file.parent / f"{multi_stem}.{idx}{multi_suffix}" for idx in range(1, len(v1_list) + 1)
    ]
    for dest in dests:
        _check_not_same_file(dest, src)
    for dest, item in zip(dests, v1_list, strict=True):
        _write_document(item, dest)


def _downgrade_and_write_v1(
    doc: Any,
    *,
    out_file: Path | None,
    src: Path | None,
    findings: list[Finding],
) -> int:
    v1_list = atif.downgrade_to_v1(doc, on_finding=findings.append)
    if not v1_list:
        raise ValueError("No trajectories found to downgrade to ATIF v1.")
    _write_v1_list(v1_list, out_file=out_file, src=src)
    _print_findings_stderr(findings)
    return 1 if has_errors(findings) else 0


def _walk_atif_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not (cur / d).is_symlink())
        for fn in sorted(filenames):
            if not fn.endswith(_ATIF_SUFFIXES) and fn != "trajectory.json":
                continue
            fp = cur / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                found.append(fp)
    return found


def _expand_validate_targets(raw_inputs: Iterable[str]) -> list[tuple[str, Path | None]]:
    targets: list[tuple[str, Path | None]] = []
    saw_stdin = False
    for raw in raw_inputs:
        if raw == "-":
            if saw_stdin:
                raise _CliUsageError("'-' (stdin) may only be specified once")
            saw_stdin = True
            targets.append(("<stdin>", None))
            continue
        p = Path(raw).expanduser()
        if not p.exists():
            raise _CliUsageError(f"input path does not exist: {p}")
        if p.is_dir():
            files = _walk_atif_files(p)
            if not files:
                raise _CliUsageError(f"no ATIF files found in directory: {p}")
            for fp in files:
                targets.append((str(fp), fp))
        else:
            targets.append((str(p), p))
    return targets


def _cmd_validate(args: argparse.Namespace) -> int:
    targets = _expand_validate_targets(args.inputs)
    failed = False
    file_results: list[dict[str, Any]] = []

    for label, path in targets:
        findings: list[Finding]
        if path is None:
            findings = atif.validate_bytes(_read_stdin_bytes())
        else:
            try:
                findings = atif.validate(path)
            except OSError as exc:
                raise _CliUsageError(f"cannot read {path}: {exc}") from exc
        file_results.append({"path": label, "findings": [f.to_dict() for f in findings]})
        if not args.json:
            if not findings:
                print(f"OK: {label}")
            else:
                for f in findings:
                    loc = f":{f.line}" if f.line is not None else ""
                    print(f"{f.severity.value} [{f.rule_id}] {label}{loc}: {f.message}")
        if has_errors(findings) or (
            args.strict and any(f.severity == Severity.WARNING for f in findings)
        ):
            failed = True

    if args.json:
        print(json.dumps({"files": file_results}, indent=2))
    return 1 if failed else 0


def _summarize_entry(entry: Any) -> dict[str, Any]:
    t = entry.trajectory
    agent_name = t.agent.name if t.agent else None
    model_name = t.agent.model.name if (t.agent and t.agent.model) else None
    fm = t.final_metrics
    return {
        "trajectory_id": entry.trajectory_id,
        "status": t.status,
        "agent": agent_name,
        "model": model_name,
        "steps": len(entry.steps),
        "actions": sum(len(s.actions) for s in entry.steps),
        "input_tokens": fm.total_input_tokens if fm else None,
        "output_tokens": fm.total_output_tokens if fm else None,
        "cost_usd": fm.total_cost_usd if fm else None,
    }


def _cmd_inspect(args: argparse.Namespace) -> int:
    if args.input == "-":
        doc = atif.load_trajectories(io.BytesIO(_read_stdin_bytes()))
        label = "<stdin>"
    else:
        src = _require_input_file(args.input)
        try:
            doc = atif.load_trajectories(src)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {src}: {exc}") from exc
        label = str(src)
    summary = {
        "path": label,
        "schema_version": doc.meta.schema_version,
        "trajectories": [_summarize_entry(entry) for entry in doc.trajectories],
    }
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"{summary['path']} ({summary['schema_version']}, {len(summary['trajectories'])} traj)")
    for t in summary["trajectories"]:
        tok = ""
        if t["input_tokens"] is not None or t["output_tokens"] is not None:
            tok = f"  tokens={t['input_tokens'] or 0}/{t['output_tokens'] or 0}"
        print(
            f"  {t['trajectory_id']}: agent={t['agent'] or '-'} model={t['model'] or '-'} "
            f"status={t['status'] or '-'} steps={t['steps']} actions={t['actions']}{tok}"
        )
    return 0


def _diff_step_details(left_entry: Any, right_entry: Any) -> dict[str, Any]:
    left_steps = {s.step_id: s.model_dump(mode="json", exclude_none=True) for s in left_entry.steps}
    right_steps = {
        s.step_id: s.model_dump(mode="json", exclude_none=True) for s in right_entry.steps
    }
    added_steps = sorted(set(right_steps) - set(left_steps))
    removed_steps = sorted(set(left_steps) - set(right_steps))
    changed_steps: list[dict[str, Any]] = []
    for sid in sorted(set(left_steps) & set(right_steps)):
        if left_steps[sid] != right_steps[sid]:
            keys = sorted(
                k
                for k in (set(left_steps[sid]) | set(right_steps[sid]))
                if left_steps[sid].get(k) != right_steps[sid].get(k)
            )
            changed_steps.append({"step_id": sid, "fields": keys})
    out: dict[str, Any] = {}
    if changed_steps:
        out["changed_steps"] = changed_steps
    if added_steps:
        out["added_steps"] = added_steps
    if removed_steps:
        out["removed_steps"] = removed_steps
    return out


def _cmd_diff(args: argparse.Namespace) -> int:
    left = _require_input_file(args.left)
    right = _require_input_file(args.right)
    try:
        left_doc = atif.load_trajectories(left)
        right_doc = atif.load_trajectories(right)
    except OSError as exc:
        raise _CliUsageError(f"cannot read input file: {exc}") from exc
    left_map = {e.trajectory_id: e for e in left_doc.trajectories}
    right_map = {e.trajectory_id: e for e in right_doc.trajectories}
    changes: list[dict[str, Any]] = []
    for tid in sorted(set(left_map) | set(right_map)):
        a = left_map.get(tid)
        b = right_map.get(tid)
        if a is None:
            changes.append({"trajectory_id": tid, "change": "added", "right": _summarize_entry(b)})
        elif b is None:
            changes.append({"trajectory_id": tid, "change": "removed", "left": _summarize_entry(a)})
        else:
            sa = _summarize_entry(a)
            sb = _summarize_entry(b)
            field_diffs = {
                k: {"left": sa[k], "right": sb[k]}
                for k in sa
                if k != "trajectory_id" and sa[k] != sb[k]
            }
            step_diffs = _diff_step_details(a, b)
            if field_diffs or step_diffs:
                rec: dict[str, Any] = {"trajectory_id": tid, "change": "modified"}
                if field_diffs:
                    rec["fields"] = field_diffs
                rec.update(step_diffs)
                changes.append(rec)
    if args.json:
        print(json.dumps({"left": str(left), "right": str(right), "changes": changes}, indent=2))
        return 1 if changes else 0
    if not changes:
        print("No differences.")
        return 0
    for ch in changes:
        kind = ch["change"]
        tid = ch["trajectory_id"]
        if kind == "modified":
            parts: list[str] = []
            if "fields" in ch:
                parts.append(
                    ", ".join(f"{k}: {v['left']} -> {v['right']}" for k, v in ch["fields"].items())
                )
            if "changed_steps" in ch:
                step_parts = [
                    f"step {s['step_id']} ({', '.join(s['fields'])})" for s in ch["changed_steps"]
                ]
                parts.append("changed " + ", ".join(step_parts))
            if "added_steps" in ch:
                parts.append(f"added steps {ch['added_steps']}")
            if "removed_steps" in ch:
                parts.append(f"removed steps {ch['removed_steps']}")
            print(f"~ {tid}: {'; '.join(parts)}")
        else:
            print(f"{'+' if kind == 'added' else '-'} {tid}: {kind}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ``atif`` CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="atif",
        description=(
            "ATIF v2.0 trajectory CLI "
            "(convert, sync, migrate, consolidate, validate, inspect, diff, agents, sessions)."
        ),
        epilog=(
            "Exit codes: 0 = success; 1 = validation/diff/conversion findings, data error, "
            "missing extra, or write/sync failure; 2 = usage error or missing/unreadable input."
        ),
    )
    parser.add_argument("--version", action="version", version=f"atif {atif.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_agents = sub.add_parser(
        "agents",
        aliases=["adapters"],
        help="List supported harness adapters and their capabilities.",
    )
    p_agents.add_argument("name", nargs="?", help="Optional adapter format name for details.")
    p_agents.add_argument("--json", action="store_true", help="Output JSON.")
    p_agents.set_defaults(func=_cmd_agents)

    p_sess = sub.add_parser("sessions", help="List recent local native agent sessions.")
    p_sess.add_argument("agent", nargs="?", help="Optional harness format filter.")
    p_sess.add_argument("--from", dest="from_format", help="Optional harness format filter.")
    p_sess.add_argument("--limit", type=int, default=20, help="Maximum sessions to display.")
    p_sess.add_argument("--json", action="store_true", help="Output JSON.")
    p_sess.set_defaults(func=_cmd_sessions)

    p_conv = sub.add_parser(
        "convert",
        help="Convert one trajectory/session via ATIF v2.0 (writes stdout by default).",
    )
    p_conv.add_argument("input", nargs="?", help="Input file path, or '-' for stdin.")
    p_conv.add_argument(
        "--from",
        dest="from_format",
        help=(
            "Source format specifier (e.g. claude-code, codex@0.178.0, atif@2.0; "
            "auto-detected if omitted)."
        ),
    )
    p_conv.add_argument(
        "--to",
        dest="to_format",
        default=ATIF_V2_FORMAT,
        help=(
            f"Target format specifier (default: {ATIF_V2_FORMAT}; "
            f"use {ATIF_V2_EVENTS_FORMAT} for raw events or atif@1 for v1)."
        ),
    )
    p_conv.add_argument("--session", help="Session ID to read from --from's SessionStore.")
    p_conv.add_argument(
        "--latest", action="store_true", help="Convert the newest discovered local session."
    )
    p_conv.add_argument(
        "--events-out",
        help=f"Also write the raw ATIF v2.0 event stream to FILE (with --to {ATIF_V2_FORMAT}).",
    )
    p_conv.add_argument(
        "-o",
        "--output",
        help=(
            "Write output to FILE instead of stdout (writes gzip when ending in .gz; "
            "numbered files for multi-trajectory atif@1)."
        ),
    )
    p_conv.add_argument("--self-contained", action="store_true", help="Emit self-contained v2.")
    p_conv.add_argument("--model", default="", help="Fallback model name hint.")
    p_conv.add_argument("--agent-version", default="", help="Fallback agent version hint.")
    p_conv.set_defaults(func=_cmd_convert)

    p_sync = sub.add_parser(
        "sync",
        help="Sync all discovered sessions from a SessionStore into --out DIR.",
    )
    p_sync.add_argument(
        "--from",
        dest="from_format",
        required=True,
        help="Source harness format/store name (e.g. claude-code).",
    )
    p_sync.add_argument(
        "--to",
        dest="to_format",
        default=ATIF_V2_FORMAT,
        help=f"Target format specifier (default: {ATIF_V2_FORMAT}).",
    )
    p_sync.add_argument("--out", required=True, help="Output directory for converted files.")
    p_sync.add_argument(
        "--in",
        dest="in_location",
        help=(
            "Optional input directory or database path (defaults to the store's default locations)."
        ),
    )
    p_sync.add_argument(
        "--events",
        action="store_true",
        help=f"Also write sibling .atif-e.jsonl files (with --to {ATIF_V2_FORMAT}).",
    )
    p_sync.add_argument("--self-contained", action="store_true", help="Emit self-contained v2.")
    p_sync.add_argument("--model", default="", help="Fallback model name hint.")
    p_sync.add_argument("--agent-version", default="", help="Fallback agent version hint.")
    p_sync.set_defaults(func=_cmd_sync)

    p_val = sub.add_parser(
        "validate",
        help="Validate ATIF files, directories, or '-' stdin (exits 1 on findings).",
    )
    p_val.add_argument("inputs", nargs="+", help="ATIF file(s), directory(ies), or '-' for stdin.")
    p_val.add_argument(
        "--json", action="store_true", help='Output JSON envelope: {"files": [...]}.'
    )
    p_val.add_argument("--strict", action="store_true", help="Fail on warnings as well as errors.")
    p_val.set_defaults(func=_cmd_validate)

    p_insp = sub.add_parser("inspect", help="Print a summary of an ATIF file or '-' stdin.")
    p_insp.add_argument("input", help="Input ATIF file, or '-' for stdin.")
    p_insp.add_argument("--json", action="store_true", help="Output JSON.")
    p_insp.set_defaults(func=_cmd_inspect)

    p_diff = sub.add_parser("diff", help="Compare two ATIF files (exits 1 when differences exist).")
    p_diff.add_argument("left", help="Left ATIF file.")
    p_diff.add_argument("right", help="Right ATIF file.")
    p_diff.add_argument("--json", action="store_true", help="Output JSON.")
    p_diff.set_defaults(func=_cmd_diff)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``atif`` console script."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:
        return 0
    except _CliUsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except MissingExtraError as exc:
        if exc.extra == "pydantic":
            exc = MissingExtraError(
                package=exc.package,
                extra="cli",
                feature=exc.feature or "this CLI command",
            )
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (AtifError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


__all__ = ["build_parser", "main"]

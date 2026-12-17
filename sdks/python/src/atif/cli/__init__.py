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

"""Standalone ``atif`` command-line interface (issue #10 item #14).

Single-output commands (``convert``, ``migrate``, ``consolidate``) follow a uniform
Unix filter contract: accept ``-`` for stdin, write the output stream to stdout by
default (or to ``-o FILE``), and emit diagnostics/errors to stderr.

Exit codes:
    - ``0``: success (valid document, identical diff, or clean conversion/sync).
    - ``1``: runtime/data failure (validation findings, diff differences, corrupt or
      unrecognized input, missing optional extra, write failure, or sync failure).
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
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import atif
from atif import adapters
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


def _build_events_meta(extensions: Mapping[str, Mapping[str, Any]] | None) -> dict[str, Any]:
    meta_body: dict[str, Any] = {
        "schema_version": atif.SCHEMA_VERSION,
        "document_type": "events",
    }
    if extensions:
        meta_body["extensions"] = {k: dict(v) for k, v in extensions.items()}
    return {"type": "meta", "meta": meta_body}


def _events_to_bytes(
    events: Sequence[Mapping[str, Any]],
    *,
    extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> bytes:
    buf = io.BytesIO()
    atif.write_raw_records([_build_events_meta(extensions), *events], buf, atomic=False)
    return buf.getvalue()


def _write_events_file(
    events: Sequence[Mapping[str, Any]],
    dest: Path,
    *,
    extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.write_raw_records([_build_events_meta(extensions), *events], dest, atomic=True)


def _write_document(doc: Any, dest: Path | None) -> None:
    if dest is None:
        _write_stdout_bytes(atif.dumps(doc))
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.dump(doc, dest)


def _require_known_agent(raw: str) -> str:
    agent = adapters.normalize_agent_name(raw)
    if adapters.find_session_store(agent) is not None:
        return agent
    try:
        adapters.get_adapter(agent)
    except UnsupportedFormatError as exc:
        raise _CliUsageError(str(exc)) from exc
    return agent


def _agent_info_and_locations(
    name: str,
) -> tuple[adapters.AdapterInfo, tuple[str, ...], list[str]]:
    store = adapters.find_session_store(name)
    try:
        info = adapters.get_adapter(name).info
    except UnsupportedFormatError as exc:
        if store is None:
            raise _CliUsageError(str(exc)) from exc
        info = store.info
    locations = store.default_locations if store is not None else ()
    existing = [str(p) for p in adapters.existing_locations(store)] if store is not None else []
    return info, locations, existing


def _cmd_agents(args: argparse.Namespace) -> int:
    if args.name:
        info, locations, existing = _agent_info_and_locations(args.name)
        payload = {
            "name": info.name,
            "label": info.label,
            "version": info.version,
            "source": info.source,
            "description": info.description,
            "log_roots": list(locations),
            "existing_roots": existing,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"{info.name} ({info.label}) v{info.version} [{info.source}]")
        if info.description:
            print(f"  {info.description}")
        if locations:
            print(f"  log roots: {', '.join(locations)}")
            print(f"  detected:  {', '.join(existing) if existing else 'none'}")
        return 0

    by_name: dict[str, adapters.AdapterInfo] = {a.name: a for a in adapters.list_adapters()}
    for s in adapters.list_stores():
        by_name.setdefault(s.name, s)
    registered = [by_name[k] for k in sorted(by_name)]
    if args.json:
        rows: list[dict[str, Any]] = []
        for a in registered:
            store = adapters.find_session_store(a.name) if a.source == "builtin" else None
            rows.append(
                {
                    "name": a.name,
                    "label": a.label,
                    "version": a.version,
                    "source": a.source,
                    "log_roots": list(store.default_locations) if store is not None else [],
                }
            )
        print(json.dumps(rows, indent=2))
        return 0
    for a in registered:
        print(f"{a.name:14s}  {a.label:14s}  v{a.version}  ({a.source})")
    return 0


def _cmd_sessions(args: argparse.Namespace) -> int:
    if args.limit < 0:
        raise _CliUsageError("--limit must be >= 0")
    agent = _require_known_agent(args.agent) if args.agent else None
    if agent is not None and adapters.find_session_store(agent) is None:
        if args.json:
            print("[]")
        else:
            print("No local sessions found.")
        return 0
    sessions = adapters.discover_sessions(agent, limit=args.limit)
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


def _read_store_ref_events(
    store: adapters.SessionStore,
    ref: adapters.SessionRef,
    *,
    location: Path | None,
    options: adapters.ConvertOptions,
) -> list[dict[str, Any]]:
    if ref.path is not None:
        return list(adapters.iter_events(ref.path, agent=store.info.name, options=options))
    with store.open(location) as sess:
        events = list(sess.iter_events(ref, options=options))
    if (ref.size or 0) > 0 and not adapters.has_step_or_action_events(events):
        raise UnsupportedFormatError(
            f"Adapter {store.info.name!r} produced no step or action events for session "
            f"{ref.session_id!r}."
        )
    return events


def _emit_converted_session(
    events: Sequence[dict[str, Any]],
    *,
    agent: str,
    fmt: str,
    out_file: Path | None,
    events_out: Path | None,
    self_contained: bool,
) -> None:
    meta_ext = adapters.adapter_meta_extensions(agent)
    if fmt == "events":
        if out_file is None:
            _write_stdout_bytes(_events_to_bytes(events, extensions=meta_ext))
        else:
            _write_events_file(events, out_file, extensions=meta_ext)
        return
    doc = adapters.consolidate_events(
        events,
        bundle=True,
        self_contained=self_contained,
        meta_extensions=meta_ext,
    )
    if events_out is not None:
        _write_events_file(events, events_out, extensions=meta_ext)
    _write_document(doc, out_file)


def _cmd_convert(args: argparse.Namespace) -> int:
    modes = sum(bool(x) for x in (args.input is not None, args.latest, args.session is not None))
    if modes == 0:
        raise _CliUsageError("provide a file path (or '-'), --latest, or --session ID")
    if modes > 1:
        raise _CliUsageError("pass only one of a file path/'-', --latest, or --session ID")
    if args.events_out is not None and args.format != "trajectories":
        raise _CliUsageError("--events-out is only valid with --format trajectories")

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
    explicit_agent = _require_known_agent(args.agent) if args.agent else None
    src_path: Path | None = None

    if args.session is not None:
        if explicit_agent is None:
            raise _CliUsageError("--session requires --agent NAME")
        store = adapters.find_session_store(explicit_agent)
        if store is None:
            raise _CliUsageError(f"adapter {explicit_agent!r} does not provide a session store")
        with store.open(None) as sess:
            ref = next((r for r in sess.discover() if r.session_id == args.session), None)
        if ref is None:
            raise _CliUsageError(f"session {args.session!r} not found for agent {explicit_agent!r}")
        src_path = ref.path
        if out_file is not None:
            _check_not_same_file(out_file, src_path)
        if events_out is not None:
            _check_not_same_file(events_out, src_path)
        if ref.path is None and args.format == "trajectories" and events_out is None:
            doc = adapters.convert_session(
                explicit_agent, ref.session_id, options=opts, self_contained=args.self_contained
            )
            _write_document(doc, out_file)
            return 0
        resolved_agent = explicit_agent
        events = _read_store_ref_events(store, ref, location=None, options=opts)
    elif args.latest:
        if explicit_agent is not None and adapters.find_session_store(explicit_agent) is None:
            raise _CliUsageError(f"adapter {explicit_agent!r} does not provide a session store")
        found = adapters.discover_sessions(explicit_agent, limit=1)
        if not found:
            raise _CliUsageError("no matching local session found")
        ref = found[0]
        resolved_agent = explicit_agent or ref.agent
        if explicit_agent is None:
            print(f"detected adapter: {resolved_agent} ({ref.session_id})", file=sys.stderr)
        src_path = ref.path
        if out_file is not None:
            _check_not_same_file(out_file, src_path)
        if events_out is not None:
            _check_not_same_file(events_out, src_path)
        if ref.path is None and args.format == "trajectories" and events_out is None:
            doc = adapters.convert_session(
                resolved_agent, ref.session_id, options=opts, self_contained=args.self_contained
            )
            _write_document(doc, out_file)
            return 0
        store = adapters.get_session_store(resolved_agent)
        events = _read_store_ref_events(store, ref, location=None, options=opts)
    elif args.input == "-":
        raw = _read_stdin_bytes()
        resolved_agent = explicit_agent or adapters.detect_adapter_bytes(raw)
        if not resolved_agent:
            raise UnsupportedFormatError(
                "Could not auto-detect agent harness format from stdin; pass --agent NAME."
            )
        if explicit_agent is None:
            print(f"detected adapter: {resolved_agent} (<stdin>)", file=sys.stderr)
        events = list(adapters.iter_events_bytes(raw, agent=resolved_agent, options=opts))
    else:
        src_path = _require_input_file(
            args.input,
            dir_hint="use 'atif sync --agent NAME --in DIR --out OUT' for directories",
        )
        if out_file is not None:
            _check_not_same_file(out_file, src_path)
        if events_out is not None:
            _check_not_same_file(events_out, src_path)
        try:
            resolved_agent = explicit_agent or adapters.detect_adapter(src_path)
            if not resolved_agent:
                raise UnsupportedFormatError(
                    f"Could not auto-detect agent harness format for {src_path}; pass --agent NAME."
                )
            if explicit_agent is None:
                print(f"detected adapter: {resolved_agent} ({src_path.name})", file=sys.stderr)
            events = list(adapters.iter_events(src_path, agent=resolved_agent, options=opts))
        except OSError as exc:
            raise _CliUsageError(f"cannot read {src_path}: {exc}") from exc

    _emit_converted_session(
        events,
        agent=resolved_agent,
        fmt=args.format,
        out_file=out_file,
        events_out=events_out,
        self_contained=args.self_contained,
    )
    return 0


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
    agent = _require_known_agent(args.agent)
    if args.events and args.format != "trajectories":
        raise _CliUsageError("--events is only valid with --format trajectories")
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

    store = adapters.find_session_store(agent)
    if store is not None:
        refs = [r for r in adapters.discover_sessions(agent, location=in_path) if _allowed(r)]
    else:
        if in_dir is None:
            raise _CliUsageError(
                f"adapter {agent!r} has no default session store; "
                "pass --in DIR or use 'atif convert'"
            )
        refs = [
            r
            for r in adapters.walk_session_files(in_dir, agent, suffixes=(".jsonl", ".json"))
            if _allowed(r)
        ]

    if not refs:
        print(f"No matching {agent} sessions found.", file=sys.stderr)
        return 1

    opts = adapters.ConvertOptions(
        model=args.model or None,
        agent_version=args.agent_version or None,
    )
    primary_suffix = ".atif-e.jsonl" if args.format == "events" else ".atif.jsonl"
    used_paths: set[Path] = set()
    converted = 0
    skipped = 0
    failed = 0

    for ref in refs:
        label = str(ref.path) if ref.path is not None else ref.session_id
        dest = _sync_dest_path(
            ref, out_dir=out_dir, in_dir=in_dir, suffix=primary_suffix, used=used_paths
        )
        ev_out = (
            dest.with_name(f"{_strip_atif_stem(dest)}.atif-e.jsonl")
            if args.events and args.format == "trajectories"
            else None
        )
        try:
            if ref.path is not None and dest.resolve() == ref.path.resolve():
                raise ValueError(f"refusing to overwrite input file {ref.path}")
            if (
                ev_out is not None
                and ref.path is not None
                and ev_out.resolve() == ref.path.resolve()
            ):
                raise ValueError(f"refusing to overwrite input file {ref.path}")
            if store is not None:
                events = _read_store_ref_events(store, ref, location=in_path, options=opts)
            else:
                assert ref.path is not None
                events = list(adapters.iter_events(ref.path, agent=agent, options=opts))
            if not adapters.has_step_or_action_events(events):
                skipped += 1
                continue
            _emit_converted_session(
                events,
                agent=agent,
                fmt=args.format,
                out_file=dest,
                events_out=ev_out,
                self_contained=args.self_contained,
            )
            converted += 1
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
    if raw_name.endswith(".trajectory.json.gz"):
        multi_stem = raw_name[: -len(".trajectory.json.gz")] or "trajectory"
        multi_suffix = ".trajectory.json.gz"
    elif raw_name.endswith(".trajectory.json"):
        multi_stem = raw_name[: -len(".trajectory.json")] or "trajectory"
        multi_suffix = ".trajectory.json"
    elif raw_name.endswith(".json.gz"):
        multi_stem = raw_name[: -len(".json.gz")] or "trajectory"
        multi_suffix = ".json.gz" if multi_stem == "trajectory" else ".trajectory.json.gz"
    elif raw_name == "trajectory.json":
        multi_stem = "trajectory"
        multi_suffix = ".json"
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


def _cmd_migrate(args: argparse.Namespace) -> int:
    out_file = _require_output_file(args.output, flag="-o")
    src_path: Path | None = None
    if args.input == "-":
        raw = _read_stdin_bytes()
        detected = atif.detect_format(io.BytesIO(raw))
        source_for_load: Any = io.BytesIO(raw)
        label = "<stdin>"
    else:
        src_path = _require_input_file(args.input)
        try:
            detected = atif.detect_format(src_path)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {src_path}: {exc}") from exc
        source_for_load = src_path
        label = str(src_path)

    if detected.kind == "v2_events":
        raise UnsupportedFormatError(
            f"{label} is an ATIF v2 event stream (.atif-e.jsonl); run 'atif consolidate' first."
        )
    if args.to == "v2":
        try:
            if detected.kind == "v1_trajectory":
                loaded = atif.load(source_for_load)
                doc = atif.upgrade_v1(loaded)  # ty: ignore[invalid-argument-type]
            elif detected.kind == "v2_trajectories":
                doc = atif.load_trajectories(source_for_load)
            else:
                raise UnsupportedFormatError(f"Unsupported ATIF format {detected.kind} in {label}")
        except OSError as exc:
            raise _CliUsageError(f"cannot read {label}: {exc}") from exc
        if out_file is not None:
            _check_not_same_file(out_file, src_path)
        _write_document(doc, out_file)
        return 0

    if detected.kind == "v1_trajectory":
        try:
            loaded = atif.load(source_for_load)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {label}: {exc}") from exc
        if out_file is not None:
            _check_not_same_file(out_file, src_path)
        _write_document(loaded, out_file)
        return 0
    if detected.kind == "v2_trajectories":
        try:
            doc = atif.load_trajectories(source_for_load)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {label}: {exc}") from exc
        v1_list = atif.downgrade_to_v1(doc)
        if not v1_list:
            raise ValueError(f"No trajectories found in {label}")
        _write_v1_list(v1_list, out_file=out_file, src=src_path)
        return 0
    raise UnsupportedFormatError(f"Unsupported ATIF format {detected.kind} in {label}")


def _cmd_consolidate(args: argparse.Namespace) -> int:
    out_file = _require_output_file(args.output, flag="-o")
    src_path: Path | None = None
    if args.input == "-":
        raw = _read_stdin_bytes()
        detected = atif.detect_format(io.BytesIO(raw))
        source_for_load: Any = io.BytesIO(raw)
        label = "<stdin>"
    else:
        src_path = _require_input_file(args.input)
        try:
            detected = atif.detect_format(src_path)
        except OSError as exc:
            raise _CliUsageError(f"cannot read {src_path}: {exc}") from exc
        source_for_load = src_path
        label = str(src_path)
    if detected.kind != "v2_events":
        raise UnsupportedFormatError(
            f"Expected ATIF v2 event stream (.atif-e.jsonl), got {detected.kind}: {label}"
        )
    try:
        loaded = atif.load(source_for_load)
    except OSError as exc:
        raise _CliUsageError(f"cannot read {label}: {exc}") from exc
    doc = atif.consolidate(loaded, self_contained=args.self_contained)  # ty: ignore[invalid-argument-type]
    if out_file is not None:
        _check_not_same_file(out_file, src_path)
    _write_document(doc, out_file)
    return 0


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
            "Exit codes: 0 = success; 1 = validation/diff findings, data error, missing extra, "
            "or write/sync failure; 2 = usage error or missing/unreadable input."
        ),
    )
    parser.add_argument("--version", action="version", version=f"atif {atif.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_agents = sub.add_parser("agents", help="List supported harness adapters and stores.")
    p_agents.add_argument("name", nargs="?", help="Optional adapter/store name for details.")
    p_agents.add_argument("--json", action="store_true", help="Output JSON.")
    p_agents.set_defaults(func=_cmd_agents)

    p_sess = sub.add_parser("sessions", help="List recent local native agent sessions.")
    p_sess.add_argument("agent", nargs="?", help="Optional harness name filter.")
    p_sess.add_argument("--limit", type=int, default=20, help="Maximum sessions to display.")
    p_sess.add_argument("--json", action="store_true", help="Output JSON.")
    p_sess.set_defaults(func=_cmd_sessions)

    p_conv = sub.add_parser(
        "convert",
        help="Convert one native agent session to ATIF v2.0 (writes stdout by default).",
    )
    p_conv.add_argument("input", nargs="?", help="Input native log file, or '-' for stdin.")
    p_conv.add_argument("--agent", help="Harness adapter name (auto-detected if omitted).")
    p_conv.add_argument("--session", help="Session ID to read from --agent's SessionStore.")
    p_conv.add_argument(
        "--latest", action="store_true", help="Convert the newest discovered local session."
    )
    p_conv.add_argument(
        "--format",
        choices=("trajectories", "events"),
        default="trajectories",
        help="Output stream format (default: trajectories).",
    )
    p_conv.add_argument(
        "--events-out",
        help="Also write the raw ATIF v2.0 event stream to FILE (with --format trajectories).",
    )
    p_conv.add_argument("-o", "--output", help="Write output to FILE instead of stdout.")
    p_conv.add_argument("--self-contained", action="store_true", help="Emit self-contained v2.")
    p_conv.add_argument("--model", default="", help="Fallback model name hint.")
    p_conv.add_argument("--agent-version", default="", help="Fallback agent version hint.")
    p_conv.set_defaults(func=_cmd_convert)

    p_sync = sub.add_parser(
        "sync",
        help="Sync all discovered sessions from a SessionStore into --out DIR.",
    )
    p_sync.add_argument("--agent", required=True, help="Harness adapter/store name.")
    p_sync.add_argument("--out", required=True, help="Output directory for converted ATIF files.")
    p_sync.add_argument(
        "--in",
        dest="in_location",
        help=(
            "Optional input directory or database path (defaults to the store's default locations)."
        ),
    )
    p_sync.add_argument(
        "--format",
        choices=("trajectories", "events"),
        default="trajectories",
        help="Primary output format (default: trajectories).",
    )
    p_sync.add_argument(
        "--events",
        action="store_true",
        help="Also write sibling .atif-e.jsonl files (with --format trajectories).",
    )
    p_sync.add_argument("--self-contained", action="store_true", help="Emit self-contained v2.")
    p_sync.add_argument("--model", default="", help="Fallback model name hint.")
    p_sync.add_argument("--agent-version", default="", help="Fallback agent version hint.")
    p_sync.set_defaults(func=_cmd_sync)

    p_mig = sub.add_parser(
        "migrate",
        help="Migrate an ATIF document between v1 and v2 (writes stdout by default).",
    )
    p_mig.add_argument("input", help="Input ATIF file, or '-' for stdin.")
    p_mig.add_argument("--to", choices=("v1", "v2"), required=True, help="Target ATIF version.")
    p_mig.add_argument("-o", "--output", help="Write output to FILE instead of stdout.")
    p_mig.set_defaults(func=_cmd_migrate)

    p_cons = sub.add_parser(
        "consolidate",
        help="Consolidate an ATIF v2.0 event stream into trajectories (writes stdout by default).",
    )
    p_cons.add_argument("input", help="Input .atif-e.jsonl file, or '-' for stdin.")
    p_cons.add_argument("-o", "--output", help="Write output to FILE instead of stdout.")
    p_cons.add_argument(
        "--self-contained", action="store_true", help="Emit self-contained steps (no deltas)."
    )
    p_cons.set_defaults(func=_cmd_consolidate)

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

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

"""Standalone ``atif`` command-line interface (issue #10 item #14)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import atif
from atif import adapters
from atif.errors import (
    AmbiguousAdapterError,
    AtifDecodeError,
    AtifError,
    MissingExtraError,
    UnsupportedFormatError,
)
from atif.findings import Finding, Severity, has_errors

_SCHEMA_VERSION_RE = re.compile(r"^\d+\.\d+$")
_KNOWN_SCHEMA_VERSIONS: frozenset[str] = frozenset(
    {"1.0", "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", "1.7", "1.8", "2.0"}
)


def _format_mtime(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_ATIF_GZ_SUFFIXES = (".atif-e.jsonl.gz", ".atif.jsonl.gz", ".trajectory.json.gz")
_ATIF_SUFFIXES = (*_ATIF_GZ_SUFFIXES, ".atif-e.jsonl", ".atif.jsonl", ".trajectory.json")


def _strip_atif_stem(path: Path) -> str:
    name = path.name
    for suffix in _ATIF_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)] or "trajectory"
    return path.stem or "trajectory"


def _v1_default_filename(stem: str) -> str:
    return "trajectory.json" if stem == "trajectory" else f"{stem}.trajectory.json"


def _is_batch_input_file(path: Path) -> bool:
    return path.suffix in {".jsonl", ".json"} or path.name.endswith(_ATIF_GZ_SUFFIXES)


def _agent_info_and_locations(
    name: str,
) -> tuple[adapters.AdapterInfo, tuple[str, ...], list[str]]:
    store = adapters.find_session_store(name)
    try:
        info = adapters.get_adapter(name).info
    except UnsupportedFormatError:
        if store is None:
            raise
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
        raise ValueError("--limit must be >= 0")
    agent = adapters.normalize_agent_name(args.agent) if args.agent else None
    if agent is not None:
        store = adapters.find_session_store(agent)
        if store is None:
            # Verify the adapter name exists; storeless adapters (e.g. otel) have no local sessions.
            adapters.get_adapter(agent)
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
        loc = str(s.path) if s.path is not None else s.session_id
        print(f"{mod}  {s.agent:12s}  {size:9d}B  {loc}")
    return 0


def _check_not_protected(dest: Path, src: Path, protected_inputs: frozenset[Path]) -> None:
    resolved_dest = dest.resolve()
    if resolved_dest in protected_inputs and resolved_dest != src.resolve():
        raise ValueError(
            f"Refusing to overwrite input file {dest} while converting {src}; "
            "pass a separate -o output directory."
        )


def _write_events(
    events: Sequence[dict[str, Any]],
    dest: Path,
    *,
    extensions: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with atif.EventWriter(dest, mode="w", auto_seq=False, extensions=extensions) as writer:
        for rec in events:
            writer.write(rec)


def _write_v1_outputs(
    v1_list: Sequence[Any],
    *,
    stem: str,
    base_dir: Path,
    out_file: Path | None,
    src: Path,
    protected_inputs: frozenset[Path] = frozenset(),
) -> list[Path]:
    written: list[Path] = []
    if len(v1_list) == 1:
        dest = out_file if out_file is not None else base_dir / _v1_default_filename(stem)
        _check_not_protected(dest, src, protected_inputs)
        dest.parent.mkdir(parents=True, exist_ok=True)
        atif.dump(v1_list[0], dest)
        written.append(dest)
        return written
    multi_dir = out_file.parent if out_file is not None else base_dir
    multi_suffix = ".json" if out_file is None and stem == "trajectory" else ".trajectory.json"
    if out_file is not None:
        raw_name = out_file.name
        if raw_name.endswith(".trajectory.json.gz"):
            multi_stem = raw_name[: -len(".trajectory.json.gz")] or stem
            multi_suffix = ".trajectory.json.gz"
        elif raw_name.endswith(".trajectory.json"):
            multi_stem = raw_name[: -len(".trajectory.json")] or stem
        elif raw_name.endswith(".json.gz"):
            multi_stem = raw_name[: -len(".json.gz")] or stem
            multi_suffix = ".json.gz" if multi_stem == "trajectory" else ".trajectory.json.gz"
        elif raw_name == "trajectory.json":
            multi_stem = "trajectory"
            multi_suffix = ".json"
        else:
            multi_stem = out_file.stem or stem
    else:
        multi_stem = stem
    dests = [multi_dir / f"{multi_stem}.{idx}{multi_suffix}" for idx in range(1, len(v1_list) + 1)]
    for dest in dests:
        _check_not_protected(dest, src, protected_inputs)
    for dest, item in zip(dests, v1_list, strict=True):
        dest.parent.mkdir(parents=True, exist_ok=True)
        atif.dump(item, dest)
        written.append(dest)
    return written


def _warn_events_ignored(kind: str, src: Path) -> None:
    print(f"warning: --events is ignored for ATIF input ({kind}): {src}", file=sys.stderr)


def _expected_primary_output(
    src: Path,
    *,
    file_out_dir: Path | None,
    target_version: str,
) -> Path:
    stem = _strip_atif_stem(src)
    base_dir = file_out_dir if file_out_dir is not None else src.parent
    if target_version == "v1":
        return (base_dir / _v1_default_filename(stem)).resolve()
    return (base_dir / f"{stem}.atif.jsonl").resolve()


def _source_priority_rank(src: Path, *, agent: str | None) -> int:
    if agent is None:
        try:
            detected = atif.detect_format(src)
        except AtifError:
            detected = None
        if detected is not None:
            if detected.kind == "v2_trajectories":
                return 4
            if detected.kind == "v2_events":
                return 3
            if detected.kind == "v1_trajectory" and detected.schema_version is not None:
                return 1
        try:
            if adapters.detect_adapter(src) is not None:
                return 2
        except AmbiguousAdapterError:
            return 2
        return 0
    return 2


def _dedup_batch_sources(
    sources: Sequence[Path],
    *,
    batch_root: Path | None,
    out_dir: Path | None,
    target_version: str,
    agent: str | None,
) -> list[Path]:
    groups: dict[Path, list[Path]] = {}
    order: list[Path] = []
    for src in sources:
        file_out_dir = (
            out_dir / src.relative_to(batch_root).parent
            if out_dir is not None and batch_root is not None
            else out_dir
        )
        key = _expected_primary_output(
            src, file_out_dir=file_out_dir, target_version=target_version
        )
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(src)

    selected: list[Path] = []
    for key in order:
        candidates = groups[key]
        if len(candidates) == 1:
            selected.append(candidates[0])
            continue
        ranked = sorted(
            candidates,
            key=lambda p: (-_source_priority_rank(p, agent=agent), str(p)),
        )
        winner = ranked[0]
        if _source_priority_rank(winner, agent=agent) > 0:
            dropped = ranked[1:]
            dropped_str = ", ".join(str(p) for p in dropped)
            print(
                f"note: keeping richer source {winner} over {dropped_str} (same output {key})",
                file=sys.stderr,
            )
        selected.append(winner)
    return selected


def _convert_single_file(
    src: Path,
    *,
    out_dir: Path | None,
    out_file: Path | None,
    agent: str | None,
    target_version: str,
    write_events: bool,
    model: str,
    agent_version: str,
    skip_empty: bool = False,
    announce_detected: bool = False,
    protected_inputs: frozenset[Path] = frozenset(),
) -> list[Path]:
    stem = _strip_atif_stem(src)
    base_dir = out_dir if out_dir is not None else src.parent
    written: list[Path] = []

    detected = None
    if agent is None:
        try:
            detected = atif.detect_format(src)
        except AtifError:
            detected = None

    if detected is not None:
        try:
            if target_version == "v1":
                if detected.kind == "v1_trajectory":
                    loaded = atif.load(src)
                    if write_events:
                        _warn_events_ignored(detected.kind, src)
                    dest = (
                        out_file if out_file is not None else base_dir / _v1_default_filename(stem)
                    )
                    if dest.resolve() != src.resolve():
                        _check_not_protected(dest, src, protected_inputs)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        atif.dump(loaded, dest)
                    return [dest]
                doc = atif.load_trajectories(src)
                v1_list = atif.downgrade_to_v1(doc)
                if not v1_list:
                    raise ValueError(f"No trajectories found in {src}")
                if write_events:
                    _warn_events_ignored(detected.kind, src)
                return _write_v1_outputs(
                    v1_list,
                    stem=stem,
                    base_dir=base_dir,
                    out_file=out_file,
                    src=src,
                    protected_inputs=protected_inputs,
                )
            if detected.kind == "v1_trajectory":
                loaded = atif.load(src)
                doc = atif.upgrade_v1(loaded)  # ty: ignore[invalid-argument-type]
                if write_events:
                    _warn_events_ignored(detected.kind, src)
                dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
                _check_not_protected(dest, src, protected_inputs)
                dest.parent.mkdir(parents=True, exist_ok=True)
                atif.dump(doc, dest)
                return [dest]
            if detected.kind == "v2_events":
                doc = atif.load_trajectories(src)
                if write_events:
                    _warn_events_ignored(detected.kind, src)
                dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
                _check_not_protected(dest, src, protected_inputs)
                dest.parent.mkdir(parents=True, exist_ok=True)
                atif.dump(doc, dest)
                return [dest]
            if detected.kind == "v2_trajectories":
                dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
                if dest.resolve() != src.resolve():
                    _check_not_protected(dest, src, protected_inputs)
                    doc = atif.load_trajectories(src)
                    if write_events:
                        _warn_events_ignored(detected.kind, src)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    atif.dump(doc, dest)
                elif write_events:
                    _warn_events_ignored(detected.kind, src)
                return [dest]
        except (AtifDecodeError, ValueError):
            if detected.schema_version is not None:
                raise

    auto_detected = agent is None
    resolved_agent = agent or adapters.detect_adapter(src)
    opts = adapters.ConvertOptions(
        model=model or None,
        agent_version=agent_version or None,
    )
    events = list(adapters.iter_events(src, agent=resolved_agent, options=opts))
    if skip_empty and not adapters.has_step_or_action_events(events):
        return []
    if auto_detected and announce_detected and resolved_agent:
        print(f"detected adapter: {resolved_agent} ({src.name})", file=sys.stderr)

    meta_ext = adapters.adapter_meta_extensions(resolved_agent) if resolved_agent else None
    doc = adapters.consolidate_events(events, bundle=True, meta_extensions=meta_ext)
    ev_dest: Path | None = None
    if write_events:
        ev_dest = (
            out_file.with_name(f"{_strip_atif_stem(out_file)}.atif-e.jsonl")
            if out_file is not None
            else base_dir / f"{stem}.atif-e.jsonl"
        )
        _check_not_protected(ev_dest, src, protected_inputs)

    if target_version == "v1":
        v1_list = atif.downgrade_to_v1(doc)
        if not v1_list:
            raise ValueError(f"No trajectories found in {src}")
        eff_out_file = out_file
        if (
            ev_dest is not None
            and eff_out_file is not None
            and len(v1_list) == 1
            and ev_dest.resolve() == eff_out_file.resolve()
        ):
            eff_out_file = eff_out_file.with_name(
                _v1_default_filename(_strip_atif_stem(eff_out_file))
            )
        written_v1 = _write_v1_outputs(
            v1_list,
            stem=stem,
            base_dir=base_dir,
            out_file=eff_out_file,
            src=src,
            protected_inputs=protected_inputs,
        )
        if ev_dest is not None:
            _write_events(events, ev_dest, extensions=meta_ext)
            written.append(ev_dest)
        written.extend(written_v1)
        return written

    dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
    if ev_dest is not None and ev_dest.resolve() == dest.resolve():
        dest = dest.with_name(f"{_strip_atif_stem(dest)}.atif.jsonl")
    _check_not_protected(dest, src, protected_inputs)
    if ev_dest is not None:
        _write_events(events, ev_dest, extensions=meta_ext)
        written.append(ev_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.dump(doc, dest)
    written.append(dest)
    return written


def _format_file_error(src: Path, exc: BaseException) -> str:
    msg = str(exc)
    return msg if str(src) in msg else f"{src}: {msg}"


def _collect_batch_sources(
    inp: Path, *, agent: str | None, excluded_out: Path | None
) -> list[Path]:
    """Collect batch input files via ``SessionStore.discover()`` plus ATIF/storeless files."""

    def _allowed(p: Path) -> bool:
        return excluded_out is None or not p.resolve().is_relative_to(excluded_out)

    if agent is not None:
        store = adapters.find_session_store(agent)
        if store is not None:
            refs = adapters.discover_sessions(agent, location=inp)
            return sorted(r.path for r in refs if r.path is not None and _allowed(r.path))
        return sorted(
            p
            for p in inp.rglob("*")
            if not p.is_symlink() and p.is_file() and _is_batch_input_file(p) and _allowed(p)
        )

    store_refs = adapters.discover_sessions(None, location=inp)
    store_realpaths = {
        os.path.realpath(r.path) for r in store_refs if r.path is not None and _allowed(r.path)
    }
    collected: list[Path] = []
    for p in sorted(inp.rglob("*")):
        if p.is_symlink() or not p.is_file() or not _is_batch_input_file(p) or not _allowed(p):
            continue
        if os.path.realpath(p) in store_realpaths:
            collected.append(p)
            continue
        if p.name.endswith(_ATIF_SUFFIXES) or p.suffix == ".json":
            collected.append(p)
            continue
        # Skip native .jsonl files owned by a SessionStore that intentionally excluded them
        # (for example, Claude Code nested subagents/ transcripts).
        try:
            detected_native = adapters.detect_adapter(p)
        except AmbiguousAdapterError:
            collected.append(p)
            continue
        if detected_native is not None and adapters.find_session_store(detected_native) is not None:
            continue
        collected.append(p)
    return collected


def _cmd_convert(args: argparse.Namespace) -> int:
    out_raw = args.output
    out_arg = Path(out_raw).expanduser() if out_raw else None
    out_has_trailing_sep = bool(out_raw) and (
        out_raw.endswith(("/", os.sep)) or (bool(os.altsep) and out_raw.endswith(os.altsep))
    )
    sources: list[Path] = []
    batch_root: Path | None = None
    resolved_agent: str | None = args.agent
    latest_auto_detected = False
    if args.latest:
        if args.input:
            print("error: cannot pass both an input path and --latest", file=sys.stderr)
            return 2
        agent = adapters.normalize_agent_name(args.agent) if args.agent else None
        if agent is not None and adapters.find_session_store(agent) is None:
            adapters.get_adapter(agent)
            print("No matching local session found.", file=sys.stderr)
            return 2
        found = adapters.discover_sessions(agent, limit=1)
        if not found:
            print("No matching local session found.", file=sys.stderr)
            return 2
        latest_ref = found[0]
        if latest_ref.path is None:
            print(
                f"error: latest {latest_ref.agent} session ({latest_ref.session_id}) is not "
                "backed by a standalone file; use atif.adapters.convert_session().",
                file=sys.stderr,
            )
            return 2
        sources.append(latest_ref.path)
        resolved_agent = agent or latest_ref.agent
        latest_auto_detected = agent is None
    else:
        if not args.input:
            print("error: provide an input path or --latest", file=sys.stderr)
            return 2
        if args.agent:
            resolved_agent = adapters.normalize_agent_name(args.agent)
            adapters.get_adapter(resolved_agent)
        inp = Path(args.input).expanduser()
        if not inp.exists():
            print(f"error: input path does not exist: {inp}", file=sys.stderr)
            return 2
        if inp.is_dir():
            batch_root = inp
            excluded_out: Path | None = None
            if out_arg is not None and not out_arg.is_file():
                inp_resolved = inp.resolve()
                out_resolved = out_arg.resolve()
                if out_resolved != inp_resolved and out_resolved.is_relative_to(inp_resolved):
                    excluded_out = out_resolved
            sources.extend(
                _collect_batch_sources(inp, agent=resolved_agent, excluded_out=excluded_out)
            )
        else:
            sources.append(inp)
    is_batch = len(sources) > 1 or batch_root is not None
    if (is_batch or out_has_trailing_sep) and out_arg is not None and out_arg.is_file():
        kind = "batch output" if is_batch else "output"
        print(f"error: {kind} path must be a directory: {out_arg}", file=sys.stderr)
        return 2
    if batch_root is not None and not sources:
        print(f"No matching input files found in {batch_root}.", file=sys.stderr)
        return 1
    out_dir = (
        out_arg
        if is_batch or (out_arg is not None and (out_arg.is_dir() or out_has_trailing_sep))
        else (Path.cwd() if args.latest and out_arg is None else None)
    )
    out_file = out_arg if out_arg is not None and out_dir is None else None

    protected_inputs = frozenset(p.resolve() for p in sources) if is_batch else frozenset()
    planned_sources = (
        _dedup_batch_sources(
            sources,
            batch_root=batch_root,
            out_dir=out_dir,
            target_version=args.to,
            agent=resolved_agent,
        )
        if is_batch
        else sources
    )

    if latest_auto_detected and resolved_agent:
        print(f"detected adapter: {resolved_agent} ({planned_sources[0].name})", file=sys.stderr)

    written_paths: set[Path] = set()
    skipped_files: list[Path] = []
    failed_count = 0
    for src in planned_sources:
        if src.resolve() in written_paths:
            continue
        file_out_dir = (
            out_dir / src.relative_to(batch_root).parent
            if out_dir is not None and batch_root is not None
            else out_dir
        )
        try:
            written = _convert_single_file(
                src,
                out_dir=file_out_dir,
                out_file=out_file,
                agent=resolved_agent,
                target_version=args.to,
                write_events=args.events,
                model=args.model,
                agent_version=args.agent_version,
                skip_empty=is_batch,
                announce_detected=(not is_batch),
                protected_inputs=protected_inputs,
            )
        except MissingExtraError:
            raise
        except UnsupportedFormatError:
            if not is_batch:
                raise
            skipped_files.append(src)
            continue
        except (AtifError, ValueError, OSError) as exc:
            detail = _format_file_error(src, exc)
            print(f"error: {detail}", file=sys.stderr)
            if not is_batch:
                return 2
            failed_count += 1
            continue
        if not written:
            skipped_files.append(src)
            continue
        for p in written:
            written_paths.add(p.resolve())
            print(p)

    if is_batch and skipped_files:
        if len(skipped_files) <= 3:
            names = ", ".join(p.name for p in skipped_files)
            print(
                f"note: skipped {len(skipped_files)} unrecognized or empty file(s): {names}",
                file=sys.stderr,
            )
        else:
            sample = ", ".join(p.name for p in skipped_files[:3])
            print(
                f"note: skipped {len(skipped_files)} unrecognized or empty file(s) "
                f"(e.g. {sample}, ...)",
                file=sys.stderr,
            )
    if failed_count:
        print(f"error: {failed_count} file(s) failed to convert.", file=sys.stderr)
        return 1
    if is_batch and not written_paths:
        target = f" in {batch_root}" if batch_root is not None else ""
        print(
            f"No convertible sessions found{target} ({len(skipped_files)} skipped).",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_consolidate(args: argparse.Namespace) -> int:
    src = Path(args.input).expanduser()
    if not src.exists():
        print(f"error: input file does not exist: {src}", file=sys.stderr)
        return 2
    detected = atif.detect_format(src)
    if detected.kind != "v2_events":
        raise UnsupportedFormatError(
            f"Expected ATIF v2 event stream (.atif-e.jsonl), got {detected.kind}: {src}"
        )
    loaded = atif.load(src)
    doc = atif.consolidate(loaded, self_contained=args.self_contained)  # ty: ignore[invalid-argument-type]
    dest = (
        Path(args.output).expanduser()
        if args.output
        else src.parent / f"{_strip_atif_stem(src)}.atif.jsonl"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.dump(doc, dest)
    print(dest)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    raw_inputs: Sequence[str] = args.inputs
    multi = len(raw_inputs) > 1
    missing = False
    failed = False
    json_results: list[dict[str, Any]] = []
    single_findings: list[Finding] = []

    for raw in raw_inputs:
        src = Path(raw).expanduser()
        if not src.exists():
            print(f"error: input file does not exist: {src}", file=sys.stderr)
            missing = True
            continue
        findings: list[Finding] = atif.validate(src)
        if multi:
            json_results.append({"path": str(src), "findings": [f.to_dict() for f in findings]})
        else:
            single_findings = findings
        if not args.json:
            if not findings:
                print(f"OK: {src}")
            else:
                for f in findings:
                    loc = f":{f.line}" if f.line is not None else ""
                    print(f"{f.severity.value} [{f.rule_id}] {src}{loc}: {f.message}")
        if has_errors(findings) or (
            args.strict and any(f.severity == Severity.WARNING for f in findings)
        ):
            failed = True

    if missing:
        return 2
    if args.json:
        if multi:
            print(json.dumps(json_results, indent=2))
        else:
            print(json.dumps([f.to_dict() for f in single_findings], indent=2))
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


def _summarize_doc(path: Path) -> dict[str, Any]:
    doc = atif.load_trajectories(path)
    return {
        "path": str(path),
        "schema_version": doc.meta.schema_version,
        "trajectories": [_summarize_entry(entry) for entry in doc.trajectories],
    }


def _cmd_inspect(args: argparse.Namespace) -> int:
    src = Path(args.input).expanduser()
    if not src.exists():
        print(f"error: input file does not exist: {src}", file=sys.stderr)
        return 2
    summary = _summarize_doc(src)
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
    left = Path(args.left).expanduser()
    right = Path(args.right).expanduser()
    for p in (left, right):
        if not p.exists():
            print(f"error: file does not exist: {p}", file=sys.stderr)
            return 2
    left_doc = atif.load_trajectories(left)
    right_doc = atif.load_trajectories(right)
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


def _cmd_schema(args: argparse.Namespace) -> int:
    raw_ver = args.version or "2.0"
    version = raw_ver[1:] if raw_ver[:1].lower() == "v" else raw_ver
    if not _SCHEMA_VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid ATIF schema version {args.version!r}; expected e.g. '2.0'.")
    # Locate repo spec directory when running from a checkout.
    here = Path(__file__).resolve()
    spec_root = next((p / "spec" for p in here.parents if (p / "spec" / "v2.0").is_dir()), None)
    known_versions = set(_KNOWN_SCHEMA_VERSIONS)
    if spec_root is not None:
        for child in spec_root.iterdir():
            if child.is_dir() and child.name.startswith("v"):
                cand = child.name[1:]
                if _SCHEMA_VERSION_RE.fullmatch(cand):
                    known_versions.add(cand)
    if version not in known_versions:
        avail = ", ".join(f"v{v}" for v in sorted(known_versions))
        raise ValueError(f"Unknown ATIF schema version {args.version!r}. Known versions: {avail}.")
    info: dict[str, Any] = {
        "sdk_version": atif.__version__,
        "schema_version": atif.SCHEMA_VERSION,
        "requested": f"v{version}",
        "spec_url": f"https://github.com/harbor-framework/atif/tree/main/spec/v{version}",
    }
    if spec_root is not None and (spec_root / f"v{version}").is_dir():
        vdir = spec_root / f"v{version}"
        info["spec_dir"] = str(vdir)
        schema_dir = vdir / "schema"
        if schema_dir.is_dir():
            info["schemas"] = sorted(p.name for p in schema_dir.iterdir() if p.is_file())
    if args.json or "schemas" not in info:
        print(json.dumps(info, indent=2))
        return 0
    print(f"ATIF v{version} (SDK {atif.__version__}, {atif.SCHEMA_VERSION})")
    for name in info["schemas"]:
        print(f"  {Path(info['spec_dir']) / 'schema' / name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level ``atif`` argument parser."""
    parser = argparse.ArgumentParser(prog="atif", description="ATIF trajectory CLI.")
    parser.add_argument("--version", action="version", version=f"atif {atif.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_agents = sub.add_parser("agents", help="List supported agent adapters or inspect one.")
    p_agents.add_argument("name", nargs="?", help="Optional agent name (e.g. claude-code).")
    p_agents.add_argument("--json", action="store_true", help="Output JSON.")
    p_agents.set_defaults(func=_cmd_agents)

    p_sessions = sub.add_parser("sessions", help="List recent native sessions on this machine.")
    p_sessions.add_argument("agent", nargs="?", help="Optional agent filter.")
    p_sessions.add_argument("--limit", type=int, default=20, help="Max sessions to display.")
    p_sessions.add_argument("--json", action="store_true", help="Output JSON.")
    p_sessions.set_defaults(func=_cmd_sessions)

    p_conv = sub.add_parser(
        "convert", help="Convert native agent sessions or ATIF v1/v2 trajectories."
    )
    p_conv.add_argument("input", nargs="?", help="Input file or directory.")
    p_conv.add_argument("-o", "--output", help="Output file (single) or directory (batch).")
    p_conv.add_argument("--agent", help="Override harness auto-detection.")
    p_conv.add_argument("--latest", action="store_true", help="Convert the newest local session.")
    p_conv.add_argument("--events", action="store_true", help="Also write .atif-e.jsonl events.")
    p_conv.add_argument("--to", choices=("v1", "v2"), default="v2", help="Target ATIF version.")
    p_conv.add_argument("--model", default="", help="Optional fallback model name hint.")
    p_conv.add_argument(
        "--agent-version", default="", help="Optional fallback harness version hint."
    )
    p_conv.set_defaults(func=_cmd_convert)

    p_cons = sub.add_parser("consolidate", help="Consolidate .atif-e.jsonl events to .atif.jsonl.")
    p_cons.add_argument("input", help="Input .atif-e.jsonl file.")
    p_cons.add_argument("-o", "--output", help="Output .atif.jsonl file.")
    p_cons.add_argument(
        "--self-contained", action="store_true", help="Emit self-contained trajectories."
    )
    p_cons.set_defaults(func=_cmd_consolidate)

    p_val = sub.add_parser(
        "validate", help="Validate one or more ATIF files (non-zero exit on errors)."
    )
    p_val.add_argument("inputs", nargs="+", help="Input ATIF file(s).")
    p_val.add_argument("--json", action="store_true", help="Output findings as JSON.")
    p_val.add_argument("--strict", action="store_true", help="Fail on warnings as well as errors.")
    p_val.set_defaults(func=_cmd_validate)

    p_insp = sub.add_parser("inspect", help="Inspect agent, model, steps, and token totals.")
    p_insp.add_argument("input", help="Input ATIF file.")
    p_insp.add_argument("--json", action="store_true", help="Output JSON.")
    p_insp.set_defaults(func=_cmd_inspect)

    p_diff = sub.add_parser("diff", help="Compare two ATIF files (exits 1 when differences exist).")
    p_diff.add_argument("left", help="Left ATIF file.")
    p_diff.add_argument("right", help="Right ATIF file.")
    p_diff.add_argument("--json", action="store_true", help="Output JSON.")
    p_diff.set_defaults(func=_cmd_diff)

    p_schema = sub.add_parser("schema", help="Show schema version metadata and paths.")
    p_schema.add_argument("version", nargs="?", default="2.0", help="ATIF version (e.g. 2.0).")
    p_schema.add_argument("--json", action="store_true", help="Output JSON.")
    p_schema.set_defaults(func=_cmd_schema)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning a POSIX exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MissingExtraError as exc:
        if exc.extra == "pydantic":
            exc = MissingExtraError(
                package=exc.package,
                extra="cli",
                feature=exc.feature or "this CLI command",
            )
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (AtifError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


__all__ = ["build_parser", "main"]

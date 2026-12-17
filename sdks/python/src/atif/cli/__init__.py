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
from atif.errors import AtifError, MissingExtraError, UnsupportedFormatError
from atif.findings import Finding, Severity, has_errors

_SCHEMA_VERSION_RE = re.compile(r"^\d+\.\d+$")


def _format_mtime(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_ATIF_GZ_SUFFIXES = (".atif-e.jsonl.gz", ".atif.jsonl.gz")
_ATIF_SUFFIXES = (*_ATIF_GZ_SUFFIXES, ".atif-e.jsonl", ".atif.jsonl")


def _strip_atif_stem(path: Path) -> str:
    name = path.name
    for suffix in _ATIF_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)] or "trajectory"
    return path.stem or "trajectory"


def _is_batch_input_file(path: Path) -> bool:
    return path.suffix in {".jsonl", ".json"} or path.name.endswith(_ATIF_GZ_SUFFIXES)


def _has_trajectory_content(events: Sequence[Mapping[str, Any]]) -> bool:
    for rec in events:
        ev = rec.get("event")
        if isinstance(ev, Mapping) and (ev.get("step") is not None or ev.get("action") is not None):
            return True
    return False


def _cmd_agents(args: argparse.Namespace) -> int:
    if args.name:
        mapper = adapters.get_mapper(args.name)
        info = mapper.info
        existing = [str(p) for p in adapters.existing_log_roots(info.name)]
        payload = {
            "name": info.name,
            "label": info.label,
            "version": info.version,
            "source": info.source,
            "description": info.description,
            "log_roots": list(info.log_roots),
            "existing_roots": existing,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        print(f"{info.name} ({info.label}) v{info.version} [{info.source}]")
        if info.description:
            print(f"  {info.description}")
        if info.log_roots:
            print(f"  log roots: {', '.join(info.log_roots)}")
            print(f"  detected:  {', '.join(existing) if existing else 'none'}")
        return 0

    mappers = adapters.list_mappers()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "name": m.name,
                        "label": m.label,
                        "version": m.version,
                        "source": m.source,
                        "log_roots": list(m.log_roots),
                    }
                    for m in mappers
                ],
                indent=2,
            )
        )
        return 0
    for m in mappers:
        print(f"{m.name:14s}  {m.label:14s}  v{m.version}  ({m.source})")
    return 0


def _cmd_sessions(args: argparse.Namespace) -> int:
    agent = adapters.normalize_agent_name(args.agent) if args.agent else None
    if agent is not None:
        adapters.get_mapper(agent)
    sessions = adapters.discover_sessions(agent, limit=args.limit)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "agent": s.agent,
                        "path": str(s.path),
                        "modified": _format_mtime(s.mtime),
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
        print(f"{_format_mtime(s.mtime)}  {s.agent:12s}  {s.size:9d}B  {s.path}")
    return 0


def _write_events(events: Sequence[dict[str, Any]], dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with atif.EventWriter(dest, mode="w", auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)


def _write_v1_outputs(
    doc: Any,
    *,
    src: Path,
    stem: str,
    base_dir: Path,
    out_file: Path | None,
) -> list[Path]:
    v1_list = atif.downgrade_to_v1(doc)
    if not v1_list:
        raise ValueError(f"No trajectories found in {src}")
    written: list[Path] = []
    if len(v1_list) == 1:
        dest = out_file if out_file is not None else base_dir / f"{stem}.trajectory.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(v1_list[0].model_dump(mode="json", exclude_none=True), indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(dest)
        return written
    multi_dir = out_file.parent if out_file is not None else base_dir
    multi_stem = (
        out_file.name.removesuffix(".trajectory.json")
        if out_file is not None and out_file.name.endswith(".trajectory.json")
        else (out_file.stem if out_file is not None else stem)
    )
    for idx, item in enumerate(v1_list, 1):
        dest = multi_dir / f"{multi_stem}.{idx}.trajectory.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(item.model_dump(mode="json", exclude_none=True), indent=2) + "\n",
            encoding="utf-8",
        )
        written.append(dest)
    return written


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
        if write_events:
            print(
                f"warning: --events is ignored for ATIF input ({detected.kind}): {src}",
                file=sys.stderr,
            )
        if target_version == "v1":
            if detected.kind == "v1_trajectory":
                loaded = atif.load(src)
                doc = atif.upgrade_v1(loaded)  # ty: ignore[invalid-argument-type]
            else:
                doc = atif.load_trajectories(src)
            return _write_v1_outputs(doc, src=src, stem=stem, base_dir=base_dir, out_file=out_file)
        if detected.kind == "v1_trajectory":
            loaded = atif.load(src)
            doc = atif.upgrade_v1(loaded)  # ty: ignore[invalid-argument-type]
            dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
            dest.parent.mkdir(parents=True, exist_ok=True)
            atif.dump(doc, dest)
            return [dest]
        if detected.kind == "v2_events":
            doc = atif.load_trajectories(src)
            dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
            dest.parent.mkdir(parents=True, exist_ok=True)
            atif.dump(doc, dest)
            return [dest]
        if detected.kind == "v2_trajectories":
            dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
            if dest.resolve() != src.resolve():
                dest.parent.mkdir(parents=True, exist_ok=True)
                atif.dump(atif.load_trajectories(src), dest)
            return [dest]

    events = adapters.convert_to_events(
        src,
        agent=agent,
        model=model,
        agent_version=agent_version,
    )
    if skip_empty and not _has_trajectory_content(events):
        return []
    if write_events:
        ev_dest = (
            out_file.with_name(f"{_strip_atif_stem(out_file)}.atif-e.jsonl")
            if out_file is not None
            else base_dir / f"{stem}.atif-e.jsonl"
        )
        _write_events(events, ev_dest)
        written.append(ev_dest)

    from atif.adapters._common.events import consolidate_events

    doc = consolidate_events(events, bundle=True)
    if target_version == "v1":
        written.extend(
            _write_v1_outputs(doc, src=src, stem=stem, base_dir=base_dir, out_file=out_file)
        )
        return written
    dest = out_file if out_file is not None else base_dir / f"{stem}.atif.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    atif.dump(doc, dest)
    written.append(dest)
    return written


def _cmd_convert(args: argparse.Namespace) -> int:
    out_raw = args.output
    out_arg = Path(out_raw).expanduser() if out_raw else None
    out_has_trailing_sep = bool(out_raw) and (
        out_raw.endswith(("/", os.sep)) or (bool(os.altsep) and out_raw.endswith(os.altsep))
    )
    sources: list[Path] = []
    batch_root: Path | None = None
    resolved_agent: str | None = args.agent
    if args.latest:
        if args.input:
            print("error: cannot pass both an input path and --latest", file=sys.stderr)
            return 2
        agent = adapters.normalize_agent_name(args.agent) if args.agent else None
        if agent is not None:
            adapters.get_mapper(agent)
        found = adapters.discover_sessions(agent, limit=1)
        if not found:
            print("No matching local session found.", file=sys.stderr)
            return 2
        sources.append(found[0].path)
        resolved_agent = agent or found[0].agent
    else:
        if not args.input:
            print("error: provide an input path or --latest", file=sys.stderr)
            return 2
        if args.agent:
            resolved_agent = adapters.normalize_agent_name(args.agent)
            adapters.get_mapper(resolved_agent)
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
                sorted(
                    p
                    for p in inp.rglob("*")
                    if not p.is_symlink()
                    and p.is_file()
                    and _is_batch_input_file(p)
                    and (excluded_out is None or not p.resolve().is_relative_to(excluded_out))
                )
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
        return 0
    out_dir = (
        out_arg
        if is_batch or (out_arg is not None and (out_arg.is_dir() or out_has_trailing_sep))
        else None
    )
    out_file = out_arg if out_arg is not None and out_dir is None else None

    written_paths: set[Path] = set()
    skipped = 0
    for src in sources:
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
            )
        except UnsupportedFormatError as exc:
            if not is_batch or resolved_agent is not None:
                raise
            skipped += 1
            msg = str(exc)
            detail = msg if str(src) in msg else f"{src}: {msg}"
            print(f"warning: skipped {detail}", file=sys.stderr)
            continue
        if not written:
            skipped += 1
            print(f"warning: skipped {src}: no trajectory events found", file=sys.stderr)
            continue
        for p in written:
            written_paths.add(p.resolve())
            print(p)
    if is_batch and not written_paths:
        target = f" in {batch_root}" if batch_root is not None else ""
        print(f"No convertible sessions found{target} ({skipped} skipped).", file=sys.stderr)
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
    doc = atif.hydrate(
        atif.consolidate(loaded, self_contained=args.self_contained),  # ty: ignore[invalid-argument-type]
        recompute=False,
    )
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
    src = Path(args.input).expanduser()
    if not src.exists():
        print(f"error: input file does not exist: {src}", file=sys.stderr)
        return 2
    findings: list[Finding] = atif.validate(src)
    if args.json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    elif not findings:
        print(f"OK: {src}")
    else:
        for f in findings:
            loc = f":{f.line}" if f.line is not None else ""
            print(f"{f.severity.value} [{f.rule_id}] {src}{loc}: {f.message}")
    if has_errors(findings):
        return 1
    if any(f.severity == Severity.WARNING for f in findings) and args.strict:
        return 1
    return 0


def _summarize_doc(path: Path) -> dict[str, Any]:
    doc = atif.load_trajectories(path)
    trajs = []
    for entry in doc.trajectories:
        t = entry.trajectory
        agent_name = t.agent.name if t.agent else None
        model_name = t.agent.model.name if (t.agent and t.agent.model) else None
        fm = t.final_metrics
        trajs.append(
            {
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
        )
    return {
        "path": str(path),
        "schema_version": doc.meta.schema_version,
        "trajectories": trajs,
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


def _cmd_diff(args: argparse.Namespace) -> int:
    left = Path(args.left).expanduser()
    right = Path(args.right).expanduser()
    for p in (left, right):
        if not p.exists():
            print(f"error: file does not exist: {p}", file=sys.stderr)
            return 2
    s_left = _summarize_doc(left)
    s_right = _summarize_doc(right)
    left_map = {t["trajectory_id"]: t for t in s_left["trajectories"]}
    right_map = {t["trajectory_id"]: t for t in s_right["trajectories"]}
    changes: list[dict[str, Any]] = []
    for tid in sorted(set(left_map) | set(right_map)):
        a = left_map.get(tid)
        b = right_map.get(tid)
        if a is None:
            changes.append({"trajectory_id": tid, "change": "added", "right": b})
        elif b is None:
            changes.append({"trajectory_id": tid, "change": "removed", "left": a})
        elif a != b:
            field_diffs = {
                k: {"left": a[k], "right": b[k]} for k in a if k != "trajectory_id" and a[k] != b[k]
            }
            changes.append({"trajectory_id": tid, "change": "modified", "fields": field_diffs})
    if args.json:
        print(json.dumps({"left": str(left), "right": str(right), "changes": changes}, indent=2))
        return 0
    if not changes:
        print("No summary differences.")
        return 0
    for ch in changes:
        kind = ch["change"]
        tid = ch["trajectory_id"]
        if kind == "modified":
            parts = ", ".join(f"{k}: {v['left']} -> {v['right']}" for k, v in ch["fields"].items())
            print(f"~ {tid}: {parts}")
        else:
            print(f"{'+' if kind == 'added' else '-'} {tid}: {kind}")
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    version = (args.version or "2.0").lstrip("v")
    if not _SCHEMA_VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid ATIF schema version {args.version!r}; expected e.g. '2.0'.")
    # Locate repo spec directory when running from a checkout.
    here = Path(__file__).resolve()
    spec_root = next(
        (p / "spec" for p in here.parents if (p / "spec" / f"v{version}").is_dir()), None
    )
    info: dict[str, Any] = {
        "sdk_version": atif.__version__,
        "schema_version": atif.SCHEMA_VERSION,
        "requested": f"v{version}",
        "spec_url": f"https://github.com/harbor-framework/atif/tree/main/spec/v{version}",
    }
    if spec_root is not None:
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

    p_agents = sub.add_parser("agents", help="List supported agent mappers or inspect one.")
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

    p_val = sub.add_parser("validate", help="Validate an ATIF file (non-zero exit on errors).")
    p_val.add_argument("input", help="Input ATIF file.")
    p_val.add_argument("--json", action="store_true", help="Output findings as JSON.")
    p_val.add_argument("--strict", action="store_true", help="Fail on warnings as well as errors.")
    p_val.set_defaults(func=_cmd_validate)

    p_insp = sub.add_parser("inspect", help="Inspect agent, model, steps, and token totals.")
    p_insp.add_argument("input", help="Input ATIF file.")
    p_insp.add_argument("--json", action="store_true", help="Output JSON.")
    p_insp.set_defaults(func=_cmd_inspect)

    p_diff = sub.add_parser("diff", help="Compare two ATIF files.")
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
    except (UnsupportedFormatError, AtifError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


__all__ = ["build_parser", "main"]

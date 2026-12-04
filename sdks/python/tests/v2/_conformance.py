"""Shared Semantic Conformance Comparator for ATIF v2.0 golden test suites.

Implements the Semantic Conformance Comparator Contract documented in ``conformance/README.md``:

- Wire-ordering validation (``meta`` line 1, ``session`` before ``trajectory`` for the same
  ``session_id``, ``trajectory`` before its ``step``s, Delta ``parent_trajectory_id`` earlier
  in the file, and strictly contiguous ascending ``step_id`` per trajectory).
- Identity-keyed record matching (``session_id``, ``trajectory_id``, ``(trajectory_id, step_id)``,
  and ``extension`` records preserving input order per namespace) rather than brittle global NDJSON
  line order.
- Invariant-based ``meta.manifest`` verification: if present, every manifest entry must reference
  an existing body session/trajectory, every field present on a manifest entry must agree with the
  authoritative body record, and large catalogs (``system_instructions``, ``tools``, ``skills``,
  ``mcp_servers``, ``subagents``) must be omitted.
- Optional ``SessionRecord`` omission when the input contained no explicit session record/patch.
- Float tolerance (``rel_tol=1e-9``, ``abs_tol=1e-12``) with ``bool`` strictly distinct from
  numbers and exact equality for ``int`` vs ``int``.
- Parsed UTC-instant comparison for RFC 3339 ``Timestamp`` fields (supporting fractional seconds,
  offsets, ``Z``, and UTC leap seconds).
- Optional absent arrays comparing equal to ``[]`` outside opaque JSON subtrees.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Sequence
from typing import Any

from atif.v2.primitives import ts_key

DEFAULT_REL_TOL = 1e-9
DEFAULT_ABS_TOL = 1e-12

OPAQUE_OBJECT_KEYS: frozenset[str] = frozenset(
    {
        "annotations",
        "arguments",
        "data",
        "extensions",
        "headers",
        "input_schema",
        "output_schema",
        "parameters",
        "requested_schema",
    }
)

TIMESTAMP_FIELDS: frozenset[str] = frozenset(
    {
        "create_time",
        "decision_time",
        "end_time",
        "expire_time",
        "start_time",
        "timestamp",
    }
)

MANIFEST_FORBIDDEN_CATALOG_KEYS: frozenset[str] = frozenset(
    {
        "mcp_servers",
        "skills",
        "subagents",
        "system_instructions",
        "tools",
    }
)

_LEAP_SECOND_RE = re.compile(r"[Tt]\d\d:\d\d:60(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)\Z", re.ASCII)


def parse_ndjson(data: bytes | str) -> list[dict[str, Any]]:
    """Parse an NDJSON payload into a list of JSON record dicts."""
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _timestamp_instant(value: str) -> tuple[int, bool] | None:
    """Return ``(utc_nanoseconds, is_leap_second)`` for valid RFC 3339 strings, else ``None``."""
    try:
        ns = ts_key(value)
    except ValueError:
        return None
    return (ns, bool(_LEAP_SECOND_RE.search(value)))


def diff_semantic_value(
    left: Any,
    right: Any,
    *,
    path: str = "$",
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
    compare_timestamps: bool = True,
    _opaque: bool = False,
    _field_name: str | None = None,
) -> str | None:
    """Return a mismatch reason if ``left`` and ``right`` differ semantically, else ``None``."""
    if type(left) is bool or type(right) is bool:
        if type(left) is type(right) and left is right:
            return None
        return f"{path}: boolean mismatch ({left!r} != {right!r})"

    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if type(left) is int and type(right) is int:
            if left == right:
                return None
            return f"{path}: int mismatch ({left!r} != {right!r})"
        lf = float(left)
        rf = float(right)
        if not (math.isfinite(lf) and math.isfinite(rf)):
            return f"{path}: non-finite float ({left!r} vs {right!r})"
        if math.isclose(lf, rf, rel_tol=rel_tol, abs_tol=abs_tol):
            return None
        return f"{path}: float mismatch ({left!r} != {right!r})"

    if type(left) is not type(right):
        return (
            f"{path}: type mismatch "
            f"({type(left).__name__} {left!r} != {type(right).__name__} {right!r})"
        )

    if isinstance(left, str):
        if compare_timestamps and not _opaque and _field_name in TIMESTAMP_FIELDS:
            l_ts = _timestamp_instant(left)
            r_ts = _timestamp_instant(right)
            if l_ts is not None and r_ts is not None:
                if l_ts == r_ts:
                    return None
                return f"{path}: timestamp instant mismatch ({left!r} != {right!r})"
        if left == right:
            return None
        return f"{path}: string mismatch ({left!r} != {right!r})"

    if isinstance(left, dict):
        for key in sorted(left.keys() | right.keys()):
            in_left = key in left
            in_right = key in right
            child_path = f"{path}.{key}"
            child_opaque = _opaque or key in OPAQUE_OBJECT_KEYS
            if in_left and in_right:
                diff = diff_semantic_value(
                    left[key],
                    right[key],
                    path=child_path,
                    absent_equals_empty_list=absent_equals_empty_list,
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                    compare_timestamps=compare_timestamps,
                    _opaque=child_opaque,
                    _field_name=key,
                )
                if diff is not None:
                    return diff
            elif absent_equals_empty_list and not _opaque:
                val = left[key] if in_left else right[key]
                if not (type(val) is list and len(val) == 0):
                    side = "actual-only" if in_left else "expected-only"
                    return f"{child_path}: {side} non-empty value {val!r}"
            else:
                side = "actual-only" if in_left else "expected-only"
                val = left[key] if in_left else right[key]
                return f"{child_path}: {side} key ({val!r})"
        return None

    if isinstance(left, list):
        if len(left) != len(right):
            return f"{path}: list length mismatch ({len(left)} != {len(right)})"
        for idx, (a, b) in enumerate(zip(left, right, strict=True)):
            diff = diff_semantic_value(
                a,
                b,
                path=f"{path}[{idx}]",
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                compare_timestamps=compare_timestamps,
                _opaque=_opaque,
                _field_name=None,
            )
            if diff is not None:
                return diff
        return None

    if left == right:
        return None
    return f"{path}: value mismatch ({left!r} != {right!r})"


def semantic_value_equal(
    left: Any,
    right: Any,
    *,
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
    compare_timestamps: bool = True,
) -> bool:
    """Return ``True`` when ``left`` and ``right`` match under semantic value comparison."""
    return (
        diff_semantic_value(
            left,
            right,
            absent_equals_empty_list=absent_equals_empty_list,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
            compare_timestamps=compare_timestamps,
        )
        is None
    )


def _diff_consistent_subset(
    preview: Any,
    authoritative: Any,
    *,
    path: str,
    absent_equals_empty_list: bool,
    rel_tol: float,
    abs_tol: float,
    _opaque: bool = False,
    _field_name: str | None = None,
) -> str | None:
    """Verify every field present in ``preview`` agrees with ``authoritative``."""
    if isinstance(preview, dict) and isinstance(authoritative, dict) and not _opaque:
        for key in sorted(preview.keys()):
            child_path = f"{path}.{key}"
            child_opaque = _opaque or key in OPAQUE_OBJECT_KEYS
            if key not in authoritative:
                if (
                    absent_equals_empty_list
                    and type(preview[key]) is list
                    and len(preview[key]) == 0
                ):
                    continue
                return f"{child_path}: manifest field {preview[key]!r} absent from body record"
            diff = _diff_consistent_subset(
                preview[key],
                authoritative[key],
                path=child_path,
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                _opaque=child_opaque,
                _field_name=key,
            )
            if diff is not None:
                return diff
        return None

    return diff_semantic_value(
        preview,
        authoritative,
        path=path,
        absent_equals_empty_list=absent_equals_empty_list,
        rel_tol=rel_tol,
        abs_tol=abs_tol,
        compare_timestamps=True,
        _opaque=_opaque,
        _field_name=_field_name,
    )


def validate_trajectories_wire_order(records: Sequence[dict[str, Any]]) -> list[str]:
    """Validate ATIF v2.0 ``trajectories`` wire-ordering invariants across ``records``."""
    errors: list[str] = []
    if not records:
        return ["empty trajectories document (missing line-1 meta record)"]

    first = records[0]
    if not isinstance(first, dict) or first.get("type") != "meta":
        got = first.get("type") if isinstance(first, dict) else type(first).__name__
        errors.append(f"line 1: expected type='meta', got {got!r}")
        return errors
    meta = first.get("meta")
    if not isinstance(meta, dict) or meta.get("document_type") != "trajectories":
        errors.append("line 1: meta.document_type must be 'trajectories'")

    seen_sessions: set[str] = set()
    trajs_for_session: set[str] = set()
    seen_trajectories: dict[str, dict[str, Any]] = {}
    last_step_id: dict[str, int] = {}

    for line_no, rec in enumerate(records[1:], start=2):
        if not isinstance(rec, dict):
            errors.append(f"line {line_no}: record must be a JSON object")
            continue
        rtype = rec.get("type")
        if rtype == "meta":
            errors.append(f"line {line_no}: duplicate 'meta' record")
        elif rtype == "session":
            sid = rec.get("session_id")
            if not isinstance(sid, str) or not sid:
                errors.append(f"line {line_no}: session record missing session_id")
                continue
            if sid in seen_sessions:
                errors.append(f"line {line_no}: duplicate session_id {sid!r}")
            if sid in trajs_for_session:
                errors.append(
                    f"line {line_no}: session record {sid!r} appeared after a trajectory "
                    "for that session"
                )
            seen_sessions.add(sid)
        elif rtype == "trajectory":
            tid = rec.get("trajectory_id")
            if not isinstance(tid, str) or not tid:
                errors.append(f"line {line_no}: trajectory record missing trajectory_id")
                continue
            if tid in seen_trajectories:
                errors.append(f"line {line_no}: duplicate trajectory_id {tid!r}")
                continue
            sid = rec.get("session_id")
            if isinstance(sid, str) and sid:
                trajs_for_session.add(sid)
            traj = rec.get("trajectory")
            if not isinstance(traj, dict):
                errors.append(
                    f"line {line_no}: trajectory record {tid!r} missing trajectory object"
                )
                continue
            if traj.get("parent_steps_excluded") is True:
                parent_id = traj.get("parent_trajectory_id")
                if not isinstance(parent_id, str) or parent_id not in seen_trajectories:
                    errors.append(
                        f"line {line_no}: Delta trajectory {tid!r} references parent_trajectory_id "
                        f"{parent_id!r} not seen earlier in the file"
                    )
            seen_trajectories[tid] = traj
        elif rtype == "step":
            tid = rec.get("trajectory_id")
            if not isinstance(tid, str) or tid not in seen_trajectories:
                errors.append(
                    f"line {line_no}: step record for {tid!r} appeared before its trajectory record"
                )
                continue
            step = rec.get("step")
            if not isinstance(step, dict) or type(step.get("step_id")) is not int:
                errors.append(f"line {line_no}: step record for {tid!r} missing integer step_id")
                continue
            step_id = step["step_id"]
            traj = seen_trajectories[tid]
            if tid not in last_step_id:
                first_step_id = traj.get("first_step_id")
                if type(first_step_id) is int:
                    if step_id != first_step_id:
                        errors.append(
                            f"line {line_no}: first step_id {step_id} != trajectory.first_step_id "
                            f"{first_step_id} for {tid!r}"
                        )
                elif traj.get("parent_steps_excluded") is not True and step_id != 1:
                    errors.append(
                        f"line {line_no}: first step_id must be 1 for non-delta trajectory {tid!r} "
                        f"(got {step_id})"
                    )
            else:
                expected_next = last_step_id[tid] + 1
                if step_id != expected_next:
                    errors.append(
                        f"line {line_no}: non-contiguous step_id {step_id} "
                        f"(expected {expected_next}) for {tid!r}"
                    )
            last_step_id[tid] = step_id
        elif rtype == "extension":
            continue
        else:
            errors.append(
                f"line {line_no}: disallowed record type {rtype!r} in trajectories document"
            )

    return errors


def validate_manifest_invariants(
    meta_record: dict[str, Any],
    body_sessions: dict[str, dict[str, Any]],
    body_trajectories: dict[str, dict[str, Any]],
    *,
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
) -> list[str]:
    """Verify ``meta.manifest`` invariants against authoritative body records."""
    meta = meta_record.get("meta")
    if not isinstance(meta, dict) or "manifest" not in meta:
        return []

    manifest = meta["manifest"]
    if not isinstance(manifest, dict):
        return ["meta.manifest must be an object"]

    errors: list[str] = []

    if "sessions" in manifest:
        m_sessions = manifest["sessions"]
        if not isinstance(m_sessions, list):
            errors.append("meta.manifest.sessions must be an array")
        else:
            seen_msids: set[str] = set()
            for idx, entry in enumerate(m_sessions):
                epath = f"meta.manifest.sessions[{idx}]"
                if not isinstance(entry, dict):
                    errors.append(f"{epath}: must be an object")
                    continue
                if entry.get("type") != "session":
                    errors.append(f"{epath}: expected type='session', got {entry.get('type')!r}")
                sid = entry.get("session_id")
                if not isinstance(sid, str) or sid not in body_sessions:
                    errors.append(
                        f"{epath}: session_id {sid!r} has no matching body session record"
                    )
                    continue
                if sid in seen_msids:
                    errors.append(f"{epath}: duplicate manifest session_id {sid!r}")
                    continue
                seen_msids.add(sid)
                diff = _diff_consistent_subset(
                    entry,
                    body_sessions[sid],
                    path=epath,
                    absent_equals_empty_list=absent_equals_empty_list,
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                )
                if diff is not None:
                    errors.append(diff)

    if "trajectories" in manifest:
        m_trajs = manifest["trajectories"]
        if not isinstance(m_trajs, list):
            errors.append("meta.manifest.trajectories must be an array")
        else:
            seen_mtids: set[str] = set()
            for idx, entry in enumerate(m_trajs):
                epath = f"meta.manifest.trajectories[{idx}]"
                if not isinstance(entry, dict):
                    errors.append(f"{epath}: must be an object")
                    continue
                if entry.get("type") != "trajectory":
                    errors.append(f"{epath}: expected type='trajectory', got {entry.get('type')!r}")
                tid = entry.get("trajectory_id")
                if not isinstance(tid, str) or tid not in body_trajectories:
                    errors.append(
                        f"{epath}: trajectory_id {tid!r} has no matching body trajectory record"
                    )
                    continue
                if tid in seen_mtids:
                    errors.append(f"{epath}: duplicate manifest trajectory_id {tid!r}")
                    continue
                seen_mtids.add(tid)

                body_rec = body_trajectories[tid]
                if "session_id" in entry and entry["session_id"] != body_rec.get("session_id"):
                    errors.append(
                        f"{epath}.session_id: {entry['session_id']!r} != body "
                        f"{body_rec.get('session_id')!r}"
                    )

                m_traj = entry.get("trajectory")
                if not isinstance(m_traj, dict):
                    errors.append(f"{epath}.trajectory: must be an object")
                    continue

                for forbidden in sorted(MANIFEST_FORBIDDEN_CATALOG_KEYS & m_traj.keys()):
                    errors.append(
                        f"{epath}.trajectory.{forbidden}: large catalog must be omitted "
                        "from manifest"
                    )
                m_agent = m_traj.get("agent")
                if isinstance(m_agent, dict):
                    for forbidden in sorted(MANIFEST_FORBIDDEN_CATALOG_KEYS & m_agent.keys()):
                        errors.append(
                            f"{epath}.trajectory.agent.{forbidden}: large catalog must be omitted "
                            f"from manifest"
                        )

                diff = _diff_consistent_subset(
                    m_traj,
                    body_rec.get("trajectory", {}),
                    path=f"{epath}.trajectory",
                    absent_equals_empty_list=absent_equals_empty_list,
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                )
                if diff is not None:
                    errors.append(diff)

    return errors


def _strip_meta_for_comparison(
    meta_rec: dict[str, Any],
    *,
    ignore_create_time: bool,
) -> dict[str, Any]:
    out = dict(meta_rec)
    meta = dict(meta_rec.get("meta", {}))
    meta.pop("manifest", None)
    if ignore_create_time:
        meta.pop("create_time", None)
    out["meta"] = meta
    return out


def _index_trajectories_document(
    records: Sequence[dict[str, Any]],
) -> tuple[
    dict[str, Any],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[tuple[str, int], dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]:
    meta_rec = records[0]
    sessions: dict[str, dict[str, Any]] = {}
    trajectories: dict[str, dict[str, Any]] = {}
    steps: dict[tuple[str, int], dict[str, Any]] = {}
    extensions_by_ns: dict[str, list[dict[str, Any]]] = {}

    for rec in records[1:]:
        rtype = rec.get("type")
        if rtype == "session":
            sessions[rec["session_id"]] = rec
        elif rtype == "trajectory":
            trajectories[rec["trajectory_id"]] = rec
        elif rtype == "step":
            steps[(rec["trajectory_id"], rec["step"]["step_id"])] = rec
        elif rtype == "extension":
            ns = rec["extension"]["namespace"]
            extensions_by_ns.setdefault(ns, []).append(rec)

    return meta_rec, sessions, trajectories, steps, extensions_by_ns


def optional_session_ids_for_trajectories_input(
    input_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
) -> set[str]:
    """Return expected session IDs that had no explicit ``session`` record in ``input_records``."""
    input_sids = {
        rec["session_id"]
        for rec in input_records
        if rec.get("type") == "session" and isinstance(rec.get("session_id"), str)
    }
    expected_sids = {
        rec["session_id"]
        for rec in expected_records
        if rec.get("type") == "session" and isinstance(rec.get("session_id"), str)
    }
    return expected_sids - input_sids


def compare_trajectories_documents(
    actual_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
    *,
    ignore_create_time: bool = False,
    optional_session_ids: Iterable[str] | None = None,
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
) -> list[str]:
    """Compare two ATIF v2.0 ``trajectories`` NDJSON documents semantically.

    Returns a list of human-readable failure diagnostics (empty when equivalent).
    """
    errors: list[str] = []
    wire_errors = validate_trajectories_wire_order(actual_records)
    if wire_errors:
        return [f"wire-order: {err}" for err in wire_errors]

    exp_wire_errors = validate_trajectories_wire_order(expected_records)
    if exp_wire_errors:
        return [f"expected-wire-order: {err}" for err in exp_wire_errors]

    a_meta, a_sessions, a_trajs, a_steps, a_exts = _index_trajectories_document(actual_records)
    e_meta, e_sessions, e_trajs, e_steps, e_exts = _index_trajectories_document(expected_records)

    # 1. Meta record (excluding manifest, and optionally create_time) + manifest invariants.
    meta_diff = diff_semantic_value(
        _strip_meta_for_comparison(a_meta, ignore_create_time=ignore_create_time),
        _strip_meta_for_comparison(e_meta, ignore_create_time=ignore_create_time),
        path="meta",
        absent_equals_empty_list=absent_equals_empty_list,
        rel_tol=rel_tol,
        abs_tol=abs_tol,
    )
    if meta_diff is not None:
        errors.append(meta_diff)

    errors.extend(
        validate_manifest_invariants(
            a_meta,
            a_sessions,
            a_trajs,
            absent_equals_empty_list=absent_equals_empty_list,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
        )
    )

    # 2. Sessions by session_id (allowing omission of optional synthesized sessions).
    opt_sids = set(optional_session_ids or ())
    for sid in sorted(a_sessions.keys() | e_sessions.keys()):
        if sid in a_sessions and sid in e_sessions:
            diff = diff_semantic_value(
                a_sessions[sid],
                e_sessions[sid],
                path=f"session[{sid!r}]",
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
            )
            if diff is not None:
                errors.append(diff)
        elif sid in e_sessions:
            if sid not in opt_sids:
                errors.append(f"session[{sid!r}]: missing required SessionRecord")
        else:
            errors.append(f"session[{sid!r}]: unexpected SessionRecord")

    # 3. Trajectories by trajectory_id.
    if a_trajs.keys() != e_trajs.keys():
        missing = sorted(e_trajs.keys() - a_trajs.keys())
        extra = sorted(a_trajs.keys() - e_trajs.keys())
        errors.append(f"trajectory_ids mismatch: missing={missing}, extra={extra}")
    else:
        for tid in sorted(e_trajs.keys()):
            diff = diff_semantic_value(
                a_trajs[tid],
                e_trajs[tid],
                path=f"trajectory[{tid!r}]",
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
            )
            if diff is not None:
                errors.append(diff)

    # 4. Steps by (trajectory_id, step_id).
    if a_steps.keys() != e_steps.keys():
        missing_steps = sorted(e_steps.keys() - a_steps.keys())
        extra_steps = sorted(a_steps.keys() - e_steps.keys())
        errors.append(f"steps mismatch: missing={missing_steps}, extra={extra_steps}")
    else:
        for key in sorted(e_steps.keys()):
            tid, sid = key
            diff = diff_semantic_value(
                a_steps[key],
                e_steps[key],
                path=f"step[{tid!r}, {sid}]",
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
            )
            if diff is not None:
                errors.append(diff)

    # 5. Extensions by input order per namespace.
    if a_exts.keys() != e_exts.keys():
        missing_ns = sorted(e_exts.keys() - a_exts.keys())
        extra_ns = sorted(a_exts.keys() - e_exts.keys())
        errors.append(f"extension namespaces mismatch: missing={missing_ns}, extra={extra_ns}")
    else:
        for ns in sorted(e_exts.keys()):
            diff = diff_semantic_value(
                a_exts[ns],
                e_exts[ns],
                path=f"extensions[{ns!r}]",
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
            )
            if diff is not None:
                errors.append(diff)

    return errors


def assert_trajectories_semantically_equal(
    actual_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
    *,
    label: str = "",
    ignore_create_time: bool = False,
    optional_session_ids: Iterable[str] | None = None,
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
) -> None:
    """Assert two ATIF v2.0 ``trajectories`` documents match semantically."""
    errors = compare_trajectories_documents(
        actual_records,
        expected_records,
        ignore_create_time=ignore_create_time,
        optional_session_ids=optional_session_ids,
        absent_equals_empty_list=absent_equals_empty_list,
        rel_tol=rel_tol,
        abs_tol=abs_tol,
    )
    if errors:
        prefix = f"{label}: " if label else ""
        details = "\n  - ".join(errors)
        raise AssertionError(f"{prefix}semantic comparison failed:\n  - {details}")

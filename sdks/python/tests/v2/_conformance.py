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
- α-equivalence (1-to-1 graph isomorphism) for consolidator-generated branch ``trajectory_id``s
  while pinning every ``trajectory_id`` appearing in ``input.atif-e.jsonl``.
"""

from __future__ import annotations

import copy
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

V1_COMPAT_NAMESPACE = "com.harborframework.v1"
V1_SPEC_COMPAT_KEYS: frozenset[str] = frozenset(
    {
        "continued_trajectory_ref",
        "extra",
        "llm_call_count",
        "message_was_string",
        "observation_extra",
        "omitted_session_id",
        "omitted_trajectory_id",
        "schema_version",
        "subagent_trajectory_ref",
        "tool_call_extra",
    }
)


def _normalize_extensions_for_v1_compat(ext_map: dict[str, Any]) -> dict[str, Any]:
    """Project ``extensions`` keeping spec-defined ``com.harborframework.v1`` keys only."""
    out: dict[str, Any] = {}
    for ns, payload in ext_map.items():
        if ns == V1_COMPAT_NAMESPACE and isinstance(payload, dict):
            projected = {k: v for k, v in payload.items() if k in V1_SPEC_COMPAT_KEYS}
            if projected:
                out[ns] = projected
        else:
            out[ns] = payload
    return out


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
    allow_extensible_v1_compat: bool = False,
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
            if allow_extensible_v1_compat and not _opaque and key == "extensions":
                if in_left and in_right:
                    l_ext = (
                        _normalize_extensions_for_v1_compat(left[key])
                        if isinstance(left[key], dict)
                        else left[key]
                    )
                    r_ext = (
                        _normalize_extensions_for_v1_compat(right[key])
                        if isinstance(right[key], dict)
                        else right[key]
                    )
                    diff = diff_semantic_value(
                        l_ext,
                        r_ext,
                        path=child_path,
                        absent_equals_empty_list=absent_equals_empty_list,
                        rel_tol=rel_tol,
                        abs_tol=abs_tol,
                        compare_timestamps=compare_timestamps,
                        allow_extensible_v1_compat=False,
                        _opaque=True,
                        _field_name=key,
                    )
                    if diff is not None:
                        return diff
                    continue
                val = left[key] if in_left else right[key]
                if isinstance(val, dict) and not _normalize_extensions_for_v1_compat(val):
                    continue
            if in_left and in_right:
                diff = diff_semantic_value(
                    left[key],
                    right[key],
                    path=child_path,
                    absent_equals_empty_list=absent_equals_empty_list,
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                    compare_timestamps=compare_timestamps,
                    allow_extensible_v1_compat=allow_extensible_v1_compat,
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
                allow_extensible_v1_compat=allow_extensible_v1_compat,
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
    allow_extensible_v1_compat: bool = False,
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
            allow_extensible_v1_compat=allow_extensible_v1_compat,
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
    extensions = dict(meta.get("extensions", {}))
    extensions.pop("com.harborframework.adapter", None)
    meta["extensions"] = extensions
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


def optional_session_ids_for_events_input(
    input_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
) -> set[str]:
    """Return expected session IDs with zero explicit ``{ session }`` patch events in input."""
    explicit_sids = {
        rec["session_id"]
        for rec in input_records
        if (
            rec.get("type") == "event"
            and isinstance(rec.get("session_id"), str)
            and isinstance(rec.get("event"), dict)
            and "session" in rec["event"]
        )
    }
    expected_sids = {
        rec["session_id"]
        for rec in expected_records
        if rec.get("type") == "session" and isinstance(rec.get("session_id"), str)
    }
    return expected_sids - explicit_sids


def _collect_canonical_trajectory_ids(canonical: Any, out: set[str]) -> None:
    stack: list[Any] = [canonical]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, dict):
            continue
        sub = cur.get("subagent")
        if isinstance(sub, dict) and isinstance(sub.get("trajectory_id"), str):
            out.add(sub["trajectory_id"])
        msg_send = cur.get("message_send")
        if isinstance(msg_send, dict):
            sender = msg_send.get("sender")
            if isinstance(sender, dict) and isinstance(sender.get("trajectory_id"), str):
                out.add(sender["trajectory_id"])
            recipients = msg_send.get("recipients")
            if isinstance(recipients, list):
                for participant in recipients:
                    if isinstance(participant, dict) and isinstance(
                        participant.get("trajectory_id"), str
                    ):
                        out.add(participant["trajectory_id"])
        msg_read = cur.get("message_read")
        if isinstance(msg_read, dict):
            senders = msg_read.get("senders")
            if isinstance(senders, list):
                for participant in senders:
                    if isinstance(participant, dict) and isinstance(
                        participant.get("trajectory_id"), str
                    ):
                        out.add(participant["trajectory_id"])
        multi = cur.get("multi")
        if isinstance(multi, dict) and isinstance(multi.get("actions"), list):
            stack.extend(multi["actions"])


def pinned_trajectory_ids_for_events_input(input_records: Sequence[dict[str, Any]]) -> set[str]:
    """Return every ``trajectory_id`` explicitly appearing in ``input.atif-e.jsonl``."""
    pinned: set[str] = set()
    for rec in input_records:
        if not isinstance(rec, dict):
            continue
        tid = rec.get("trajectory_id")
        if isinstance(tid, str) and tid:
            pinned.add(tid)
        ev = rec.get("event")
        if not isinstance(ev, dict):
            continue
        traj = ev.get("trajectory")
        if isinstance(traj, dict):
            ptid = traj.get("parent_trajectory_id")
            if isinstance(ptid, str) and ptid:
                pinned.add(ptid)
            for list_key in ("ancestor_trajectory_ids", "child_trajectory_ids"):
                vals = traj.get(list_key)
                if isinstance(vals, list):
                    for item in vals:
                        if isinstance(item, str) and item:
                            pinned.add(item)
        step = ev.get("step")
        if isinstance(step, dict):
            orig = step.get("original_trajectory_id")
            if isinstance(orig, str) and orig:
                pinned.add(orig)
            comp = step.get("compaction")
            if isinstance(comp, dict) and isinstance(comp.get("compaction_trajectory_id"), str):
                pinned.add(comp["compaction_trajectory_id"])
            actions = step.get("actions")
            if isinstance(actions, list):
                for act in actions:
                    if isinstance(act, dict) and "canonical" in act:
                        _collect_canonical_trajectory_ids(act["canonical"], pinned)
        action = ev.get("action")
        if isinstance(action, dict) and "canonical" in action:
            _collect_canonical_trajectory_ids(action["canonical"], pinned)
    return pinned


def _remap_tid(
    value: Any,
    id_map: dict[str, str],
    actual_tids: set[str],
    gen_expected: set[str],
) -> Any:
    if not isinstance(value, str):
        return value
    if value in id_map:
        return id_map[value]
    if value not in actual_tids and value in gen_expected:
        return f"<dangling-actual-id:{value}>"
    return value


def _remap_canonical_in_place(
    canonical: Any,
    id_map: dict[str, str],
    actual_tids: set[str],
    gen_expected: set[str],
) -> None:
    stack: list[Any] = [canonical]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, dict):
            continue
        sub = cur.get("subagent")
        if isinstance(sub, dict) and "trajectory_id" in sub:
            sub["trajectory_id"] = _remap_tid(
                sub["trajectory_id"], id_map, actual_tids, gen_expected
            )
        msg_send = cur.get("message_send")
        if isinstance(msg_send, dict):
            sender = msg_send.get("sender")
            if isinstance(sender, dict) and "trajectory_id" in sender:
                sender["trajectory_id"] = _remap_tid(
                    sender["trajectory_id"], id_map, actual_tids, gen_expected
                )
            recipients = msg_send.get("recipients")
            if isinstance(recipients, list):
                for participant in recipients:
                    if isinstance(participant, dict) and "trajectory_id" in participant:
                        participant["trajectory_id"] = _remap_tid(
                            participant["trajectory_id"], id_map, actual_tids, gen_expected
                        )
        msg_read = cur.get("message_read")
        if isinstance(msg_read, dict):
            senders = msg_read.get("senders")
            if isinstance(senders, list):
                for participant in senders:
                    if isinstance(participant, dict) and "trajectory_id" in participant:
                        participant["trajectory_id"] = _remap_tid(
                            participant["trajectory_id"], id_map, actual_tids, gen_expected
                        )
        multi = cur.get("multi")
        if isinstance(multi, dict) and isinstance(multi.get("actions"), list):
            stack.extend(multi["actions"])


def _remap_record_trajectory_ids(
    rec: dict[str, Any],
    id_map: dict[str, str],
    actual_tids: set[str],
    gen_expected: set[str],
) -> dict[str, Any]:
    out = copy.deepcopy(rec)
    rtype = out.get("type")
    if "trajectory_id" in out:
        out["trajectory_id"] = _remap_tid(out["trajectory_id"], id_map, actual_tids, gen_expected)
    if rtype == "trajectory":
        traj = out.get("trajectory")
        if isinstance(traj, dict):
            if "parent_trajectory_id" in traj:
                traj["parent_trajectory_id"] = _remap_tid(
                    traj["parent_trajectory_id"], id_map, actual_tids, gen_expected
                )
            for list_key in ("ancestor_trajectory_ids", "child_trajectory_ids"):
                vals = traj.get(list_key)
                if isinstance(vals, list):
                    traj[list_key] = [
                        _remap_tid(item, id_map, actual_tids, gen_expected) for item in vals
                    ]
    elif rtype == "step":
        step = out.get("step")
        if isinstance(step, dict):
            if "original_trajectory_id" in step:
                step["original_trajectory_id"] = _remap_tid(
                    step["original_trajectory_id"], id_map, actual_tids, gen_expected
                )
            comp = step.get("compaction")
            if isinstance(comp, dict) and "compaction_trajectory_id" in comp:
                comp["compaction_trajectory_id"] = _remap_tid(
                    comp["compaction_trajectory_id"], id_map, actual_tids, gen_expected
                )
            actions = step.get("actions")
            if isinstance(actions, list):
                for act in actions:
                    if isinstance(act, dict) and "canonical" in act:
                        _remap_canonical_in_place(
                            act["canonical"], id_map, actual_tids, gen_expected
                        )
    return out


def _compare_indexed_body(
    a_trajs: dict[str, dict[str, Any]],
    a_steps: dict[tuple[str, int], dict[str, Any]],
    a_exts: dict[str, list[dict[str, Any]]],
    e_trajs: dict[str, dict[str, Any]],
    e_steps: dict[tuple[str, int], dict[str, Any]],
    e_exts: dict[str, list[dict[str, Any]]],
    *,
    absent_equals_empty_list: bool,
    rel_tol: float,
    abs_tol: float,
    allow_extensible_v1_compat: bool = False,
) -> list[str]:
    errors: list[str] = []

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
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
            if diff is not None:
                errors.append(diff)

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
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
            if diff is not None:
                errors.append(diff)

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
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
            if diff is not None:
                errors.append(diff)

    return errors


def _branch_signature(
    tid: str,
    trajs: dict[str, dict[str, Any]],
    steps: dict[tuple[str, int], dict[str, Any]],
) -> tuple[Any, ...]:
    rec = trajs[tid]
    traj = rec.get("trajectory", {})
    step_ids = sorted(sid for t, sid in steps if t == tid)
    sources = tuple(steps[(tid, sid)]["step"].get("source") for sid in step_ids)
    child_ids = traj.get("child_trajectory_ids")
    child_count = len(child_ids) if isinstance(child_ids, list) else 0
    return (
        rec.get("session_id"),
        traj.get("parent_reason"),
        traj.get("parent_event_id"),
        traj.get("parent_action_id"),
        traj.get("parent_step_id"),
        traj.get("parent_steps_excluded"),
        traj.get("trajectory_depth"),
        traj.get("step_count"),
        traj.get("first_step_id"),
        traj.get("status"),
        tuple(step_ids),
        sources,
        child_count,
    )


def _compare_body_with_alpha_equivalence(
    a_trajs: dict[str, dict[str, Any]],
    a_steps: dict[tuple[str, int], dict[str, Any]],
    a_exts: dict[str, list[dict[str, Any]]],
    e_trajs: dict[str, dict[str, Any]],
    e_steps: dict[tuple[str, int], dict[str, Any]],
    e_exts: dict[str, list[dict[str, Any]]],
    *,
    pinned: set[str],
    absent_equals_empty_list: bool,
    rel_tol: float,
    abs_tol: float,
    allow_extensible_v1_compat: bool = False,
) -> list[str]:
    actual_tids = set(a_trajs.keys())
    expected_tids = set(e_trajs.keys())

    pinned_actual = actual_tids & pinned
    pinned_expected = expected_tids & pinned
    if pinned_actual != pinned_expected:
        missing = sorted(pinned_expected - pinned_actual)
        extra = sorted(pinned_actual - pinned_expected)
        return [f"pinned trajectory_ids mismatch: missing={missing}, extra={extra}"]

    gen_actual = actual_tids - pinned
    gen_expected = expected_tids - pinned
    if len(gen_actual) != len(gen_expected):
        return [
            f"generated trajectory count mismatch: actual={sorted(gen_actual)}, "
            f"expected={sorted(gen_expected)}"
        ]

    if not gen_actual:
        return _compare_indexed_body(
            a_trajs,
            a_steps,
            a_exts,
            e_trajs,
            e_steps,
            e_exts,
            absent_equals_empty_list=absent_equals_empty_list,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
            allow_extensible_v1_compat=allow_extensible_v1_compat,
        )

    ordered_actual = sorted(
        gen_actual,
        key=lambda t: (
            a_trajs[t]["trajectory"].get("trajectory_depth", 0)
            if isinstance(a_trajs[t].get("trajectory"), dict)
            else 0,
            t,
        ),
    )

    exp_sigs = {t: _branch_signature(t, e_trajs, e_steps) for t in gen_expected}
    candidates: dict[str, list[str]] = {}
    for act_tid in ordered_actual:
        sig = _branch_signature(act_tid, a_trajs, a_steps)
        matched = sorted(t for t, esig in exp_sigs.items() if esig == sig)
        if not matched:
            return [
                f"alpha-equivalence: generated trajectory {act_tid!r} has no structurally "
                f"matching expected generated trajectory among {sorted(gen_expected)}"
            ]
        candidates[act_tid] = matched

    current_map: dict[str, str] = {p: p for p in pinned_actual}
    used_expected: set[str] = set()
    best_errors: list[str] | None = None
    max_nodes = 100_000
    visited_nodes = 0

    def _parents_compatible(act_tid: str, exp_tid: str) -> bool:
        a_traj = a_trajs[act_tid].get("trajectory", {})
        e_traj = e_trajs[exp_tid].get("trajectory", {})
        a_parent = a_traj.get("parent_trajectory_id")
        e_parent = e_traj.get("parent_trajectory_id")
        if (a_parent is None) != (e_parent is None):
            return False
        if a_parent is not None and a_parent in current_map and current_map[a_parent] != e_parent:
            return False
        a_anc = a_traj.get("ancestor_trajectory_ids")
        e_anc = e_traj.get("ancestor_trajectory_ids")
        if isinstance(a_anc, list) and isinstance(e_anc, list):
            if len(a_anc) != len(e_anc):
                return False
            for a_item, e_item in zip(a_anc, e_anc, strict=True):
                if a_item in current_map and current_map[a_item] != e_item:
                    return False
        return True

    def _evaluate_leaf() -> list[str]:
        remapped_trajs = {
            current_map[tid]: _remap_record_trajectory_ids(
                rec, current_map, actual_tids, gen_expected
            )
            for tid, rec in a_trajs.items()
        }
        remapped_steps = {
            (current_map[tid], sid): _remap_record_trajectory_ids(
                rec, current_map, actual_tids, gen_expected
            )
            for (tid, sid), rec in a_steps.items()
        }
        remapped_exts = {
            ns: [
                _remap_record_trajectory_ids(rec, current_map, actual_tids, gen_expected)
                for rec in recs
            ]
            for ns, recs in a_exts.items()
        }
        return _compare_indexed_body(
            remapped_trajs,
            remapped_steps,
            remapped_exts,
            e_trajs,
            e_steps,
            e_exts,
            absent_equals_empty_list=absent_equals_empty_list,
            rel_tol=rel_tol,
            abs_tol=abs_tol,
            allow_extensible_v1_compat=allow_extensible_v1_compat,
        )

    def _backtrack(idx: int) -> bool:
        nonlocal best_errors, visited_nodes
        visited_nodes += 1
        if visited_nodes > max_nodes:
            return False
        if idx == len(ordered_actual):
            errs = _evaluate_leaf()
            if not errs:
                return True
            if best_errors is None or len(errs) < len(best_errors):
                best_errors = errs
            return False
        act_tid = ordered_actual[idx]
        for exp_tid in candidates[act_tid]:
            if exp_tid in used_expected:
                continue
            if not _parents_compatible(act_tid, exp_tid):
                continue
            current_map[act_tid] = exp_tid
            used_expected.add(exp_tid)
            if _backtrack(idx + 1):
                return True
            used_expected.remove(exp_tid)
            del current_map[act_tid]
        return False

    if _backtrack(0):
        return []
    if best_errors:
        return [f"alpha-equivalence (no valid branch ID bijection found): {e}" for e in best_errors]
    return [
        f"alpha-equivalence: no valid 1-to-1 bijection between actual {sorted(gen_actual)} "
        f"and expected {sorted(gen_expected)}"
    ]


def compare_trajectories_documents(
    actual_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
    *,
    ignore_create_time: bool = False,
    optional_session_ids: Iterable[str] | None = None,
    pinned_trajectory_ids: Iterable[str] | None = None,
    allow_extensible_v1_compat: bool = False,
    absent_equals_empty_list: bool = True,
    rel_tol: float = DEFAULT_REL_TOL,
    abs_tol: float = DEFAULT_ABS_TOL,
) -> list[str]:
    """Compare two ATIF v2.0 ``trajectories`` NDJSON documents semantically.

    When ``pinned_trajectory_ids`` is provided, trajectory IDs outside that set are matched up
    to α-equivalence (a consistent 1-to-1 bijection across all ID references). When
    ``allow_extensible_v1_compat`` is ``True``, converter-private keys inside
    ``extensions["com.harborframework.v1"]`` outside the 10 specification-defined keys are
    allowed to differ. Returns a list of human-readable failure diagnostics (empty when equivalent).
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
        allow_extensible_v1_compat=allow_extensible_v1_compat,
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
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
            if diff is not None:
                errors.append(diff)
        elif sid in e_sessions:
            if sid not in opt_sids:
                errors.append(f"session[{sid!r}]: missing required SessionRecord")
        else:
            errors.append(f"session[{sid!r}]: unexpected SessionRecord")

    # 3-5. Trajectories, steps, and extensions (with optional α-equivalence for generated IDs).
    if pinned_trajectory_ids is not None:
        errors.extend(
            _compare_body_with_alpha_equivalence(
                a_trajs,
                a_steps,
                a_exts,
                e_trajs,
                e_steps,
                e_exts,
                pinned=set(pinned_trajectory_ids),
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
        )
    else:
        errors.extend(
            _compare_indexed_body(
                a_trajs,
                a_steps,
                a_exts,
                e_trajs,
                e_steps,
                e_exts,
                absent_equals_empty_list=absent_equals_empty_list,
                rel_tol=rel_tol,
                abs_tol=abs_tol,
                allow_extensible_v1_compat=allow_extensible_v1_compat,
            )
        )

    return errors


def assert_trajectories_semantically_equal(
    actual_records: Sequence[dict[str, Any]],
    expected_records: Sequence[dict[str, Any]],
    *,
    label: str = "",
    ignore_create_time: bool = False,
    optional_session_ids: Iterable[str] | None = None,
    pinned_trajectory_ids: Iterable[str] | None = None,
    allow_extensible_v1_compat: bool = False,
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
        pinned_trajectory_ids=pinned_trajectory_ids,
        allow_extensible_v1_compat=allow_extensible_v1_compat,
        absent_equals_empty_list=absent_equals_empty_list,
        rel_tol=rel_tol,
        abs_tol=abs_tol,
    )
    if errors:
        prefix = f"{label}: " if label else ""
        details = "\n  - ".join(errors)
        raise AssertionError(f"{prefix}semantic comparison failed:\n  - {details}")

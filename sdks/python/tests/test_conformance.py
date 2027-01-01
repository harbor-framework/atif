"""
Folder-per-case conformance runner for validation, hydration, consolidation, migration and adapters.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest

import atif
from atif import adapters
from atif.findings import Finding, Severity, has_errors
from atif.migration import _AUDIO_MEDIA_TYPE_ALIASES, _normalize_timestamp_to_utc
from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument
from tests.v2._conformance import (
    OPAQUE_OBJECT_KEYS,
    assert_trajectories_semantically_equal,
    optional_session_ids_for_events_input,
    optional_session_ids_for_trajectories_input,
    parse_ndjson,
    pinned_trajectory_ids_for_events_input,
    semantic_value_equal,
)

ValidationKind = Literal["v1_trajectory", "v2_events", "v2_trajectories"]

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFORMANCE_DIR = REPO_ROOT / "conformance"
RULES_PATH = CONFORMANCE_DIR / "rules.json"
EXAMPLES_DIR = REPO_ROOT / "spec" / "v2.0" / "examples"

_VALIDATION_SUITES: tuple[tuple[str, ValidationKind, bool, str], ...] = (
    ("v1/valid", "v1_trajectory", True, "input.json"),
    ("v1/invalid", "v1_trajectory", False, "input.json"),
    ("v2/events/valid", "v2_events", True, "input.atif-e.jsonl"),
    ("v2/events/invalid", "v2_events", False, "input.atif-e.jsonl"),
    ("v2/trajectories/valid", "v2_trajectories", True, "input.atif.jsonl"),
    ("v2/trajectories/invalid", "v2_trajectories", False, "input.atif.jsonl"),
)
_VALIDATION_KINDS: frozenset[ValidationKind] = frozenset(
    {"v1_trajectory", "v2_events", "v2_trajectories"}
)
_NEWER_V2_MINOR_RE = re.compile(r"^ATIF-v2\.([1-9][0-9]*)\Z", re.ASCII)
_OPAQUE_OBJECT_KEYS = OPAQUE_OBJECT_KEYS


def json_equal(
    left: Any,
    right: Any,
    *,
    absent_equals_empty_list: bool = False,
) -> bool:
    """Compare parsed JSON values using the shared semantic conformance comparator."""
    return semantic_value_equal(
        left,
        right,
        absent_equals_empty_list=absent_equals_empty_list,
    )


@dataclass(frozen=True, slots=True)
class _ValidationCase:
    case_id: str
    kind: ValidationKind
    expect_valid: bool
    input_path: Path
    expected_rules: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ConsolidationCase:
    case_id: str
    input_path: Path
    expected_path: Path
    expected_rules: tuple[str, ...]
    allow_invalid_input: bool
    allow_invalid_output: bool
    self_contained: bool


@dataclass(frozen=True, slots=True)
class _HydrationCase:
    case_id: str
    input_path: Path
    expected_path: Path
    recompute: bool


@dataclass(frozen=True, slots=True)
class _MigrationCase:
    case_id: str
    input_path: Path
    expected_path: Path
    refs_dir: Path | None
    expected_rules: tuple[str, ...]
    roundtrip: bool
    trajectory_id: str | None
    parent_trajectory_id: str | None


@dataclass(frozen=True, slots=True)
class _AdapterCase:
    case_id: str
    agent: str
    input_path: Path
    expected_path: Path


def _read_case_rules(case_dir: Path) -> tuple[str, ...]:
    case_json = case_dir / "case.json"
    if not case_json.is_file():
        return ()
    meta: dict[str, Any] = json.loads(case_json.read_text(encoding="utf-8"))
    return tuple(meta.get("rules", ()))


def _load_validation_cases() -> list[_ValidationCase]:
    if not RULES_PATH.is_file():
        return []
    cases: list[_ValidationCase] = []
    for rel_dir, kind, expect_valid, input_name in _VALIDATION_SUITES:
        suite_dir = CONFORMANCE_DIR / rel_dir
        if not suite_dir.is_dir():
            continue
        for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            cases.append(
                _ValidationCase(
                    case_id=f"{rel_dir}/{entry.name}",
                    kind=kind,
                    expect_valid=expect_valid,
                    input_path=entry / input_name,
                    expected_rules=_read_case_rules(entry),
                )
            )
    return cases


def _load_consolidation_cases() -> list[_ConsolidationCase]:
    if not RULES_PATH.is_file():
        return []
    suite_dir = CONFORMANCE_DIR / "v2" / "consolidation"
    if not suite_dir.is_dir():
        return []
    cases: list[_ConsolidationCase] = []
    for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        case_json = entry / "case.json"
        meta: dict[str, Any] = (
            json.loads(case_json.read_text(encoding="utf-8")) if case_json.is_file() else {}
        )
        for flag in ("allow_invalid_input", "allow_invalid_output", "self_contained"):
            raw_flag = meta.get(flag, False)
            if type(raw_flag) is not bool:
                raise AssertionError(
                    f"v2/consolidation/{entry.name}: {flag} must be bool, got {raw_flag!r}"
                )
        cases.append(
            _ConsolidationCase(
                case_id=f"v2/consolidation/{entry.name}",
                input_path=entry / "input.atif-e.jsonl",
                expected_path=entry / "expected.atif.jsonl",
                expected_rules=tuple(meta.get("rules", ())),
                allow_invalid_input=bool(meta.get("allow_invalid_input", False)),
                allow_invalid_output=bool(meta.get("allow_invalid_output", False)),
                self_contained=bool(meta.get("self_contained", False)),
            )
        )
    return cases


def _load_hydration_cases() -> list[_HydrationCase]:
    if not RULES_PATH.is_file():
        return []
    suite_dir = CONFORMANCE_DIR / "v2" / "hydration"
    if not suite_dir.is_dir():
        return []
    cases: list[_HydrationCase] = []
    for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        case_json = entry / "case.json"
        recompute = False
        if case_json.is_file():
            meta: dict[str, Any] = json.loads(case_json.read_text(encoding="utf-8"))
            raw_recompute = meta.get("recompute", False)
            if type(raw_recompute) is not bool:
                raise AssertionError(
                    f"v2/hydration/{entry.name}: recompute must be bool, got {raw_recompute!r}"
                )
            recompute = raw_recompute
        cases.append(
            _HydrationCase(
                case_id=f"v2/hydration/{entry.name}",
                input_path=entry / "input.atif.jsonl",
                expected_path=entry / "expected.atif.jsonl",
                recompute=recompute,
            )
        )
    return cases


def _is_newer_v2_minor_fixture(fixture_path: Path) -> bool:
    for line in fixture_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return False
        if (
            isinstance(obj, dict)
            and obj.get("type") == "meta"
            and isinstance(obj.get("meta"), dict)
        ):
            sv = obj["meta"].get("schema_version")
            return isinstance(sv, str) and bool(_NEWER_V2_MINOR_RE.match(sv))
        return False
    return False


def _load_migration_cases() -> list[_MigrationCase]:
    if not RULES_PATH.is_file():
        return []
    suite_dir = CONFORMANCE_DIR / "v2" / "migration"
    if not suite_dir.is_dir():
        return []
    cases: list[_MigrationCase] = []
    for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
        if entry.name == "README.md" or entry.is_symlink() or not entry.is_dir():
            continue
        case_json = entry / "case.json"
        meta: dict[str, Any] = (
            json.loads(case_json.read_text(encoding="utf-8")) if case_json.is_file() else {}
        )
        raw_rt = meta.get("roundtrip", False)
        if type(raw_rt) is not bool:
            raise AssertionError(
                f"v2/migration/{entry.name}: roundtrip must be bool, got {raw_rt!r}"
            )
        refs_candidate = entry / "refs"
        refs_dir = (
            refs_candidate
            if (refs_candidate.is_dir() and not refs_candidate.is_symlink())
            else None
        )
        cases.append(
            _MigrationCase(
                case_id=f"v2/migration/{entry.name}",
                input_path=entry / "input.json",
                expected_path=entry / "expected.atif.jsonl",
                refs_dir=refs_dir,
                expected_rules=tuple(meta.get("rules", ())),
                roundtrip=raw_rt,
                trajectory_id=meta.get("trajectory_id"),
                parent_trajectory_id=meta.get("parent_trajectory_id"),
            )
        )
    return cases


def _load_adapter_cases() -> list[_AdapterCase]:
    suite_dir = CONFORMANCE_DIR / "v2" / "adapters"
    return [
        _AdapterCase(
            case_id=f"v2/adapters/{entry.parent.name}/{entry.name}",
            agent=entry.parent.name,
            input_path=entry / "input.jsonl",
            expected_path=entry / "expected.atif.jsonl",
        )
        for entry in sorted(suite_dir.glob("*/*/"))
    ]


_V1_OPAQUE_KEYS: frozenset[str] = frozenset({"extra", "arguments", "tool_definitions"})


def normalize_v1_for_roundtrip(node: Any, *, _key: str | None = None, _opaque: bool = False) -> Any:
    """Normalize an ATIF v1.x dict per ``conformance/v2/migration/README.md``."""
    if _opaque or not isinstance(node, (dict, list)):
        return node
    if isinstance(node, list):
        return [normalize_v1_for_roundtrip(item, _key=_key, _opaque=False) for item in node]
    out: dict[str, Any] = {}
    for key, val in node.items():
        if val is None:
            continue
        if key == "is_copied_context" and val is False:
            continue
        if key in _V1_OPAQUE_KEYS:
            out[key] = val
        elif key == "timestamp" and isinstance(val, str):
            norm_ts, _ = _normalize_timestamp_to_utc(val)
            out[key] = norm_ts
        elif key == "media_type" and isinstance(val, str):
            lowered = val.strip().lower()
            out[key] = _AUDIO_MEDIA_TYPE_ALIASES.get(lowered, lowered)
        else:
            out[key] = normalize_v1_for_roundtrip(val, _key=key, _opaque=False)
    return out


def _make_refs_resolver(refs_dir: Path | None) -> Callable[[str], Any] | None:
    if refs_dir is None:
        return None
    root = refs_dir.resolve()

    def _resolve(ref: str) -> Any:
        if "/" in ref or "\\" in ref or ref in ("", ".", ".."):
            return None
        candidate = (root / ref).resolve()
        if candidate.parent == root and candidate.is_file() and not candidate.is_symlink():
            return atif.load(candidate, format="v1_trajectory")
        return None

    return _resolve


def _collect_expected_v1_segments(
    input_path: Path,
    refs_dir: Path | None,
) -> list[dict[str, Any]]:
    """Collect the ordered raw v1.x segment dicts following non-cyclic forward refs."""
    head = json.loads(input_path.read_text(encoding="utf-8"))
    segments = [head]
    if refs_dir is None:
        return segments
    root = refs_dir.resolve()
    visited_refs: set[str] = set()
    by_next_ref: dict[str, dict[str, Any]] = {}
    if isinstance(head.get("continued_trajectory_ref"), str) and head["continued_trajectory_ref"]:
        by_next_ref[head["continued_trajectory_ref"]] = head

    current = head
    while True:
        ref = current.get("continued_trajectory_ref")
        if not isinstance(ref, str) or not ref or ref in visited_refs:
            break
        if "/" in ref or "\\" in ref or ref in (".", ".."):
            break
        cand = (root / ref).resolve()
        if cand.parent != root or not cand.is_file() or cand.is_symlink():
            break
        nxt = json.loads(cand.read_text(encoding="utf-8"))
        nxt_next = nxt.get("continued_trajectory_ref")
        if isinstance(nxt_next, str) and nxt_next in by_next_ref and nxt == by_next_ref[nxt_next]:
            break
        visited_refs.add(ref)
        if isinstance(nxt_next, str) and nxt_next:
            by_next_ref[nxt_next] = nxt
        segments.append(nxt)
        current = nxt
    return segments


_VALIDATION_CASES = _load_validation_cases()
_CONSOLIDATION_CASES = _load_consolidation_cases()
_HYDRATION_CASES = _load_hydration_cases()
_MIGRATION_CASES = _load_migration_cases()
_ADAPTER_CASES = _load_adapter_cases()


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
def test_conformance_covers_all_validation_kinds_and_rules() -> None:
    """Verify folder-per-case suites cover all validation kinds and all 35 built-in rule slugs."""
    rules_doc = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    registry: dict[str, Any] = rules_doc["rules"]

    kinds_present = {case.kind for case in _VALIDATION_CASES}
    assert kinds_present == _VALIDATION_KINDS
    assert _CONSOLIDATION_CASES
    assert _HYDRATION_CASES
    assert _MIGRATION_CASES
    assert _ADAPTER_CASES

    covered_migration_rules: set[str] = set()
    for mcase in _MIGRATION_CASES:
        for slug in mcase.expected_rules:
            assert slug in registry, f"{mcase.case_id} references unregistered rule slug {slug!r}"
            assert registry[slug]["category"] == "migration", (
                f"{mcase.case_id}: rule slug {slug!r} must have category 'migration'"
            )
        covered_migration_rules.update(mcase.expected_rules)
    # `migration-lossy-downgrade` is exercised by `test_conformance_migration_lossy_downgrade`.
    covered_migration_rules.add("migration-lossy-downgrade")

    registered_migration_rules = {
        slug for slug, info in registry.items() if info["category"] == "migration"
    }
    assert len(registered_migration_rules) == 5
    assert registered_migration_rules == covered_migration_rules, (
        "Migration rules missing conformance coverage: "
        f"{sorted(registered_migration_rules - covered_migration_rules)}"
    )

    covered_consolidation_rules: set[str] = set()
    for ccase in _CONSOLIDATION_CASES:
        for slug in ccase.expected_rules:
            assert slug in registry, f"{ccase.case_id} references unregistered rule slug {slug!r}"
            assert registry[slug]["category"] == "consolidation", (
                f"{ccase.case_id}: rule slug {slug!r} must have category 'consolidation'"
            )
        covered_consolidation_rules.update(ccase.expected_rules)

    registered_consolidation_rules = {
        slug for slug, info in registry.items() if info["category"] == "consolidation"
    }
    assert len(registered_consolidation_rules) == 6
    assert registered_consolidation_rules == covered_consolidation_rules, (
        "Consolidation rules missing conformance coverage: "
        f"{sorted(registered_consolidation_rules - covered_consolidation_rules)}"
    )

    covered_rule_ids: set[str] = set()
    for case in _VALIDATION_CASES:
        if not case.expect_valid:
            assert case.expected_rules, f"{case.case_id} missing expected rules in case.json"
        for slug in case.expected_rules:
            assert slug in registry, f"{case.case_id} references unregistered rule slug {slug!r}"
        covered_rule_ids.update(case.expected_rules)

    builtin_ids = {rule.id for rule in atif.default_rules()}
    assert len(builtin_ids) == 35
    assert builtin_ids <= set(registry), (
        f"Built-in rules missing from conformance/rules.json: {sorted(builtin_ids - set(registry))}"
    )
    assert builtin_ids <= covered_rule_ids, (
        f"Built-in rules missing conformance coverage: {sorted(builtin_ids - covered_rule_ids)}"
    )


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _VALIDATION_CASES, ids=lambda c: c.case_id)
def test_conformance_validation_vector(case: _ValidationCase) -> None:
    """Every v1_trajectory, v2_events, and v2_trajectories fixture matches validity and rules."""
    expected_rule_ids = set(case.expected_rules)
    is_newer_minor = case.kind != "v1_trajectory" and _is_newer_v2_minor_fixture(case.input_path)

    for fmt_override in (None, case.kind):
        findings = atif.validate(case.input_path, format=fmt_override)
        actual_valid = not has_errors(findings)
        assert actual_valid is case.expect_valid, (
            f"{case.case_id} (format={fmt_override!r}): expected valid={case.expect_valid}, "
            f"got {actual_valid}; findings={findings}"
        )
        if expected_rule_ids:
            actual_ids = {f.rule_id for f in findings}
            assert expected_rule_ids <= actual_ids, (
                f"{case.case_id} (format={fmt_override!r}): expected rule slugs "
                f"{sorted(expected_rule_ids)} subset of {sorted(actual_ids)}; findings={findings}"
            )
        if case.expect_valid:
            if is_newer_minor:
                assert all(f.severity == Severity.INFO for f in findings), (
                    f"{case.case_id} (format={fmt_override!r}): expected INFO-only findings on "
                    f"ATIF-v2.x (x > 0), got {findings}"
                )
            if expected_rule_ids:
                unexpected_ids = {f.rule_id for f in findings} - expected_rule_ids
                assert not unexpected_ids, (
                    f"{case.case_id} (format={fmt_override!r}): unexpected findings outside "
                    f"{sorted(expected_rule_ids)}: {sorted(unexpected_ids)}; findings={findings}"
                )
            elif not is_newer_minor:
                assert findings == [], (
                    f"{case.case_id} (format={fmt_override!r}): unexpected findings on valid "
                    f"fixture: {findings}"
                )


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _CONSOLIDATION_CASES, ids=lambda c: c.case_id)
def test_conformance_consolidation_pairs_are_schema_valid(case: _ConsolidationCase) -> None:
    """Consolidation fixture pairs obey strict validation unless ``allow_invalid_*`` is set."""
    in_findings = atif.validate(case.input_path, format="v2_events")
    if case.allow_invalid_input:
        assert has_errors(in_findings), (
            f"{case.case_id}: allow_invalid_input=True but input had no validation errors"
        )
    elif "consolidation-duplicate-event-id" in case.expected_rules:
        assert not has_errors(in_findings), f"{case.case_id} input: {in_findings}"
        assert {f.rule_id for f in in_findings} == {"duplicate-event-id"}
    else:
        assert in_findings == [], f"{case.case_id} input: {in_findings}"

    out_findings = atif.validate(case.expected_path, format="v2_trajectories")
    if case.allow_invalid_output:
        assert has_errors(out_findings), (
            f"{case.case_id}: allow_invalid_output=True but expected had no validation errors"
        )
    else:
        assert out_findings == [], f"{case.case_id} expected: {out_findings}"


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _CONSOLIDATION_CASES, ids=lambda c: c.case_id)
def test_conformance_consolidation_vector(case: _ConsolidationCase) -> None:
    """Every v2/consolidation golden matches expected JSON and declared diagnostic rule slugs."""
    rules_doc = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    registry: dict[str, Any] = rules_doc["rules"]

    ev_doc = atif.load(case.input_path, format="v2_events")
    assert isinstance(ev_doc, AtifEventsDocument)

    findings: list[Finding] = []
    consolidated = atif.consolidate(
        ev_doc,
        self_contained=case.self_contained,
        on_finding=findings.append,
    )
    if case.expected_rules:
        assert {f.rule_id for f in findings} == set(case.expected_rules), (
            f"{case.case_id}: expected rules {sorted(case.expected_rules)}, got {findings}"
        )
        for finding in findings:
            assert finding.severity.value in registry[finding.rule_id]["severities"], (
                f"{case.case_id}: unexpected severity {finding.severity} for {finding.rule_id}"
            )
    else:
        assert findings == [], f"{case.case_id}: unexpected findings {findings}"

    actual_bytes = atif.dumps(consolidated)
    if not case.allow_invalid_output:
        assert atif.validate_bytes(actual_bytes, format="v2_trajectories") == []

    input_lines = parse_ndjson(case.input_path.read_text(encoding="utf-8"))
    actual_lines = parse_ndjson(actual_bytes)
    expected_lines = parse_ndjson(case.expected_path.read_text(encoding="utf-8"))
    opt_sessions = optional_session_ids_for_events_input(input_lines, expected_lines)
    pinned_tids = pinned_trajectory_ids_for_events_input(input_lines)
    assert_trajectories_semantically_equal(
        actual_lines,
        expected_lines,
        label=case.case_id,
        ignore_create_time=True,
        optional_session_ids=opt_sessions,
        pinned_trajectory_ids=pinned_tids,
    )


def test_json_equal_comparator_contract() -> None:
    """Verify key-order insensitivity, ``bool != int``, numeric equality, and empty-array rules."""
    assert json_equal({"a": 1, "b": 2}, {"b": 2.0, "a": 1})
    assert not json_equal({"errored": True, "exit_code": 0}, {"errored": 1, "exit_code": False})
    assert not json_equal([1, 2], [2, 1])
    assert json_equal(
        {"ancestor_trajectory_ids": []},
        {},
        absent_equals_empty_list=True,
    )
    assert not json_equal(
        {"ancestor_trajectory_ids": []},
        {},
        absent_equals_empty_list=False,
    )
    # Opaque JSON objects never collapse absent keys with empty lists.
    for opaque_key in sorted(_OPAQUE_OBJECT_KEYS):
        assert not json_equal(
            {opaque_key: {"items": []}},
            {opaque_key: {}},
            absent_equals_empty_list=True,
        ), opaque_key


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _HYDRATION_CASES, ids=lambda c: c.case_id)
def test_conformance_hydration_vector(case: _HydrationCase) -> None:
    """Every v2/hydration golden validates cleanly, matches expected JSON, and is idempotent."""
    in_findings = atif.validate(case.input_path, format="v2_trajectories")
    assert in_findings == [], f"{case.case_id} input: {in_findings}"

    out_findings = atif.validate(case.expected_path, format="v2_trajectories")
    assert out_findings == [], f"{case.case_id} expected: {out_findings}"

    doc = atif.load(case.input_path, format="v2_trajectories")
    assert isinstance(doc, AtifTrajectoriesDocument)

    hydrated = atif.hydrate(doc, recompute=case.recompute)
    actual_bytes = atif.dumps(hydrated)
    assert atif.validate_bytes(actual_bytes, format="v2_trajectories") == []

    input_lines = parse_ndjson(case.input_path.read_text(encoding="utf-8"))
    actual_lines = parse_ndjson(actual_bytes)
    expected_lines = parse_ndjson(case.expected_path.read_text(encoding="utf-8"))
    opt_sessions = optional_session_ids_for_trajectories_input(input_lines, expected_lines)
    assert_trajectories_semantically_equal(
        actual_lines,
        expected_lines,
        label=case.case_id,
        optional_session_ids=opt_sessions,
    )

    rehydrated = atif.hydrate(hydrated, recompute=case.recompute)
    assert atif.dumps(rehydrated) == actual_bytes, f"{case.case_id} not idempotent"


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _MIGRATION_CASES, ids=lambda c: c.case_id)
def test_conformance_migration_vector(case: _MigrationCase) -> None:
    """Every v2/migration golden upgrades cleanly, matches JSON, and round-trips when enabled."""
    rules_doc = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    registry: dict[str, Any] = rules_doc["rules"]

    assert not has_errors(atif.validate(case.input_path, format="v1_trajectory")), case.case_id
    assert not has_errors(atif.validate(case.expected_path, format="v2_trajectories")), case.case_id

    v1_traj = atif.load(case.input_path, format="v1_trajectory")
    assert isinstance(v1_traj, atif.v1.Trajectory)

    findings: list[Finding] = []
    upgraded = atif.upgrade_v1(
        v1_traj,
        trajectory_id=case.trajectory_id,
        parent_trajectory_id=case.parent_trajectory_id,
        resolver=_make_refs_resolver(case.refs_dir),
        on_finding=findings.append,
    )

    if case.expected_rules:
        assert {f.rule_id for f in findings} == set(case.expected_rules), (
            f"{case.case_id}: expected rules {sorted(case.expected_rules)}, got {findings}"
        )
        for finding in findings:
            assert finding.severity.value in registry[finding.rule_id]["severities"], (
                f"{case.case_id}: unexpected severity {finding.severity} for {finding.rule_id}"
            )
    else:
        assert findings == [], f"{case.case_id}: unexpected findings {findings}"

    assert not has_errors(atif.validate_document(upgraded)), case.case_id
    actual_bytes = atif.dumps(upgraded)
    assert not has_errors(atif.validate_bytes(actual_bytes, format="v2_trajectories")), case.case_id

    actual_lines = parse_ndjson(actual_bytes)
    expected_lines = parse_ndjson(case.expected_path.read_text(encoding="utf-8"))
    opt_sessions = {
        rec["session_id"]
        for rec in expected_lines
        if rec.get("type") == "session" and isinstance(rec.get("session_id"), str)
    }
    assert_trajectories_semantically_equal(
        actual_lines,
        expected_lines,
        label=case.case_id,
        ignore_create_time=True,
        optional_session_ids=opt_sessions,
        allow_extensible_v1_compat=True,
    )

    if case.roundtrip:
        down_findings: list[Finding] = []
        downgraded = atif.downgrade_to_v1(upgraded, on_finding=down_findings.append)
        assert down_findings == [], f"{case.case_id} unexpected downgrade findings: {down_findings}"
        expected_segments = _collect_expected_v1_segments(case.input_path, case.refs_dir)
        assert len(downgraded) == len(expected_segments), case.case_id
        for seg_idx, (actual_v1, expected_raw) in enumerate(
            zip(downgraded, expected_segments, strict=True)
        ):
            atif.v1.Trajectory.model_validate(actual_v1.model_dump(mode="python"))
            assert json_equal(
                normalize_v1_for_roundtrip(actual_v1.to_json_dict()),
                normalize_v1_for_roundtrip(expected_raw),
            ), f"{case.case_id} segment {seg_idx} round-trip mismatch"


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
def test_conformance_migration_lossy_downgrade() -> None:
    """Downgrading a native v2 reference fixture emits ``migration-lossy-downgrade`` safely."""
    ref_path = (
        CONFORMANCE_DIR / "v2" / "trajectories" / "valid" / "reference-session" / "input.atif.jsonl"
    )
    doc = atif.load(ref_path, format="v2_trajectories")
    assert isinstance(doc, AtifTrajectoriesDocument)

    findings: list[Finding] = []
    downgraded = atif.downgrade_to_v1(doc, on_finding=findings.append)
    assert len(downgraded) == 1
    assert any(
        f.rule_id == "migration-lossy-downgrade" and f.severity == Severity.WARNING
        for f in findings
    ), findings
    for traj in downgraded:
        atif.v1.Trajectory.model_validate(traj.model_dump(mode="python"))


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
@pytest.mark.parametrize("case", _ADAPTER_CASES, ids=lambda c: c.case_id)
def test_conformance_adapter_vector(case: _AdapterCase) -> None:
    """Every v2/adapters harness log converts to its golden trajectories."""
    converted = adapters.load(case.input_path, from_format=case.agent)
    assert_trajectories_semantically_equal(
        parse_ndjson(atif.dumps(converted)),
        parse_ndjson(case.expected_path.read_text(encoding="utf-8")),
        label=case.case_id,
        ignore_create_time=True,
    )


@pytest.mark.skipif(not EXAMPLES_DIR.is_dir(), reason="spec/v2.0/examples absent outside checkout")
def test_spec_v2_examples_validate_cleanly() -> None:
    """All canonical spec/v2.0/examples/*.jsonl files pass validation with zero findings."""
    example_files = sorted(EXAMPLES_DIR.glob("*.jsonl"))
    assert len(example_files) >= 2
    for path in example_files:
        findings = atif.validate(path)
        assert findings == [], f"{path.name}: {findings}"

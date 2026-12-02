"""Unified folder-per-case conformance runner for ``atif.validate()`` and ``atif.hydrate()``."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest

import atif
from atif.findings import Severity, has_errors
from atif.v2.documents import AtifTrajectoriesDocument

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
_OPAQUE_OBJECT_KEYS: frozenset[str] = frozenset(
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


def json_equal(
    left: Any,
    right: Any,
    *,
    absent_equals_empty_list: bool = False,
    _opaque: bool = False,
) -> bool:
    """Compare parsed JSON values per the ``conformance/README.md`` comparator contract.

    Ignores object key order, compares numbers by value with ``bool`` strictly distinct from
    ``int``/``float``, preserves list order, and optionally treats absent non-opaque optional
    array keys as equal to ``[]``.
    """
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        for key in left.keys() | right.keys():
            in_left = key in left
            in_right = key in right
            child_opaque = _opaque or key in _OPAQUE_OBJECT_KEYS
            if in_left and in_right:
                if not json_equal(
                    left[key],
                    right[key],
                    absent_equals_empty_list=absent_equals_empty_list,
                    _opaque=child_opaque,
                ):
                    return False
            elif absent_equals_empty_list and not _opaque:
                val = left[key] if in_left else right[key]
                if not (type(val) is list and len(val) == 0):
                    return False
            else:
                return False
        return True
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(
            json_equal(
                a,
                b,
                absent_equals_empty_list=absent_equals_empty_list,
                _opaque=_opaque,
            )
            for a, b in zip(left, right, strict=True)
        )
    return bool(left == right)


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


@dataclass(frozen=True, slots=True)
class _HydrationCase:
    case_id: str
    input_path: Path
    expected_path: Path
    recompute: bool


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
        cases.append(
            _ConsolidationCase(
                case_id=f"v2/consolidation/{entry.name}",
                input_path=entry / "input.atif-e.jsonl",
                expected_path=entry / "expected.atif.jsonl",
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


_VALIDATION_CASES = _load_validation_cases()
_CONSOLIDATION_CASES = _load_consolidation_cases()
_HYDRATION_CASES = _load_hydration_cases()


@pytest.mark.skipif(not RULES_PATH.is_file(), reason="conformance/ absent outside repo checkout")
def test_conformance_covers_all_validation_kinds_and_rules() -> None:
    """Verify folder-per-case suites cover all validation kinds and all 35 built-in rule slugs."""
    rules_doc = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    registry: dict[str, Any] = rules_doc["rules"]

    kinds_present = {case.kind for case in _VALIDATION_CASES}
    assert kinds_present == _VALIDATION_KINDS
    assert len(_CONSOLIDATION_CASES) == 3
    assert _HYDRATION_CASES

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
    """Both input (events) and expected output (trajectories) of consolidation goldens validate."""
    in_findings = atif.validate(case.input_path, format="v2_events")
    assert in_findings == [], f"{case.case_id} input: {in_findings}"

    out_findings = atif.validate(case.expected_path, format="v2_trajectories")
    assert out_findings == [], f"{case.case_id} expected: {out_findings}"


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

    actual_lines = [json.loads(line) for line in actual_bytes.decode("utf-8").splitlines() if line]
    expected_lines = [
        json.loads(line)
        for line in case.expected_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(actual_lines) == len(expected_lines), case.case_id
    for idx, (actual, expected) in enumerate(zip(actual_lines, expected_lines, strict=True), 1):
        assert json_equal(actual, expected, absent_equals_empty_list=True), (
            f"{case.case_id} line {idx}: {actual} != {expected}"
        )
        assert json_equal(actual, expected, absent_equals_empty_list=False), (
            f"{case.case_id} line {idx} (strict keys): {actual} != {expected}"
        )

    rehydrated = atif.hydrate(hydrated, recompute=case.recompute)
    assert atif.dumps(rehydrated) == actual_bytes, f"{case.case_id} not idempotent"


@pytest.mark.skipif(not EXAMPLES_DIR.is_dir(), reason="spec/v2.0/examples absent outside checkout")
def test_spec_v2_examples_validate_cleanly() -> None:
    """All canonical spec/v2.0/examples/*.jsonl files pass validation with zero findings."""
    example_files = sorted(EXAMPLES_DIR.glob("*.jsonl"))
    assert len(example_files) >= 2
    for path in example_files:
        findings = atif.validate(path)
        assert findings == [], f"{path.name}: {findings}"

"""Folder-per-case conformance runner for ``conformance/v2/reader/`` vectors."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import atif
from atif import v2

_OPTIONAL_CASE_FILES = frozenset({"case.json", "NOTES.md"})
_ALLOWED_META_KEYS = frozenset({"description", "rules", "allow_unknown_meta_fields"})
_FIXTURE_PAIRS = (
    ("input.atif-e.jsonl", "expected.atif-e.jsonl"),
    ("input.atif.jsonl", "expected.atif.jsonl"),
)


@dataclass(frozen=True, slots=True)
class _ReaderCase:
    case_id: str
    input_path: Path
    expected_path: Path
    expected_rules: tuple[str, ...]
    allow_unknown_meta_fields: bool


def _find_conformance_dir() -> Path | None:
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        return None
    candidate = parents[4] / "conformance"
    return (
        candidate
        if (candidate / "rules.json").is_file() and (candidate / "v2" / "reader").is_dir()
        else None
    )


_CONFORMANCE_DIR = _find_conformance_dir()


def _resolve_fixture_pair(case_dir: Path) -> tuple[Path, Path]:
    matched = [
        (case_dir / input_name, case_dir / expected_name)
        for input_name, expected_name in _FIXTURE_PAIRS
        if (case_dir / input_name).is_file() and (case_dir / expected_name).is_file()
    ]
    if len(matched) != 1:
        raise AssertionError(
            f"Expected exactly one matching input/expected pair in {case_dir}, found {len(matched)}"
        )
    return matched[0]


def _load_reader_cases() -> list[_ReaderCase]:
    if _CONFORMANCE_DIR is None:
        return []
    reader_dir = _CONFORMANCE_DIR / "v2" / "reader"
    cases: list[_ReaderCase] = []
    for entry in sorted(reader_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        input_path, expected_path = _resolve_fixture_pair(entry)
        case_json = entry / "case.json"
        meta: dict[str, Any] = (
            json.loads(case_json.read_text(encoding="utf-8")) if case_json.is_file() else {}
        )
        rules = tuple(meta.get("rules", ()))
        allow_unknown = bool(meta.get("allow_unknown_meta_fields", False))
        cases.append(
            _ReaderCase(
                case_id=f"v2/reader/{entry.name}",
                input_path=input_path,
                expected_path=expected_path,
                expected_rules=rules,
                allow_unknown_meta_fields=allow_unknown,
            )
        )
    return cases


def _json_equal_strict(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_json_equal_strict(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_json_equal_strict(a, b) for a, b in zip(left, right, strict=True))
    return bool(left == right)


_CASES = _load_reader_cases()


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ absent outside repo checkout",
)
def test_conformance_reader_layout_and_rules() -> None:
    """Verify ``conformance/v2/reader/`` folder-per-case layout, count, and rule slugs."""
    assert _CONFORMANCE_DIR is not None
    rules_doc = json.loads((_CONFORMANCE_DIR / "rules.json").read_text(encoding="utf-8"))
    registry: dict[str, Any] = rules_doc["rules"]

    reader_dir = _CONFORMANCE_DIR / "v2" / "reader"
    entries = sorted(reader_dir.iterdir(), key=lambda p: p.name)
    assert len(entries) == 5
    for entry in entries:
        assert not entry.is_symlink() and entry.is_dir(), (
            f"Unexpected non-directory entry in conformance/v2/reader: {entry.name}"
        )
        input_path, expected_path = _resolve_fixture_pair(entry)
        allowed_files = {input_path.name, expected_path.name, *_OPTIONAL_CASE_FILES}
        child_entries = sorted(entry.iterdir(), key=lambda p: p.name)
        for child in child_entries:
            assert not child.is_symlink() and child.is_file(), (
                f"Expected regular file in {entry}: {child.name}"
            )
        unexpected = {child.name for child in child_entries} - allowed_files
        assert not unexpected, f"Unexpected files in {entry}: {sorted(unexpected)}"

        case_json = entry / "case.json"
        if case_json.is_file():
            meta = json.loads(case_json.read_text(encoding="utf-8"))
            assert set(meta.keys()) <= _ALLOWED_META_KEYS
            for slug in meta.get("rules", ()):
                assert slug in registry, f"Unknown rule slug {slug!r} in {entry}"
                assert registry[slug]["category"] == "reader", (
                    f"Rule slug {slug!r} in {entry} must have category 'reader'"
                )


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ absent outside repo checkout",
)
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.case_id)
def test_v2_reader_conformance_vector(case: _ReaderCase) -> None:
    """Loading ``input.*`` and re-emitting via ``dumps()`` matches ``expected.*`` and rules."""
    findings: list[atif.Finding] = []
    doc = atif.load(case.input_path, on_finding=findings.append)
    assert isinstance(doc, (v2.AtifEventsDocument, v2.AtifTrajectoriesDocument))
    assert [f.rule_id for f in findings] == list(case.expected_rules), case.case_id

    if case.allow_unknown_meta_fields:
        assert doc.meta.model_extra, f"{case.case_id}: expected preserved unknown meta fields"
    else:
        assert not doc.meta.model_extra, f"{case.case_id}: unexpected unknown meta fields"

    actual_lines = [
        json.loads(line) for line in atif.dumps(doc).decode("utf-8").splitlines() if line.strip()
    ]
    expected_lines = [
        json.loads(line)
        for line in case.expected_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert len(actual_lines) == len(expected_lines), case.case_id
    for idx, (actual, expected) in enumerate(zip(actual_lines, expected_lines, strict=True), 1):
        assert _json_equal_strict(actual, expected), (
            f"{case.case_id} line {idx}: {actual} != {expected}"
        )

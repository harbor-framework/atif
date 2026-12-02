"""Legacy Harbor ``TrajectoryValidator`` checks against ``conformance/v1/``."""

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from atif.v1.validator import TrajectoryValidator

_ALLOWED_CASE_FILES = frozenset({"input.json", "case.json", "NOTES.md"})


@dataclass(frozen=True, slots=True)
class _V1Case:
    case_id: str
    input_path: Path
    expect_valid: bool


def _find_conformance_dir() -> Path | None:
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        return None
    candidate = parents[4] / "conformance"
    return (
        candidate if (candidate / "rules.json").is_file() and (candidate / "v1").is_dir() else None
    )


_CONFORMANCE_DIR = _find_conformance_dir()

# Behavior-frozen Harbor `fc76b3a` `TrajectoryValidator` does not resolve
# `subagent_trajectory_ref.trajectory_id` against `subagent_trajectories` and does
# not version-gate required `session_id` on `<= ATIF-v1.6`. The new wire-level rule
# engine (`atif.validate`) enforces both checks (`v1-invalid-subagent-ref`,
# `v1-invalid-session-id`).
_KNOWN_LEGACY_ACCEPTANCES = frozenset(
    {
        "v1/invalid/broken-v1.7-subagent-ref",
        "v1/invalid/missing-session-id-v1.6",
    }
)

# Guard against unrelated errors masking the intended model-validator diagnostic
# on migrated negative conformance fixtures.
_EXPECTED_LEGACY_ERROR_SUBSTRINGS: dict[str, tuple[str, ...]] = {
    "v1/invalid/content-part-text-missing-text": ("'text' field is required",),
    "v1/invalid/content-part-text-with-image-source": ("'source' field is not allowed",),
    "v1/invalid/content-part-image-missing-source": ("'source' field is required",),
    "v1/invalid/content-part-image-with-text": ("'text' field is not allowed",),
    "v1/invalid/content-part-audio-missing-source": ("'source' field is required",),
    "v1/invalid/content-part-audio-with-text": ("'text' field is not allowed",),
    "v1/invalid/content-part-audio-with-image-source": ("requires a AudioSource",),
    "v1/invalid/content-part-image-with-audio-source": ("requires a ImageSource",),
    "v1/invalid/content-part-text-with-audio-source": ("'source' field is not allowed",),
    "v1/invalid/llm-call-count-negative": ("llm_call_count",),
    "v1/invalid/llm-call-count-zero-with-metrics": ("metrics", "must be absent"),
    "v1/invalid/llm-call-count-zero-with-reasoning": ("reasoning_content", "must be absent"),
    "v1/invalid/subagent-non-sequential-step-id": ("step_id",),
    "v1/invalid/subagent-missing-trajectory-id": ("trajectory_id",),
    "v1/invalid/subagent-duplicate-trajectory-id": ("not unique",),
    "v1/invalid/subagent-ref-session-id-only": ("trajectory_id", "trajectory_path"),
    "v1/invalid/subagent-ref-empty": ("trajectory_id", "trajectory_path"),
}


def _load_v1_cases() -> list[_V1Case]:
    if _CONFORMANCE_DIR is None:
        return []
    cases: list[_V1Case] = []
    for bucket, expect_valid in (("valid", True), ("invalid", False)):
        suite_dir = _CONFORMANCE_DIR / "v1" / bucket
        if not suite_dir.is_dir():
            continue
        for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            cases.append(
                _V1Case(
                    case_id=f"v1/{bucket}/{entry.name}",
                    input_path=entry / "input.json",
                    expect_valid=expect_valid,
                )
            )
    return cases


_V1_CASES = _load_v1_cases()


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ directory is unavailable outside a repository checkout",
)
def test_conformance_v1_layout_has_expected_entries() -> None:
    """Verify ``conformance/v1/`` folder-per-case layout, counts, and known acceptances."""
    assert _CONFORMANCE_DIR is not None
    v1_dir = _CONFORMANCE_DIR / "v1"
    v1_entries = sorted(v1_dir.iterdir(), key=lambda p: p.name)
    assert [p.name for p in v1_entries] == ["invalid", "valid"]
    assert all(not p.is_symlink() and p.is_dir() for p in v1_entries)

    for bucket in ("valid", "invalid"):
        suite_dir = v1_dir / bucket
        for entry in sorted(suite_dir.iterdir(), key=lambda p: p.name):
            assert not entry.is_symlink() and entry.is_dir(), (
                f"Unexpected non-directory entry in conformance/v1/{bucket}: {entry.name}"
            )
            child_entries = sorted(entry.iterdir(), key=lambda p: p.name)
            child_names = {child.name for child in child_entries}
            assert "input.json" in child_names, f"Missing input.json in {entry}"
            unexpected = child_names - _ALLOWED_CASE_FILES
            assert not unexpected, f"Unexpected files in {entry}: {sorted(unexpected)}"
            for child in child_entries:
                assert not child.is_symlink() and child.is_file(), (
                    f"Expected regular file in {entry}: {child.name}"
                )

    valid_cases = [case for case in _V1_CASES if case.expect_valid]
    invalid_cases = [case for case in _V1_CASES if not case.expect_valid]
    assert len(valid_cases) == 22
    assert len(invalid_cases) == 31
    assert len(_V1_CASES) == 53

    case_ids = {case.case_id for case in _V1_CASES}
    assert case_ids >= _KNOWN_LEGACY_ACCEPTANCES
    assert case_ids >= set(_EXPECTED_LEGACY_ERROR_SUBSTRINGS)


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ directory is unavailable outside a repository checkout",
)
@pytest.mark.parametrize("case", _V1_CASES, ids=lambda c: c.case_id)
def test_conformance_v1_legacy_validator(case: _V1Case) -> None:
    """Verify legacy ``TrajectoryValidator`` matches each ``conformance/v1/`` vector
    except the explicitly documented behavior-frozen acceptances.
    """
    validator = TrajectoryValidator()
    actual_valid = validator.validate(case.input_path, validate_images=False)

    if case.case_id in _KNOWN_LEGACY_ACCEPTANCES:
        assert case.expect_valid is False
        assert actual_valid is True, (
            f"Expected behavior-frozen legacy validator to accept {case.case_id}; "
            f"got errors: {validator.errors}"
        )
        return

    assert actual_valid is case.expect_valid, (
        f"{case.case_id}: expected {case.expect_valid}, got {actual_valid} "
        f"(errors={validator.errors})"
    )

    if case.case_id in _EXPECTED_LEGACY_ERROR_SUBSTRINGS:
        joined_errors = "\n".join(validator.get_errors())
        for substring in _EXPECTED_LEGACY_ERROR_SUBSTRINGS[case.case_id]:
            assert substring in joined_errors, (
                f"{case.case_id}: expected error substring {substring!r} in "
                f"{validator.get_errors()}"
            )


def test_validator_cli_help_smoke() -> None:
    """Verify ``python -m atif.v1.validator --help`` exits cleanly."""
    proc = subprocess.run(
        [sys.executable, "-m", "atif.v1.validator", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "trajectory_file" in proc.stdout


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ directory is unavailable outside a repository checkout",
)
def test_validator_cli_minimal_v1_0_smoke() -> None:
    """Verify ``python -m atif.v1.validator`` validates ``v1/valid/minimal-v1.0/input.json``."""
    assert _CONFORMANCE_DIR is not None
    fixture = _CONFORMANCE_DIR / "v1" / "valid" / "minimal-v1.0" / "input.json"
    proc = subprocess.run(
        [sys.executable, "-m", "atif.v1.validator", str(fixture)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Trajectory is valid" in proc.stdout

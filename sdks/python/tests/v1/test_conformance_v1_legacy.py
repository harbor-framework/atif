"""Legacy Harbor ``TrajectoryValidator`` checks against ``conformance/v1/``."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from atif.v1.validator import TrajectoryValidator


def _find_conformance_dir() -> Path | None:
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        return None
    candidate = parents[4] / "conformance"
    return candidate if (candidate / "manifest.json").is_file() else None


_CONFORMANCE_DIR = _find_conformance_dir()

# Behavior-frozen Harbor `fc76b3a` `TrajectoryValidator` does not resolve
# `subagent_trajectory_ref.trajectory_id` against `subagent_trajectories`.
# The new wire-level rule engine (PR 3) enforces this check.
_KNOWN_LEGACY_ACCEPTANCES = frozenset({"v1-invalid-broken-subagent-ref"})


def _load_v1_cases() -> list[dict[str, Any]]:
    if _CONFORMANCE_DIR is None:
        return []
    manifest = json.loads((_CONFORMANCE_DIR / "manifest.json").read_text(encoding="utf-8"))
    return [case for case in manifest["cases"] if case["kind"] == "v1_trajectory"]


_V1_CASES = _load_v1_cases()


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ directory is unavailable outside a repository checkout",
)
def test_conformance_v1_manifest_has_expected_entries() -> None:
    """Verify ``conformance/manifest.json`` exposes v1 vectors and known acceptances."""
    assert len(_V1_CASES) > 0
    assert {case["id"] for case in _V1_CASES} >= _KNOWN_LEGACY_ACCEPTANCES


@pytest.mark.skipif(
    _CONFORMANCE_DIR is None,
    reason="conformance/ directory is unavailable outside a repository checkout",
)
@pytest.mark.parametrize("case", _V1_CASES, ids=lambda c: c["id"])
def test_conformance_v1_legacy_validator(case: dict[str, Any]) -> None:
    """Verify legacy ``TrajectoryValidator`` matches each ``conformance/v1/`` vector
    except the explicitly documented behavior-frozen acceptances.
    """
    assert _CONFORMANCE_DIR is not None
    case_id = case["id"]
    case_path = _CONFORMANCE_DIR / case["path"]
    validator = TrajectoryValidator()
    actual_valid = validator.validate(case_path, validate_images=False)

    if case_id in _KNOWN_LEGACY_ACCEPTANCES:
        assert case["expect_valid"] is False
        assert actual_valid is True, (
            f"Expected behavior-frozen legacy validator to accept {case_id}; "
            f"got errors: {validator.errors}"
        )
        return

    assert actual_valid is case["expect_valid"], (
        f"{case_id}: expected {case['expect_valid']}, got {actual_valid} "
        f"(errors={validator.errors})"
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
    """Verify ``python -m atif.v1.validator`` validates ``minimal-v1.0.json``."""
    assert _CONFORMANCE_DIR is not None
    fixture = _CONFORMANCE_DIR / "v1" / "valid" / "minimal-v1.0.json"
    proc = subprocess.run(
        [sys.executable, "-m", "atif.v1.validator", str(fixture)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Trajectory is valid" in proc.stdout

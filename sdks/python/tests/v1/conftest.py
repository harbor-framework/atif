"""Shared helpers for ported ATIF v1.x unit tests."""

import subprocess
import sys
from pathlib import Path


def run_validator_cli(
    trajectory_path: Path, extra_args: list[str] | None = None
) -> tuple[int, str, str]:
    """Run the legacy ATIF v1.x trajectory validator CLI on a file."""
    cmd = [
        sys.executable,
        "-m",
        "atif.v1.validator",
        str(trajectory_path),
    ]
    if extra_args:
        cmd.extend(extra_args)

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout, result.stderr

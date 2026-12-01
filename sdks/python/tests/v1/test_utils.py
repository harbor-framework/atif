"""Unit tests for ``atif.v1.utils.format_trajectory_json``."""

from pathlib import Path

from atif.v1 import Trajectory
from atif.v1.utils import format_trajectory_json


def test_format_trajectory_json_matches_golden_fixture_bytes() -> None:
    """Round-tripping Harbor's golden fixture via ``format_trajectory_json`` is byte-identical."""
    fixture = (
        Path(__file__).parent
        / "fixtures"
        / "hello-world-context-summarization-linear-history.trajectory.json"
    )
    raw = fixture.read_text(encoding="utf-8")
    trajectory = Trajectory.model_validate_json(raw)
    assert format_trajectory_json(trajectory.to_json_dict()) == raw.rstrip("\n")

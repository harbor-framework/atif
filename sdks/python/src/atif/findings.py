"""Structured diagnostic findings shared across reader, validation, consolidation, and migration."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

_SEVERITY_RANK: dict[str, int] = {
    "INFO": 1,
    "WARNING": 2,
    "ERROR": 3,
}


def _severity_rank(severity: Severity | str) -> int:
    """Return a monotonic numeric rank, normalizing case and rejecting unknown severities."""
    if isinstance(severity, Severity):
        return _SEVERITY_RANK[severity.value]
    if isinstance(severity, str):
        normalized = severity.upper()
        rank = _SEVERITY_RANK.get(normalized)
        if rank is not None:
            return rank
    raise ValueError(
        f"Unknown severity {severity!r}; expected one of 'INFO', 'WARNING', or 'ERROR'."
    )


class Severity(StrEnum):
    """Diagnostic finding severity level."""

    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"

    def rank(self) -> int:
        """Return this severity's numeric rank (``INFO=1``, ``WARNING=2``, ``ERROR=3``)."""
        return _severity_rank(self)

    def at_least(self, min_severity: Severity | str) -> bool:
        """Return ``True`` when this severity is at least as severe as ``min_severity``.

        String inputs are matched case-insensitively (via ``.upper()``). Unknown severities
        raise :class:`ValueError` (fail-closed).
        """
        return self.rank() >= _severity_rank(min_severity)


@dataclass(frozen=True, slots=True)
class Finding:
    """Immutable diagnostic emitted for document content or reader recovery events."""

    rule_id: str
    severity: Severity
    message: str
    line: int | None = None
    trajectory_id: str | None = None
    step_id: int | None = None
    action_id: str | None = None
    field_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this finding to a compact JSON-ready dict omitting ``None`` fields."""
        severity_str = (
            self.severity.value if isinstance(self.severity, Severity) else str(self.severity)
        )
        out: dict[str, Any] = {
            "rule_id": self.rule_id,
            "severity": severity_str,
            "message": self.message,
        }
        if self.line is not None:
            out["line"] = self.line
        if self.trajectory_id is not None:
            out["trajectory_id"] = self.trajectory_id
        if self.step_id is not None:
            out["step_id"] = self.step_id
        if self.action_id is not None:
            out["action_id"] = self.action_id
        if self.field_path is not None:
            out["field_path"] = self.field_path
        return out


def filter_findings(findings: Iterable[Finding], min_severity: Severity | str) -> list[Finding]:
    """Return findings whose severity is at least ``min_severity``, preserving input order.

    String inputs are matched case-insensitively; unrecognized severities raise ``ValueError``.
    """
    threshold = _severity_rank(min_severity)
    return [finding for finding in findings if _severity_rank(finding.severity) >= threshold]


def has_errors(findings: Iterable[Finding]) -> bool:
    """Return ``True`` if any finding has ``Severity.ERROR``."""
    return any(finding.severity == Severity.ERROR for finding in findings)


__all__ = [
    "Finding",
    "Severity",
    "filter_findings",
    "has_errors",
]

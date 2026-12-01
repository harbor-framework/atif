"""Python SDK for the Agent Trajectory Interchange Format (ATIF)."""

import warnings
from importlib import import_module
from typing import Any

from ._version import __version__

SCHEMA_VERSION = "ATIF-v2.0"

# Populated lazily as version-neutral helpers land in PRs 2-6.
_LAZY: dict[str, str] = {}

# Complete classification of all 17 top-level exports from PyPI `atif==1.8.0`:
# - 6 ambiguous names whose semantics differ between ATIF v1.x and v2.0
# - 11 v1-only names deprecated in favor of `atif.v1.<name>`
_AMBIGUOUS_MODELS: frozenset[str] = frozenset(
    {
        "ContentPart",
        "FinalMetrics",
        "Step",
        "Trajectory",
    }
)
_AMBIGUOUS_ALIASES: dict[str, str] = {
    "ContentPartType": "ContentPart",
    "StepSource": "Step",
}
_AMBIGUOUS: frozenset[str] = _AMBIGUOUS_MODELS | _AMBIGUOUS_ALIASES.keys()

_V1_ONLY: frozenset[str] = frozenset(
    {
        "Agent",
        "AudioMediaType",
        "AudioSource",
        "ImageMediaType",
        "ImageSource",
        "Metrics",
        "Observation",
        "ObservationResult",
        "ReasoningEffort",
        "SubagentTrajectoryRef",
        "ToolCall",
    }
)

__all__ = ["SCHEMA_VERSION", "__version__"]


def __getattr__(name: str) -> Any:
    if name in _AMBIGUOUS:
        if name in _AMBIGUOUS_MODELS:
            raise ImportError(
                f"atif.{name} was the ATIF v1 model in atif<2. "
                f"Import atif.v1.{name} or atif.v2.{name} explicitly."
            )
        owner = _AMBIGUOUS_ALIASES[name]
        raise ImportError(
            f"atif.{name} was an ATIF v1 type alias in atif==1.8.0 whose values "
            f"differ between ATIF v1 and v2. Use atif.v1.{owner} or "
            f"atif.v2.{owner} explicitly."
        )
    if name in _V1_ONLY:
        warnings.warn(
            f"atif.{name} is deprecated and will be removed in a future release; "
            f"import atif.v1.{name} instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return getattr(import_module(".v1", __name__), name)
    if name in _LAZY:
        value = getattr(import_module(_LAZY[name], __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*__all__, *_LAZY})

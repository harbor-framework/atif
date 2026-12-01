"""Python SDK for the Agent Trajectory Interchange Format (ATIF)."""

import warnings
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ._version import __version__

SCHEMA_VERSION = "ATIF-v2.0"

# Populated lazily as version-neutral helpers land in PRs 2-6.
_LAZY: dict[str, str] = {}

# Complete classification of all 17 top-level exports from PyPI `atif==1.8.0`:
# - 6 ambiguous names whose semantics differ between ATIF v1.x and v2.0
# - 11 v1-only names deprecated in favor of `atif.v1.<name>`
_AMBIGUOUS: frozenset[str] = frozenset(
    {
        "ContentPart",
        "ContentPartType",
        "FinalMetrics",
        "Step",
        "StepSource",
        "Trajectory",
    }
)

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

if TYPE_CHECKING:
    # Explicit imports for `_LAZY` version-neutral symbols will be added here
    # in PRs 2-6 so static type checkers reject typos and ambiguous v1/v2 names.
    pass
else:

    def __getattr__(name: str) -> Any:
        if name in _AMBIGUOUS:
            raise ImportError(
                f"atif.{name} was exported for ATIF v1 in atif<2 and differs between "
                f"ATIF v1 and v2. Import atif.v1.{name} or atif.v2.{name} explicitly."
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
    return sorted(
        {k for k in globals() if not (k.startswith("_") and not k.startswith("__"))}
        | set(_LAZY)
        | {"v1"}
    )

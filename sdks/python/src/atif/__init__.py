"""Python SDK for the Agent Trajectory Interchange Format (ATIF)."""

import warnings as _warnings
from importlib import import_module as _import_module
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any as _Any

from ._version import __version__

SCHEMA_VERSION = "ATIF-v2.0"

# Version-neutral helpers resolved lazily on first attribute access so `import atif`
# and `import atif.v1` stay isolated from `atif.v2` and `atif.codec`.
_LAZY: dict[str, str] = {
    "AtifDecodeError": ".errors",
    "AtifError": ".errors",
    "BlobStore": ".blobs",
    "DetectedFormat": ".codec",
    "EventWriter": ".codec",
    "Finding": ".findings",
    "LimitExceededError": ".errors",
    "MigrationError": ".errors",
    "ReadLimits": ".codec",
    "Rule": ".validation",
    "Severity": ".findings",
    "StreamConsolidator": ".consolidation",
    "TreeIndex": ".hydration",
    "UnsupportedFormatError": ".errors",
    "UnsupportedVersionError": ".errors",
    "ValidationContext": ".validation",
    "Validator": ".validation",
    "consolidate": ".consolidation",
    "default_rules": ".validation",
    "detect_format": ".codec",
    "dump": ".codec",
    "dump_record": ".codec",
    "dumps": ".codec",
    "hydrate": ".hydration",
    "hydrate_trajectory": ".hydration",
    "iter_records": ".codec",
    "load": ".codec",
    "loads": ".codec",
    "parse_record": ".codec",
    "validate": ".validation",
    "validate_bytes": ".validation",
    "validate_document": ".validation",
    "write_records": ".codec",
}

_LAZY_SUBPACKAGES: frozenset[str] = frozenset({"v1", "v2"})
_INTERNAL_SUBMODULES: frozenset[str] = frozenset(mod.lstrip(".") for mod in _LAZY.values())

# Complete classification of all 17 top-level exports from PyPI `atif==1.8.0`:
# - 7 ambiguous names whose semantics or shapes differ between ATIF v1.x and v2.0
# - 10 v1-only names deprecated in favor of `atif.v1.<name>`
_AMBIGUOUS: frozenset[str] = frozenset(
    {
        "ContentPart",
        "ContentPartType",
        "FinalMetrics",
        "ReasoningEffort",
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
        "SubagentTrajectoryRef",
        "ToolCall",
    }
)

__all__ = [
    "AtifDecodeError",
    "AtifError",
    "BlobStore",
    "DetectedFormat",
    "EventWriter",
    "Finding",
    "LimitExceededError",
    "MigrationError",
    "ReadLimits",
    "Rule",
    "SCHEMA_VERSION",
    "Severity",
    "StreamConsolidator",
    "TreeIndex",
    "UnsupportedFormatError",
    "UnsupportedVersionError",
    "ValidationContext",
    "Validator",
    "__version__",
    "consolidate",
    "default_rules",
    "detect_format",
    "dump",
    "dump_record",
    "dumps",
    "hydrate",
    "hydrate_trajectory",
    "iter_records",
    "load",
    "loads",
    "parse_record",
    "validate",
    "validate_bytes",
    "validate_document",
    "write_records",
]

if _TYPE_CHECKING:
    from . import v1 as v1
    from . import v2 as v2
    from .blobs import BlobStore
    from .codec import (
        DetectedFormat,
        EventWriter,
        ReadLimits,
        detect_format,
        dump,
        dump_record,
        dumps,
        iter_records,
        load,
        loads,
        parse_record,
        write_records,
    )
    from .consolidation import StreamConsolidator, consolidate
    from .errors import (
        AtifDecodeError,
        AtifError,
        LimitExceededError,
        MigrationError,
        UnsupportedFormatError,
        UnsupportedVersionError,
    )
    from .findings import Finding, Severity
    from .hydration import TreeIndex, hydrate, hydrate_trajectory
    from .validation import (
        Rule,
        ValidationContext,
        Validator,
        default_rules,
        validate,
        validate_bytes,
        validate_document,
    )
else:

    def __getattr__(name: str) -> _Any:
        if name in _AMBIGUOUS:
            raise ImportError(
                f"atif.{name} was exported for ATIF v1 in atif<2 and differs between "
                f"ATIF v1 and v2. Import atif.v1.{name} or atif.v2.{name} explicitly."
            )
        if name in _V1_ONLY:
            _warnings.warn(
                f"atif.{name} is deprecated and will be removed in a future release; "
                f"import atif.v1.{name} instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            return getattr(_import_module(".v1", __name__), name)
        if name in _LAZY_SUBPACKAGES:
            module = _import_module(f".{name}", __name__)
            globals()[name] = module
            return module
        if name in _LAZY:
            value = getattr(_import_module(_LAZY[name], __name__), name)
            globals()[name] = value
            return value
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(
        {
            k
            for k in globals()
            if not (k.startswith("_") and not k.startswith("__")) and k not in _INTERNAL_SUBMODULES
        }
        | set(_LAZY)
        | set(_LAZY_SUBPACKAGES)
    )

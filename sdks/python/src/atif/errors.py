"""Exception hierarchy for the ATIF Python SDK."""

from __future__ import annotations


class AtifError(Exception):
    """Base class for all ATIF SDK exceptions."""


class AtifDecodeError(AtifError):
    """Raised when an ATIF wire record or document cannot be decoded.

    When raised while reading line-oriented NDJSON input, ``line`` records the
    1-based physical line number where decoding failed. Underlying
    ``pydantic.ValidationError`` or ``json.JSONDecodeError`` instances are
    attached via standard exception chaining (``__cause__``).
    """

    def __init__(self, message: str, *, line: int | None = None) -> None:
        super().__init__(message)
        self.line: int | None = line


class UnsupportedFormatError(AtifError):
    """Raised for unrecognized documents or unsupported wrapper formats (e.g. zstd, tar)."""


class AmbiguousAdapterError(UnsupportedFormatError):
    """Raised when multiple registered harness adapters match the same input."""

    def __init__(self, message: str, *, matches: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.matches: tuple[str, ...] = matches


class UnsupportedVersionError(AtifError):
    """Raised when a document declares an unsupported ATIF major version (e.g. ``ATIF-v3+``)."""

    def __init__(self, message: str, *, schema_version: str | None = None) -> None:
        super().__init__(message)
        self.schema_version: str | None = schema_version


class LimitExceededError(AtifError):
    """Raised when input exceeds a configured :class:`~atif.codec.ReadLimits` bound."""


class MigrationError(AtifError):
    """Raised when upgrading or downgrading between ATIF major versions fails."""


class MissingExtraError(AtifError, ImportError):
    """Raised when an optional dependency extra (such as ``atif[pydantic]``) is not installed."""

    def __init__(
        self,
        *,
        package: str,
        extra: str,
        feature: str | None = None,
        hint: str | None = None,
    ) -> None:
        self.package: str = package
        self.extra: str = extra
        self.feature: str | None = feature
        scope = f" for {feature}" if feature else ""
        message = (
            f"The '{package}' package is required{scope} but is not installed. "
            f"Install it with:\n"
            f"  uv pip install 'atif[{extra}]'\n"
            f"  uv add 'atif[{extra}]'"
        )
        if hint:
            message = f"{message}\n{hint}"
        super().__init__(message)


__all__ = [
    "AmbiguousAdapterError",
    "AtifDecodeError",
    "AtifError",
    "LimitExceededError",
    "MigrationError",
    "MissingExtraError",
    "UnsupportedFormatError",
    "UnsupportedVersionError",
]

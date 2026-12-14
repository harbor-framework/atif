"""Internal helpers for optional dependency extras."""

from __future__ import annotations

import importlib

from atif.errors import MissingExtraError

_PYDANTIC_ROOTS: frozenset[str] = frozenset({"pydantic", "pydantic_core"})


def require_pydantic(feature: str | None = None) -> None:
    """Import ``pydantic`` or raise :class:`~atif.errors.MissingExtraError` if absent."""
    try:
        importlib.import_module("pydantic")
    except ModuleNotFoundError as exc:
        root = (exc.name or "").partition(".")[0]
        if root in _PYDANTIC_ROOTS:
            raise MissingExtraError(
                package="pydantic",
                extra="pydantic",
                feature=feature,
            ) from exc
        raise

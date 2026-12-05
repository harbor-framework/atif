"""Lazy typed helper for the official ``com.harborframework.v1`` round-trip extension."""

from __future__ import annotations

from typing import Annotated, Protocol

from atif.v2.primitives import Extensions, JsonObject, Role, WireInt, WireModel

V1_EXTENSION_NAMESPACE = "com.harborframework.v1"


class _HasExtensions(Protocol):
    extensions: Extensions | None


class HarborV1CompatExtension(WireModel):
    """Typed payload for ``extensions["com.harborframework.v1"]``.

    Uses ``extra="allow"`` (inherited from :class:`WireModel`) so additional round-trip
    markers defined by migration implementations survive without failing validation.
    """

    schema_version: Annotated[str | None, Role.IDENTITY] = None
    omitted_session_id: bool | None = None
    omitted_trajectory_id: bool | None = None
    llm_call_count: WireInt | None = None
    message_was_string: bool | None = None
    continued_trajectory_ref: Annotated[str | None, Role.CONTENT] = None
    subagent_trajectory_ref: list[JsonObject] | None = None
    extra: JsonObject | None = None
    tool_call_extra: JsonObject | None = None
    observation_extra: JsonObject | None = None


def get_v1_compat(obj: _HasExtensions) -> HarborV1CompatExtension | None:
    """Lazily validate and return ``obj.extensions["com.harborframework.v1"]``, or ``None``."""
    if obj.extensions is None or V1_EXTENSION_NAMESPACE not in obj.extensions:
        return None
    return HarborV1CompatExtension.model_validate(obj.extensions[V1_EXTENSION_NAMESPACE])


def set_v1_compat(obj: _HasExtensions, ext: HarborV1CompatExtension) -> None:
    """Write ``ext`` into ``obj.extensions["com.harborframework.v1"]``, omitting ``None`` fields."""
    if obj.extensions is None:
        obj.extensions = {}
    obj.extensions[V1_EXTENSION_NAMESPACE] = ext.to_json_dict()


__all__ = [
    "HarborV1CompatExtension",
    "V1_EXTENSION_NAMESPACE",
    "get_v1_compat",
    "set_v1_compat",
]

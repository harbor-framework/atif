"""ATIF v2.0 wire primitives, vocabularies, timestamps, integer validators, and redaction roles."""

from __future__ import annotations

import math
import re
from enum import StrEnum
from types import UnionType
from typing import Annotated, Any, ClassVar, Literal, Union, get_args, get_origin

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    Strict,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_serializer,
    model_validator,
)

from atif._json_utils import (
    SURROGATE_RE,
    V2_SCHEMA_VERSION_RE,
    _check_str_no_surrogate,
    assert_json_serializable,
    coerce_wire_int,
    ts_key,
)

SHA256_URN_RE = re.compile(r"^urn:sha256:[0-9a-f]{64}\Z", re.ASCII)


class Role(StrEnum):
    """Field-level redaction role metadata attached to every string field in ``atif.v2``.

    Wave 2's redactor inspects ``model_fields[name].metadata`` via :func:`field_role`
    so identity keys are spared without maintaining a hardcoded field list.
    """

    IDENTITY = "identity"
    METADATA = "metadata"
    CONTENT = "content"


def _extract_role_from_annotation(annotation: Any) -> Role | None:
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        for meta in args[1:]:
            if isinstance(meta, Role):
                return meta
        return _extract_role_from_annotation(args[0])
    if origin in (Union, UnionType, list):
        for arg in get_args(annotation):
            if arg is type(None):
                continue
            found = _extract_role_from_annotation(arg)
            if found is not None:
                return found
    return None


def field_role(model_cls: type[BaseModel], field_name: str) -> Role | None:
    """Return the declared :class:`Role` for ``field_name`` on ``model_cls``, if any."""
    field = model_cls.model_fields.get(field_name)
    if field is None:
        return None
    for meta in field.metadata:
        if isinstance(meta, Role):
            return meta
    return _extract_role_from_annotation(field.annotation)


def is_sha256_urn(value: str) -> bool:
    """Return ``True`` when ``value`` matches ``urn:sha256:<64-lowercase-hex>``."""
    return bool(SHA256_URN_RE.match(value))


def duration_ms(start: str, end: str) -> float:
    """Compute elapsed milliseconds between two RFC 3339 timestamps using nanosecond keys."""
    return (ts_key(end) - ts_key(start)) / 1e6


def _validate_timestamp(value: str) -> str:
    ts_key(value)
    return value


Timestamp = Annotated[str, Strict(), AfterValidator(_validate_timestamp)]


def _wire_int(value: Any, info: ValidationInfo) -> Any:
    return coerce_wire_int(
        value, allow_protojson_str=bool((info.context or {}).get("protojson_ints"))
    )


WireInt = Annotated[int, Strict(), BeforeValidator(_wire_int)]

_WIRE_INT_LIST_FALLBACK_ADAPTER: TypeAdapter[list[WireInt]] = TypeAdapter(list[WireInt])


def _wire_int_list(
    value: Any,
    handler: ValidatorFunctionWrapHandler,
    info: ValidationInfo,
) -> Any:
    try:
        return handler(value)
    except ValidationError:
        if isinstance(value, list):
            return _WIRE_INT_LIST_FALLBACK_ADAPTER.validate_python(value, context=info.context)
        raise


WireIntList = Annotated[
    list[Annotated[int, Strict()]],
    Strict(),
    WrapValidator(_wire_int_list),
]


_JSON_SCALAR_TYPES = (type(None), bool, int, float, str)


def assert_finite_freeform(model: WireModel, *, path: str = "$") -> None:
    """Reject non-finite floats (``NaN`` / ``±Infinity``) inside free-form dicts and extras.

    ``jiter`` accepts non-standard RFC 8259 ``NaN``/``Infinity`` tokens inside untyped
    ``dict[str, Any]`` and ``model_extra`` payloads even with ``allow_inf_nan=False``.
    """
    model_stack: list[tuple[WireModel, str]] = [(model, path)]
    freeform_stack: list[tuple[Any, str]] = []

    while model_stack:
        current, current_path = model_stack.pop()
        if current.model_extra:
            freeform_stack.append((current.model_extra, current_path))
        for field_name in type(current).model_fields:
            val = getattr(current, field_name)
            if val is None:
                continue
            val_type = type(val)
            if isinstance(val, WireModel):
                model_stack.append((val, f"{current_path}.{field_name}"))
            elif val_type is dict:
                for key, item in val.items():
                    if isinstance(item, WireModel):
                        model_stack.append((item, f"{current_path}.{field_name}.{key}"))
                    else:
                        freeform_stack.append((item, f"{current_path}.{field_name}.{key}"))
            elif val_type is list:
                for idx, item in enumerate(val):
                    if isinstance(item, WireModel):
                        model_stack.append((item, f"{current_path}.{field_name}[{idx}]"))
                    elif type(item) in (dict, list):
                        freeform_stack.append((item, f"{current_path}.{field_name}[{idx}]"))

    while freeform_stack:
        item, item_path = freeform_stack.pop()
        item_type = type(item)
        if item_type is float:
            if not math.isfinite(item):
                raise ValueError(f"Non-finite float {item!r} at {item_path}")
        elif item_type is dict:
            for key, sub in item.items():
                freeform_stack.append((sub, f"{item_path}.{key}"))
        elif item_type is list:
            for idx, sub in enumerate(item):
                freeform_stack.append((sub, f"{item_path}[{idx}]"))


def assert_model_json_serializable(model: WireModel, *, path: str = "$") -> None:
    """Validate that all fields, list elements, free-form dicts, and extras are strict JSON."""
    stack: list[tuple[WireModel, str]] = [(model, path)]
    while stack:
        current, current_path = stack.pop()
        if current.model_extra:
            assert_json_serializable(current.model_extra, path=current_path)
        for field_name in type(current).model_fields:
            val = getattr(current, field_name)
            if val is None:
                continue
            val_type = type(val)
            if val_type is str:
                _check_str_no_surrogate(val, f"{current_path}.{field_name}")
            elif val_type is float:
                if not math.isfinite(val):
                    raise ValueError(f"Non-finite float {val!r} at {current_path}.{field_name}")
            elif val_type in (bool, int):
                continue
            elif isinstance(val, WireModel):
                stack.append((val, f"{current_path}.{field_name}"))
            elif val_type is dict:
                for key, item in val.items():
                    if type(key) is not str:
                        raise TypeError(
                            f"JSON object key at {current_path}.{field_name} must be str, "
                            f"got {type(key).__name__}"
                        )
                    _check_str_no_surrogate(key, f"{current_path}.{field_name}.{key!r}")
                    if isinstance(item, WireModel):
                        stack.append((item, f"{current_path}.{field_name}.{key}"))
                    else:
                        assert_json_serializable(item, path=f"{current_path}.{field_name}.{key}")
            elif val_type is list:
                for idx, item in enumerate(val):
                    item_type = type(item)
                    if item_type in (int, bool, type(None)):
                        continue
                    if item_type is float:
                        if not math.isfinite(item):
                            raise ValueError(
                                f"Non-finite float {item!r} at {current_path}.{field_name}[{idx}]"
                            )
                    elif item_type is str:
                        _check_str_no_surrogate(item, f"{current_path}.{field_name}[{idx}]")
                    elif isinstance(item, WireModel):
                        stack.append((item, f"{current_path}.{field_name}[{idx}]"))
                    else:
                        assert_json_serializable(item, path=f"{current_path}.{field_name}[{idx}]")
            else:
                raise TypeError(
                    f"Object of type {val_type.__name__} at {current_path}.{field_name} "
                    "is not JSON serializable"
                )


class WireModel(BaseModel):
    """Base class for all ATIF v2.0 wire models.

    Configured with ``extra="allow"`` so unknown fields from future ``ATIF-v2.x`` minor
    versions round-trip intact via ``model_extra``, and ``allow_inf_nan=False`` so
    non-finite floats are rejected rather than serialized as ``null``. Strict validation
    overrides ``extra="forbid"`` per call.

    Optional list fields use ``Field(default_factory=list)`` so callers receive real lists
    in memory. Under ``exclude_none=True`` serialization, unset empty default lists are
    omitted while explicitly supplied ``[]`` values (present in ``model_fields_set``) are
    preserved (e.g. ``{"tags": []}`` or ``{"tools": []}`` clear patches).
    """

    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    _default_list_fields: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        cls._default_list_fields = frozenset(
            name
            for name, field_info in cls.model_fields.items()
            if field_info.default_factory is list
        )

    @model_validator(mode="before")
    @classmethod
    def _normalize_null_default_lists(cls, value: Any, info: ValidationInfo) -> Any:
        """In lenient Reader mode, treat explicit ``null`` on default-list fields as omitted."""
        default_lists = cls._default_list_fields
        if default_lists and isinstance(value, dict) and (info.context or {}).get("protojson_ints"):
            null_list_keys = [key for key in default_lists if key in value and value[key] is None]
            if null_list_keys:
                return {k: v for k, v in value.items() if k not in null_list_keys}
        return value

    @model_serializer(mode="wrap")
    def _serialize_wire_model(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> Any:
        """Omit unset empty ``default_factory=list`` fields when ``exclude_none=True``."""
        default_lists = type(self)._default_list_fields
        if not info.exclude_none or not default_lists:
            return handler(self)
        data = handler(self)
        if isinstance(data, dict):
            for name in default_lists - self.model_fields_set:
                if name in data and data[name] == []:
                    del data[name]
        return data

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict omitting ``None`` fields (preserving ``model_extra``).

        Note: ``exclude_none=True`` omits ``None``-valued declared and ``model_extra`` fields
        (consistent with ATIF v2.0 omitting absent optional fields), while preserving explicit
        ``null`` values inside nested plain-dict payloads (``arguments``, ``data``,
        ``extensions``) and explicit ``[]`` values on fields present in ``model_fields_set``.
        """
        assert_model_json_serializable(self)
        return self.model_dump(mode="python", exclude_none=True)

    def to_json_bytes(self) -> bytes:
        """Serialize to compact single-line UTF-8 JSON bytes omitting ``None`` fields.

        Note: ``exclude_none=True`` omits ``None``-valued declared and ``model_extra`` fields
        (consistent with ATIF v2.0 omitting absent optional fields), while preserving explicit
        ``null`` values inside nested plain-dict payloads (``arguments``, ``data``,
        ``extensions``) and explicit ``[]`` values on fields present in ``model_fields_set``.
        """
        assert_model_json_serializable(self)
        return self.model_dump_json(exclude_none=True).encode("utf-8")


# Common primitive aliases (strictly `str` / `Literal[...] | str`, never `StrEnum`,
# so new `ATIF-v2.x` vocabulary values never break Reader mode).
Sha256Urn = str
ArdUrn = str
JsonObject = dict[str, Any]
Extensions = dict[str, dict[str, Any]]

Modality = Literal["text", "image", "audio", "video", "document"] | str
DocumentType = Literal["events", "trajectories"] | str
AtifRecordType = Literal["meta", "event", "session", "trajectory", "step", "extension"] | str
TrajectoryLineageReason = (
    Literal[
        "subagent",
        "fork",
        "rewind",
        "retry",
        "candidate",
        "compaction",
        "continuation",
        "other",
    ]
    | str
)
TrajectoryStatus = (
    Literal["running", "completed", "failed", "cancelled", "max_steps", "context_limit"] | str
)
StepSource = Literal["system", "user", "agent"] | str
StopReason = (
    Literal[
        "completed",
        "tools",
        "cancelled",
        "max_tokens",
        "context_limit",
        "timed_out",
        "errored",
        "refused",
    ]
    | str
)
ActionExecutor = Literal["client", "environment", "provider", "external"] | str
ActionType = Literal["tool", "system", "user_interaction", "policy", "internal"] | str
CostSource = Literal["reported", "estimated"] | str
ContentPartType = (
    Literal["text", "reasoning", "data", "image", "audio", "video", "document", "action"] | str
)
OutputContentPartType = (
    Literal["text", "reasoning", "data", "image", "audio", "video", "document"] | str
)
TruncationStrategy = Literal["head", "tail", "head_tail"] | str
RedactionStrategy = Literal["omitted", "masked", "hashed"] | str
RedactionReason = Literal["pii", "secret", "policy", "other"] | str
FileScope = Literal["workspace", "computer", "memory", "session", "scratch", "artifact"] | str
ApprovalDecision = Literal["approved", "rejected", "timeout"] | str
ApprovalAuthority = Literal["user", "agent", "policy"] | str
CompactionTrigger = (
    Literal["limit", "manual", "agent", "subagent_handoff", "pruning", "injection"] | str
)
CompactionBoundary = Literal["replace", "truncate", "append"] | str
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | str
McpTransport = Literal["stdio", "sse", "streamable_http", "in_process"] | str
VcsSystem = Literal["git", "jj", "hg", "perforce", "other"] | str
EventBranchReason = Literal["rewind", "retry"] | str
SyntheticContextSource = Literal["system", "environment", "event"] | str
FileWriteOperation = Literal["create", "edit", "append"] | str

__all__ = [
    "ActionExecutor",
    "ActionType",
    "ApprovalAuthority",
    "ApprovalDecision",
    "ArdUrn",
    "AtifRecordType",
    "CompactionBoundary",
    "CompactionTrigger",
    "ContentPartType",
    "CostSource",
    "DocumentType",
    "EventBranchReason",
    "Extensions",
    "FileScope",
    "FileWriteOperation",
    "JsonObject",
    "McpTransport",
    "Modality",
    "OutputContentPartType",
    "ReasoningEffort",
    "RedactionReason",
    "RedactionStrategy",
    "Role",
    "SHA256_URN_RE",
    "SURROGATE_RE",
    "Sha256Urn",
    "StepSource",
    "StopReason",
    "SyntheticContextSource",
    "Timestamp",
    "TrajectoryLineageReason",
    "TrajectoryStatus",
    "TruncationStrategy",
    "V2_SCHEMA_VERSION_RE",
    "VcsSystem",
    "WireInt",
    "WireIntList",
    "WireModel",
    "assert_finite_freeform",
    "assert_json_serializable",
    "assert_model_json_serializable",
    "duration_ms",
    "field_role",
    "is_sha256_urn",
    "ts_key",
]

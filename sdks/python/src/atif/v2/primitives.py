"""ATIF v2.0 wire primitives, vocabularies, timestamps, integer validators, and redaction roles."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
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

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NANOS_PER_SECOND = 1_000_000_000
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MAX_SAFE_FLOAT_INT = 2**53

V2_SCHEMA_VERSION_RE = re.compile(r"^ATIF-v2\.(0|[1-9][0-9]*)\Z", re.ASCII)
SHA256_URN_RE = re.compile(r"^urn:sha256:[0-9a-f]{64}\Z", re.ASCII)
SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_TS_RE = re.compile(
    r"(\d{4}-\d\d-\d\d)[Tt](\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?([Zz]|[+-]\d\d:\d\d)\Z",
    re.ASCII,
)
_DEC_INT_RE = re.compile(r"(0|-?[1-9][0-9]*)\Z", re.ASCII)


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


def ts_key(value: str) -> int:
    """Convert an RFC 3339 timestamp string into exact integer nanoseconds since the Unix epoch.

    Supports RFC 3339 §5.6 lowercase ``t``/``z`` delimiters, up to 9 fractional digits without
    floating-point rounding, and UTC leap second ``23:59:60`` (mapped to POSIX ``sec_59 + 1``
    seconds plus fractional nanoseconds, matching POSIX/Go monotonic sub-second ordering within
    the leap second). Rejects space separators, basic ISO 8601, naive timestamps, non-UTC-23:59
    leap seconds, trailing newlines, and non-ASCII digits.
    """
    if type(value) is not str:
        raise ValueError(f"RFC 3339 timestamp must be a str, got {type(value).__name__}")
    match = _TS_RE.match(value)
    if match is None:
        raise ValueError(f"not an RFC 3339 timestamp: {value!r}")
    date_part, hh_s, mm_s, ss_s, frac, tz_raw = match.groups()
    offset = "+00:00" if tz_raw in ("Z", "z") else tz_raw
    nanos = int((frac or "").ljust(9, "0") or 0)

    if ss_s == "60":
        base_59 = datetime.fromisoformat(f"{date_part}T{hh_s}:{mm_s}:59{offset}")
        utc_59 = base_59.astimezone(UTC)
        if utc_59.hour != 23 or utc_59.minute != 59:
            raise ValueError(f"invalid leap second timestamp (must be UTC 23:59:60): {value!r}")
        delta = base_59 - _EPOCH
        whole_seconds = delta.days * 86_400 + delta.seconds + 1
        return whole_seconds * _NANOS_PER_SECOND + nanos

    base = datetime.fromisoformat(f"{date_part}T{hh_s}:{mm_s}:{ss_s}{offset}")
    delta = base - _EPOCH
    whole_seconds = delta.days * 86_400 + delta.seconds
    return whole_seconds * _NANOS_PER_SECOND + nanos


def duration_ms(start: str, end: str) -> float:
    """Compute elapsed milliseconds between two RFC 3339 timestamps using nanosecond keys."""
    return (ts_key(end) - ts_key(start)) / 1e6


def _validate_timestamp(value: str) -> str:
    ts_key(value)
    return value


Timestamp = Annotated[str, Strict(), AfterValidator(_validate_timestamp)]


def _wire_int(value: Any, info: ValidationInfo) -> Any:
    if type(value) is int:
        return value
    if (
        type(value) is float
        and math.isfinite(value)
        and value.is_integer()
        and abs(value) < _MAX_SAFE_FLOAT_INT
    ):
        return int(value)
    if (
        type(value) is str
        and (info.context or {}).get("protojson_ints")
        and _DEC_INT_RE.match(value)
    ):
        parsed = int(value)
        return parsed if _INT64_MIN <= parsed <= _INT64_MAX else value
    return value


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


def _check_str_no_surrogate(value: str, path: str) -> None:
    if SURROGATE_RE.search(value):
        raise ValueError(f"Lone UTF-16 surrogate at {path} cannot be encoded as UTF-8 JSON")


def assert_json_serializable(value: Any, *, path: str = "$") -> None:
    """Verify that ``value`` contains only plain JSON types, finite floats, and valid UTF-8.

    Pydantic's ``model_dump_json()`` silently converts objects like ``Path``, ``set``,
    ``tuple``, and ``datetime`` inside ``dict[str, Any]`` fields, and raises
    ``PydanticSerializationError`` on lone surrogates. Calling this helper fails loudly
    with ``TypeError`` (non-JSON objects/keys) or ``ValueError`` (non-finite floats or
    lone UTF-16 surrogates).
    """
    stack: list[tuple[Any, str]] = [(value, path)]
    while stack:
        current, current_path = stack.pop()
        val_type = type(current)
        if val_type is str:
            _check_str_no_surrogate(current, current_path)
            continue
        if val_type is float:
            if not math.isfinite(current):
                raise ValueError(f"Non-finite float {current!r} at {current_path}")
            continue
        if val_type in (type(None), bool, int):
            continue
        if val_type is dict:
            for key, item in current.items():
                if type(key) is not str:
                    raise TypeError(
                        f"JSON object key at {current_path} must be str, got {type(key).__name__}"
                    )
                _check_str_no_surrogate(key, f"{current_path}.{key!r}")
                stack.append((item, f"{current_path}.{key}"))
            continue
        if val_type is list:
            for idx, item in enumerate(current):
                stack.append((item, f"{current_path}[{idx}]"))
            continue
        raise TypeError(
            f"Object of type {val_type.__name__} at {current_path} is not JSON serializable"
        )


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

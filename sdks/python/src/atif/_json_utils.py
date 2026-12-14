"""Pure-stdlib JSON, timestamp, and wire-header helpers shared without Pydantic."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NANOS_PER_SECOND = 1_000_000_000
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MAX_SAFE_FLOAT_INT = 2**53

V2_SCHEMA_VERSION_RE = re.compile(r"^ATIF-v2\.(0|[1-9][0-9]*)\Z", re.ASCII)
SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_TS_RE = re.compile(
    r"(\d{4}-\d\d-\d\d)[Tt](\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?([Zz]|[+-]\d\d:\d\d)\Z",
    re.ASCII,
)
_DEC_INT_RE = re.compile(r"(0|-?[1-9][0-9]*)\Z", re.ASCII)

KNOWN_RECORD_TYPES: frozenset[str] = frozenset(
    {"meta", "event", "session", "trajectory", "step", "extension"}
)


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


def coerce_wire_int(value: Any, *, allow_protojson_str: bool) -> Any:
    """Coerce exact safe-integral floats (and optional protojson int64 strings) to ``int``."""
    if type(value) is int:
        return value
    if (
        type(value) is float
        and math.isfinite(value)
        and value.is_integer()
        and abs(value) < _MAX_SAFE_FLOAT_INT
    ):
        return int(value)
    if type(value) is str and allow_protojson_str and _DEC_INT_RE.match(value):
        parsed = int(value)
        return parsed if _INT64_MIN <= parsed <= _INT64_MAX else value
    return value


def _check_str_no_surrogate(value: str, path: str) -> None:
    if SURROGATE_RE.search(value):
        raise ValueError(f"Lone UTF-16 surrogate at {path} cannot be encoded as UTF-8 JSON")


def _scan_json_serializable(value: Any, *, path: str, allow_mapping: bool) -> bool:
    """Validate strict JSON types iteratively; return ``True`` if a non-dict ``Mapping`` is seen."""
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
        if allow_mapping and isinstance(current, Mapping):
            return True
        raise TypeError(
            f"Object of type {val_type.__name__} at {current_path} is not JSON serializable"
        )
    return False


def _materialize_json_mappings(value: Any, *, path: str) -> Any:
    """Validate strict JSON types and convert any nested ``Mapping`` values into plain ``dict``s."""
    sentinel: list[Any] = [None]
    stack: list[tuple[Any, Any, Any, str]] = [(sentinel, 0, value, path)]
    while stack:
        parent, slot, current, current_path = stack.pop()
        val_type = type(current)
        if val_type is str:
            _check_str_no_surrogate(current, current_path)
            parent[slot] = current
        elif val_type is float:
            if not math.isfinite(current):
                raise ValueError(f"Non-finite float {current!r} at {current_path}")
            parent[slot] = current
        elif val_type in (type(None), bool, int):
            parent[slot] = current
        elif val_type is dict or isinstance(current, Mapping):
            out_dict: dict[str, Any] = {}
            parent[slot] = out_dict
            for key, item in current.items():
                if type(key) is not str:
                    raise TypeError(
                        f"JSON object key at {current_path} must be str, got {type(key).__name__}"
                    )
                _check_str_no_surrogate(key, f"{current_path}.{key!r}")
                out_dict[key] = None
                stack.append((out_dict, key, item, f"{current_path}.{key}"))
        elif val_type is list:
            out_list: list[Any] = [None] * len(current)
            parent[slot] = out_list
            for idx, item in enumerate(current):
                stack.append((out_list, idx, item, f"{current_path}[{idx}]"))
        else:
            raise TypeError(
                f"Object of type {val_type.__name__} at {current_path} is not JSON serializable"
            )
    return sentinel[0]


def assert_json_serializable(value: Any, *, path: str = "$") -> None:
    """Verify that ``value`` contains only plain JSON types, finite floats, and valid UTF-8.

    Pydantic's ``model_dump_json()`` silently converts objects like ``Path``, ``set``,
    ``tuple``, and ``datetime`` inside ``dict[str, Any]`` fields, and raises
    ``PydanticSerializationError`` on lone surrogates. Calling this helper fails loudly
    with ``TypeError`` (non-JSON objects/keys) or ``ValueError`` (non-finite floats or
    lone UTF-16 surrogates).
    """
    _scan_json_serializable(value, path=path, allow_mapping=False)


def prepare_raw_json(value: Any, *, path: str = "$") -> Any:
    """Validate strict JSON types (accepting read-only ``Mapping``s) for ``json.dumps``.

    Returns ``value`` without copying when every mapping is already a plain ``dict``;
    otherwise returns a copy with ``Mapping`` instances converted to plain ``dict``s.
    """
    if _scan_json_serializable(value, path=path, allow_mapping=True):
        return _materialize_json_mappings(value, path=path)
    return value

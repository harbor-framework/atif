# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""OTLP/JSON value normalization, budget accounting, and size approximation."""

from __future__ import annotations

import base64
import binascii
import json
import math
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present, safe_float, safe_optional_int
from atif.adapters._common.normalize import is_ascii_digits, parse_optional_bool

from .limits import MAX_ID_BYTES, MAX_ID_CHARS, SCALAR_COST_BYTES, Budget, OtlpLimitError

_NON_FINITE_STRS = frozenset({"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})


def safe_optional_float(val: Any) -> float | None:
    """Parses a finite float, returning `None` for booleans, NaN/Inf, blanks, or invalid values."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    sentinel = -9.9e300
    parsed = safe_float(val, default=sentinel)
    return None if parsed == sentinel or not math.isfinite(parsed) else parsed


def normalize_id(raw: Any, expected_bytes: int | None = None) -> str:
    """Normalizes hex, base64, or raw bytes trace/span IDs to lowercase hex.

    Raises `ValueError` for ids longer than `MAX_ID_BYTES` raw bytes or
    `MAX_ID_CHARS` characters.
    """
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)) and len(raw) > MAX_ID_BYTES:
        raise ValueError(f"Malformed OTLP trace/span id (longer than {MAX_ID_BYTES} bytes)")
    if isinstance(raw, str) and len(raw.strip()) > MAX_ID_CHARS:
        raise ValueError(f"Malformed OTLP trace/span id (longer than {MAX_ID_CHARS} characters)")
    if isinstance(raw, (bytes, bytearray)):
        hex_str = bytes(raw).hex()
        return "" if set(hex_str) <= {"0"} else hex_str
    s = str(raw).strip()
    if len(s) > MAX_ID_CHARS:
        raise ValueError(f"Malformed OTLP trace/span id (longer than {MAX_ID_CHARS} characters)")
    if not s:
        return ""
    lower = s.lower()
    if all(c in "0123456789abcdef" for c in lower) and (
        expected_bytes is None or len(lower) in (expected_bytes * 2, 16, 32)
    ):
        return "" if set(lower) <= {"0"} else lower
    try:
        padded = s + "=" * (-len(s) % 4)
        decoded = base64.b64decode(padded, validate=True)
        if expected_bytes is None or len(decoded) == expected_bytes or len(decoded) in (8, 16):
            hex_str = decoded.hex()
            return "" if set(hex_str) <= {"0"} else hex_str
    except (binascii.Error, ValueError):
        pass
    return "" if set(lower) <= {"0"} else lower


def charge_native(val: Any, budget: Budget, depth: int) -> Any:
    """Charges an already-native value (returned unchanged) to `budget`."""
    stack: list[tuple[Any, int]] = [(val, depth)]
    while stack:
        item, item_depth = stack.pop()
        if isinstance(item, (str, bytes, bytearray, memoryview)):
            budget.take_bytes(len(item))
        elif isinstance(item, (list, tuple)):
            budget.check_depth(item_depth)
            budget.take_values(len(item))
            cost = SCALAR_COST_BYTES
            for child in item:
                if isinstance(child, str):
                    cost += len(child)
                elif child is None:
                    continue
                elif isinstance(child, (int, float)):
                    cost += SCALAR_COST_BYTES
                elif isinstance(child, (list, tuple, dict, bytes, bytearray, memoryview, Mapping)):
                    stack.append((child, item_depth + 1))
                else:
                    cost += SCALAR_COST_BYTES
            budget.take_bytes(cost)
        elif isinstance(item, Mapping):
            budget.check_depth(item_depth)
            budget.take_values(len(item))
            budget.take_bytes(SCALAR_COST_BYTES)
            for key, child in item.items():
                budget.take_bytes(len(key) if isinstance(key, str) else SCALAR_COST_BYTES)
                stack.append((child, item_depth + 1))
        elif item is not None:
            budget.take_bytes(SCALAR_COST_BYTES)
    return val


_SCALAR_TYPES = frozenset({int, float, bool, type(None)})
_SEQ_TYPES = frozenset({list, tuple})


def _leaf_size(val: Any, sizes: dict[int, int]) -> int:
    t = type(val)
    if t is str:
        return len(val)
    if t is dict or t in _SEQ_TYPES:
        return sizes.get(id(val), 0)
    if t in _SCALAR_TYPES:
        return SCALAR_COST_BYTES
    if isinstance(val, (bytes, bytearray, memoryview)):
        return len(val)
    return sizes.get(id(val), 0) if isinstance(val, Mapping) else SCALAR_COST_BYTES


def approx_serialized_size(*roots: Any) -> int:
    """Approximates the serialised size of `roots` in O(distinct containers) time."""
    sizes: dict[int, int] = {}
    seen: set[int] = set()
    scalar = SCALAR_COST_BYTES
    stack: list[tuple[Any, int]] = []
    for r in roots:
        rt = type(r)
        if rt is dict or rt in _SEQ_TYPES or isinstance(r, Mapping):
            stack.append((r, 0))
    while stack:
        node, done = stack.pop()
        nid = id(node)
        is_map = type(node) is dict or type(node) not in _SEQ_TYPES
        children = node.values() if is_map else node
        if done:
            total = scalar + (
                sum(len(k) if type(k) is str else scalar for k in node) if is_map else 0
            )
            for val in children:
                vt = type(val)
                if vt is str:
                    total += len(val)
                elif vt is dict or vt is list:
                    total += sizes.get(id(val), 0)
                else:
                    total += scalar if vt in _SCALAR_TYPES else _leaf_size(val, sizes)
            sizes[nid] = total
            continue
        if nid in seen:
            continue
        seen.add(nid)
        stack.append((node, 1))
        for c in children:
            ct = type(c)
            if (
                ct is dict or ct in _SEQ_TYPES or (ct is not str and isinstance(c, Mapping))
            ) and id(c) not in seen:
                stack.append((c, 0))
    return sum(_leaf_size(r, sizes) for r in roots if r is not None)


def _unwrap_bytes_value(raw_b: Any, budget: Budget, depth: int) -> Any:
    if isinstance(raw_b, str):
        try:
            decoded = base64.b64decode(raw_b, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            decoded = raw_b
        budget.take_bytes(len(decoded))
        return decoded
    return charge_native(raw_b, budget, depth + 1)


def _unwrap_scalar_any_value(
    val: Mapping[str, Any], budget: Budget, depth: int
) -> tuple[bool, Any]:
    if "stringValue" in val or "string_value" in val:
        raw_str = first_present(val, "stringValue", "string_value")
        return True, charge_native(raw_str, budget, depth + 1)
    if "boolValue" in val or "bool_value" in val:
        budget.take_bytes(SCALAR_COST_BYTES)
        raw_bool = first_present(val, "boolValue", "bool_value")
        parsed_bool = parse_optional_bool(raw_bool)
        return True, parsed_bool if parsed_bool is not None else bool(raw_bool)
    if "intValue" in val or "int_value" in val:
        raw_int = first_present(val, "intValue", "int_value")
        parsed_int = safe_optional_int(raw_int)
        return True, charge_native(
            parsed_int if parsed_int is not None else raw_int, budget, depth + 1
        )
    if "doubleValue" in val or "double_value" in val:
        raw_dbl = first_present(val, "doubleValue", "double_value")
        parsed_flt = safe_optional_float(raw_dbl)
        if parsed_flt is not None:
            return True, charge_native(parsed_flt, budget, depth + 1)
        if (isinstance(raw_dbl, float) and not math.isfinite(raw_dbl)) or (
            isinstance(raw_dbl, str) and raw_dbl.strip().lower() in _NON_FINITE_STRS
        ):
            budget.take_bytes(SCALAR_COST_BYTES)
            return True, None
        return True, charge_native(raw_dbl, budget, depth + 1)
    if "bytesValue" in val or "bytes_value" in val:
        return True, _unwrap_bytes_value(
            first_present(val, "bytesValue", "bytes_value"), budget, depth
        )
    return False, None


def unwrap_any_value(val: Any, budget: Budget | None = None, depth: int = 1) -> Any:
    """Unwraps OTLP JSON `AnyValue` dicts into native Python objects."""
    budget = budget or Budget()
    if not isinstance(val, Mapping):
        return charge_native(val, budget, depth)
    budget.check_depth(depth)
    handled, scalar = _unwrap_scalar_any_value(val, budget, depth)
    if handled:
        return scalar
    if "arrayValue" in val or "array_value" in val:
        arr = first_present(val, "arrayValue", "array_value")
        if isinstance(arr, Mapping):
            arr = arr.get("values") or []
        if isinstance(arr, list):
            budget.take_values(len(arr))
            budget.take_bytes(SCALAR_COST_BYTES)
            return [unwrap_any_value(item, budget, depth + 1) for item in arr]
    if "kvlistValue" in val or "kvlist_value" in val:
        kvl = first_present(val, "kvlistValue", "kvlist_value")
        if isinstance(kvl, Mapping):
            return normalize_kvlist(kvl.get("values") or [], budget, depth + 1)
        if isinstance(kvl, list):
            return normalize_kvlist(kvl, budget, depth + 1)
    budget.take_values(len(val))
    budget.take_bytes(SCALAR_COST_BYTES)
    out: dict[str, Any] = {}
    for k, v in val.items():
        key = str(k)
        budget.take_bytes(len(key))
        out[key] = unwrap_any_value(v, budget, depth + 1)
    return out


def normalize_kvlist(
    raw_attrs: Any, budget: Budget, depth: int, *, already_native: bool = False
) -> dict[str, Any]:
    """Converts a nested `kvlistValue` (`[{key, value}]` or dict) at `depth`."""
    if isinstance(raw_attrs, Mapping):
        budget.take_values(len(raw_attrs))
        out: dict[str, Any] = {}
        for k, v in raw_attrs.items():
            key = str(k)
            budget.take_bytes(len(key))
            out[key] = (
                charge_native(v, budget, depth)
                if already_native
                else unwrap_any_value(v, budget, depth)
            )
        return out
    if isinstance(raw_attrs, list):
        budget.take_values(len(raw_attrs))
        out = {}
        for item in raw_attrs:
            if isinstance(item, Mapping):
                key = str(item.get("key") or "")
                if key:
                    budget.take_bytes(len(key))
                    raw_v = item.get("value")
                    out[key] = (
                        charge_native(raw_v, budget, depth)
                        if already_native
                        else unwrap_any_value(raw_v, budget, depth)
                    )
        return out
    return {}


def normalize_attributes(
    raw_attrs: Any, budget: Budget | None = None, *, already_native: bool = False
) -> dict[str, Any]:
    """Converts OTLP `[{key, value}]` arrays or dicts into flat key->value dicts."""
    budget = budget or Budget()
    if isinstance(raw_attrs, (Mapping, list)):
        budget.check_attribute_count(len(raw_attrs))
    return normalize_kvlist(raw_attrs, budget, 1, already_native=already_native)


def normalize_shared_attributes(
    raw_attrs: Any, budget: Budget, *, already_native: bool = False
) -> tuple[dict[str, Any], int, int]:
    """Normalises resource or scope attributes and returns `(attrs, value_cost, byte_cost)`."""
    values_before = budget.values
    bytes_before = budget.value_bytes
    attrs = normalize_attributes(raw_attrs, budget, already_native=already_native)
    return attrs, budget.values - values_before, budget.value_bytes - bytes_before


def parse_nano_int(raw: Any) -> int:
    """Parses non-negative unix timestamps in nanoseconds safely to `int`."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return 0
    try:
        if isinstance(raw, int):
            return max(raw, 0)
        if isinstance(raw, float):
            return int(raw) if math.isfinite(raw) and raw >= 0 else 0
        s = str(raw).strip()
        if is_ascii_digits(s):
            return int(s)
        if "." in s:
            whole, frac = s.split(".", 1)
            if is_ascii_digits(whole) and (not frac or is_ascii_digits(frac)):
                return int(whole)
        val = int(s)
        return max(val, 0)
    except (ValueError, OverflowError):
        return 0


def is_protobuf_payload(payload: bytes | bytearray, content_type: str | None) -> bool:
    """Heuristically determines whether `payload` is binary protobuf vs JSON."""
    if content_type:
        ct = content_type.split(";")[0].strip().lower()
        if "protobuf" in ct or ct == "application/octet-stream":
            return True
        if "json" in ct:
            return False
    raw = bytes(payload)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return not raw.lstrip().startswith((b"{", b"["))


def load_json_object(text: str | bytes, what: str) -> Mapping[str, Any]:
    """Parses `text` into a JSON object mapping, mapping deep nesting to `OtlpLimitError`."""
    if isinstance(text, (bytes, bytearray)):
        raw_bytes = bytes(text)
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
        clean: str | bytes = raw_bytes
    else:
        clean = text.lstrip("\ufeff")
    try:
        parsed = json.loads(clean)
    except RecursionError as exc:
        raise OtlpLimitError(f"OTLP {what} payload JSON nesting is too deep") from exc
    if not isinstance(parsed, Mapping):
        raise TypeError(f"Expected JSON object for OTLP {what} payload")
    return parsed

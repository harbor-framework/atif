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

"""Lenient truncated-JSON salvage, `gcp.label.*` attribute lookup, and envelope unwrapping."""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_MAX_SALVAGE_ATTEMPTS = 64
_MAX_SALVAGE_DEPTH = 64
_EMPTY_JSON_LITERALS = frozenset({"", "{}", "[]", "null", "n/a", '""'})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _sanitize_str(text: str) -> str:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        return text.encode("utf-8", errors="replace").decode("utf-8")
    return text


def sanitize_json_value(val: Any) -> Any:
    """Strip lone UTF-16 surrogates and non-finite floats recursively."""
    if isinstance(val, str):
        return _sanitize_str(val)
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, list):
        return [sanitize_json_value(x) for x in val]
    if isinstance(val, Mapping):
        return {
            _sanitize_str(str(k)): sanitize_json_value(v)
            for k, v in val.items()
            if not (isinstance(v, float) and not math.isfinite(v))
        }
    return val


def loads_strict_json(text: str) -> Any:
    """Parse JSON rejecting NaN/Infinity and stripping any lone UTF-16 surrogates."""
    return sanitize_json_value(json.loads(text, parse_constant=_reject_non_finite))


def parse_json_strict_safe(val: Any) -> Any:
    """Parse a JSON string rejecting non-finite constants and lone surrogates."""
    if not isinstance(val, str):
        return sanitize_json_value(val)
    s = val.strip()
    if not s:
        return _sanitize_str(val)
    try:
        return loads_strict_json(s)
    except (ValueError, TypeError, RecursionError):
        return _sanitize_str(val)


def is_empty_json_literal(text: str) -> bool:
    """Returns True when `text` is blank or a placeholder empty-JSON literal."""
    return text.strip().lower() in _EMPTY_JSON_LITERALS


@dataclass(frozen=True)
class DecodedPayload:
    """Result of decoding a JSON attribute payload that may have been truncated by an exporter."""

    value: Any
    truncated: bool = False


def attr_get(attrs: Mapping[str, Any], key: str) -> Any:
    """Looks up `key` in `attrs`, falling back to `gcp.label.<key>` (Cloud Logging OTLP)."""
    val = attrs.get(key)
    if val is not None:
        return val
    if not key.startswith("gcp.label."):
        prefixed = f"gcp.label.{key}"
        pval = attrs.get(prefixed)
        if pval is not None:
            return pval
    return None


def attr_str(attrs: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    """Extracts the first trimmed non-empty string attribute across `keys`.

    Returns:
        The stripped string value, or None when none of `keys` yields a non-empty string.
    """
    for key in keys:
        val = attr_get(attrs, key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
    return None


def attr_int(attrs: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    """Extracts the first integer attribute across `keys` (ignoring booleans)."""
    for key in keys:
        val = attr_get(attrs, key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, float) and math.isfinite(val) and val.is_integer():
            return int(val)
        if isinstance(val, str):
            s = val.strip()
            if s:
                try:
                    return int(s)
                except ValueError:
                    continue
    return None


def attr_float(attrs: Mapping[str, Any], keys: Sequence[str]) -> float | None:
    """Extracts the first finite float attribute across `keys` (ignoring booleans)."""
    for key in keys:
        val = attr_get(attrs, key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            fval = float(val)
            if math.isfinite(fval):
                return fval
        elif isinstance(val, str):
            s = val.strip()
            if s:
                try:
                    fval = float(s)
                except ValueError:
                    continue
                if math.isfinite(fval):
                    return fval
    return None


def is_pure_digits(text: str) -> bool:
    """Returns True when `text` consists solely of ASCII digits."""
    s = text.strip()
    return bool(s) and s.isascii() and s.isdigit()


def _has_even_backslashes(text: str, pos: int) -> bool:
    bs_count = 0
    idx = pos - 1
    while idx >= 0 and text[idx] == "\\":
        bs_count += 1
        idx -= 1
    return bs_count % 2 == 0


def _trim_partial_unicode_escape(text: str) -> str:
    pos = text.rfind("\\u")
    if pos >= 0 and _has_even_backslashes(text, pos):
        tail = text[pos + 2 :]
        if len(tail) < 4 and all(ch in _HEX_DIGITS for ch in tail):
            text = text[:pos]
    # Also strip a now-trailing unpaired high surrogate (\uD800..\uDBFF).
    if len(text) >= 6 and text[-6:-4] == "\\u" and _has_even_backslashes(text, len(text) - 6):
        hex4 = text[-4:]
        if all(ch in _HEX_DIGITS for ch in hex4) and 0xD800 <= int(hex4, 16) <= 0xDBFF:
            text = text[:-6]
    return text


def _try_close_json(prefix: str, stack: Sequence[str]) -> Any | None:
    candidate = prefix.rstrip().removesuffix(",") + "".join(reversed(stack))
    try:
        return loads_strict_json(candidate)
    except (ValueError, RecursionError):
        return None


def _scan_json_boundaries(
    text: str,
) -> tuple[list[str], bool, bool, deque[tuple[int, list[str]]]] | None:
    stack: list[str] = []
    in_string = False
    escaped = False
    boundaries: deque[tuple[int, list[str]]] = deque(maxlen=_MAX_SALVAGE_ATTEMPTS)
    for idx, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in ("{", "["):
            if len(stack) >= _MAX_SALVAGE_DEPTH:
                return None
            stack.append("}" if ch == "{" else "]")
        elif ch in ("}", "]"):
            if stack:
                stack.pop()
        elif ch == ",":
            boundaries.append((idx, list(stack)))
    return stack, in_string, escaped, boundaries


def parse_json_lenient(text: str) -> Any | None:
    """Parses `text` as JSON, repairing a truncated tail up to 64 element boundaries."""
    try:
        return loads_strict_json(text)
    except (ValueError, RecursionError):
        pass

    scanned = _scan_json_boundaries(text)
    if scanned is None:
        return None
    stack, in_string, escaped, boundaries = scanned
    if not stack and not in_string:
        return None

    head = text
    if in_string:
        if escaped:
            head = head[:-1]
        head = _trim_partial_unicode_escape(head) + '"'
    closed = _try_close_json(head, stack)
    if closed is not None:
        return closed

    for offset, snapshot in reversed(boundaries):
        closed = _try_close_json(text[:offset], snapshot)
        if closed is not None:
            return closed
    return None


def parse_jsonl_array(text: str) -> list[Any] | None:
    """Parses multi-line NDJSON objects into a list (completion-upload `*.jsonl` payloads)."""
    items: list[Any] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            items.append(loads_strict_json(line))
        except (ValueError, RecursionError):
            return None
    return items if len(items) > 1 else None


def _decode_str_payload(stripped: str) -> DecodedPayload | None:
    if is_empty_json_literal(stripped):
        return None
    if not stripped.startswith(("{", "[")):
        return DecodedPayload(value=_sanitize_str(stripped), truncated=False)
    try:
        return DecodedPayload(value=loads_strict_json(stripped), truncated=False)
    except (ValueError, RecursionError):
        pass
    jsonl = parse_jsonl_array(stripped)
    if jsonl is not None:
        return DecodedPayload(value=jsonl, truncated=False)
    repaired = parse_json_lenient(stripped)
    return DecodedPayload(value=repaired, truncated=True) if repaired is not None else None


def decode_payload(val: Any) -> DecodedPayload | None:
    """Decodes a span/log attribute value, repairing truncated JSON when needed.

    Returns:
        A `DecodedPayload` wrapper, or None when `val` is None, empty, or undecodable.
    """
    if val is None:
        return None
    if isinstance(val, str):
        return _decode_str_payload(val.strip())
    if isinstance(val, (Mapping, list)) and not val:
        return None
    return DecodedPayload(value=sanitize_json_value(val), truncated=False)


def unwrap_tool_envelope(val: Any) -> Any | None:
    """Unwraps LangChain serialized envelopes and `{type: 'text', text}` part lists."""
    if isinstance(val, Mapping):
        if "lc" in val and val.get("type") == "constructor":
            kwargs = val.get("kwargs")
            if isinstance(kwargs, Mapping) and "content" in kwargs:
                inner = kwargs["content"]
                unwrapped = unwrap_tool_envelope(inner)
                return unwrapped if unwrapped is not None else inner
        if len(val) == 1:
            inner = val.get("output") if "output" in val else val.get("result")
            if isinstance(inner, list) or (isinstance(inner, Mapping) and "lc" in inner):
                unwrapped = unwrap_tool_envelope(inner)
                return unwrapped if unwrapped is not None else inner
        return None
    if isinstance(val, list) and val:
        texts: list[str] = []
        for item in val:
            if (
                isinstance(item, Mapping)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                texts.append(item["text"])
            else:
                return None
        return "\n".join(texts)
    return None


def value_to_plain_text(val: Any) -> str:
    """Renders a tool result value into concise plain text."""
    unwrapped = unwrap_tool_envelope(val)
    if unwrapped is not None:
        return value_to_plain_text(unwrapped)
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, Mapping) and len(val) == 1:
        inner = val.get("result") if "result" in val else val.get("output")
        if isinstance(inner, str):
            return inner
    return json.dumps(val, ensure_ascii=False, default=str)

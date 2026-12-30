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

"""Shared normalization primitives reused across adapter subpackages."""

from __future__ import annotations

import base64
import binascii
import math
import time
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import parse_json_safe

_TRUE_STRINGS = frozenset({"true", "1", "yes"})
_FALSE_STRINGS = frozenset({"false", "0", "no"})


def is_ascii_digits(val: str) -> bool:
    """Returns True when `val` is a non-empty string of ASCII digits `0-9`."""
    return bool(val) and val.isascii() and val.isdigit()


def attr_first_present(attrs: Mapping[str, Any], *keys: str) -> Any:
    """Returns the first non-None value for `key` or `gcp.label.<key>` in `attrs`."""
    for key in keys:
        val = attrs.get(key)
        if val is not None:
            return val
        prefixed = attrs.get(f"gcp.label.{key}")
        if prefixed is not None:
            return prefixed
    return None


def parse_optional_bool(val: Any) -> bool | None:
    """Parses a bool or canonical boolean string without treating `'false'` as truthy."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _TRUE_STRINGS:
            return True
        if low in _FALSE_STRINGS:
            return False
        return None
    if isinstance(val, int):
        return bool(val)
    return None


def parse_non_negative_float(val: Any) -> float | None:
    """Parses a finite non-negative float (rejecting `bool`, `NaN`, `±Inf`, and bad strings)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def parse_tool_args(
    raw: Any,
    *,
    non_mapping_key: str = "raw",
    non_str_key: str | None = None,
    keep_raw_str: bool = False,
) -> dict[str, Any]:
    """Coerces tool-call arguments (mapping, JSON string, or scalar) into a dict."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        trimmed = raw.strip()
        if not trimmed:
            return {}
        try:
            parsed = parse_json_safe(trimmed)
        except RecursionError:
            return {non_mapping_key: raw}
        if isinstance(parsed, Mapping):
            return dict(parsed)
        if keep_raw_str or parsed is trimmed:
            return {non_mapping_key: raw}
        return {non_str_key or non_mapping_key: parsed}
    return {non_str_key: raw} if (raw is not None and non_str_key is not None) else {}


def exit_code_canonical(
    can_type: str | None,
    exit_code: int | None,
    *,
    fallback_text: str = "",
) -> dict[str, Any] | None:
    """Build a minimal canonical ``exit_code`` patch for shell actions.

    ATIF v2.0 ``CanonicalSkillScript`` omits ``exit_code`` and forbids
    additional properties, so skill-script outcomes return ``None`` while
    callers still propagate ``errored`` and ``error`` from the exit code.
    """
    del fallback_text
    if exit_code is None or isinstance(exit_code, bool):
        return None
    if can_type == "shell_command":
        return {"shell_command": {"exit_code": exit_code}}
    return None


def normalize_token_metrics(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    cache_read: int | None = None,
    cache_write: int | None = None,
    reasoning: int | None = None,
    additive_cache: bool = False,
    additive_reasoning: bool = False,
) -> dict[str, int]:
    """Clamps token counters non-negative and enforces ATIF v2.0 inclusive invariants."""
    inp = max(0, input_tokens) if input_tokens is not None else None
    out = max(0, output_tokens) if output_tokens is not None else None
    cr = max(0, cache_read) if cache_read is not None else None
    cw = max(0, cache_write) if cache_write is not None else None
    reas = max(0, reasoning) if reasoning is not None else None
    cache_sum = (cr or 0) + (cw or 0)
    if inp is not None:
        eff_in: int | None = (inp + cache_sum) if additive_cache else max(inp, cache_sum)
    elif cr is not None or cw is not None:
        eff_in = cache_sum
    else:
        eff_in = None
    if out is not None:
        if additive_reasoning and reas is not None:
            eff_out: int | None = out + reas
        elif reas is not None:
            eff_out = max(out, reas)
        else:
            eff_out = out
    elif reas is not None:
        eff_out = reas
    else:
        eff_out = None
    metrics: dict[str, int] = {}
    if eff_in is not None:
        metrics["input_tokens"] = eff_in
    if eff_out is not None:
        metrics["output_tokens"] = eff_out
    if cr is not None:
        metrics["cache_read_tokens"] = cr
    if cw is not None:
        metrics["cache_write_tokens"] = cw
    if reas is not None:
        metrics["reasoning_tokens"] = reas
    return metrics


def data_uri_mime(uri: str, *, default: str = "application/octet-stream") -> str:
    """Extracts the MIME type from a `data:` URI, returning `default` otherwise."""
    if not uri or uri[:5].lower() != "data:":
        return default
    comma = uri.find(",", 5)
    if comma <= 5:
        return default
    meta = uri[5:comma]
    mime = meta.split(";", 1)[0].strip().lower()
    return mime if "/" in mime else default


def convert_media_block(block: Mapping[str, Any]) -> dict[str, Any] | None:
    """Converts an image/document content block into an ATIF `ContentPart`."""
    btype = str(block.get("type") or "").lower()
    src = block.get("source")
    if not isinstance(src, Mapping):
        return None
    default_mime = "application/pdf" if btype == "document" else "image/png"
    explicit_mime = str(src.get("media_type") or "").strip()
    media_type = explicit_mime or default_mime
    src_type = str(src.get("type") or "").lower()
    uri, size_bytes = "", None
    if src_type == "url" and src.get("url"):
        uri = str(src["url"])
    elif src_type == "base64" and src.get("data"):
        b64 = str(src["data"])
        uri = f"data:{media_type};base64,{b64}"
        size_bytes = max(0, len(b64) * 3 // 4 - (b64[-2:].count("=") if len(b64) >= 2 else 0))
    elif src.get("uri") or src.get("path"):
        uri = str(src.get("uri") or src.get("path"))
    if not uri:
        return None
    if not explicit_mime and uri.startswith("data:"):
        media_type = data_uri_mime(uri, default=default_mime)
    media_source: dict[str, Any] = {"media_type": media_type, "uri": uri}
    if size_bytes is not None:
        media_source["size_bytes"] = size_bytes
    return {"source": media_source}


def decode_b64_blobs(raw_blobs: Mapping[str, Any] | None) -> dict[str, bytes]:
    """Decodes a `{digest: base64_str | bytes}` mapping into `{digest: bytes}`."""
    out: dict[str, bytes] = {}
    if not isinstance(raw_blobs, Mapping):
        return out
    for digest, val in raw_blobs.items():
        key = str(digest)
        if isinstance(val, (bytes, bytearray)):
            out[key] = bytes(val)
        elif isinstance(val, str):
            try:
                out[key] = base64.b64decode(val.encode("ascii"))
            except (binascii.Error, ValueError):
                continue
    return out


def _apply_remaining_timeout(stream: Any, remaining: float) -> None:
    """Lowers an underlying socket timeout if the stream exposes one."""
    fp = getattr(stream, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None) or getattr(stream, "_sock", None)
    settimeout = getattr(sock, "settimeout", None)
    if callable(settimeout):
        settimeout(max(0.05, remaining))


def read_stream_bounded(
    stream: Any,
    max_bytes: int,
    *,
    chunk_size: int = 65536,
    error_cls: type[Exception] = ValueError,
    label: str = "payload",
    deadline: float | None = None,
    timeout_error_cls: type[Exception] = TimeoutError,
) -> bytes:
    """Reads up to `max_bytes` from `stream` with optional wall-clock deadline."""
    cap = max(0, int(max_bytes))
    buf = bytearray()
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise timeout_error_cls(f"{label} timed out")
            _apply_remaining_timeout(stream, remaining)
        to_read = min(chunk_size, cap - len(buf) + 1)
        chunk = stream.read(to_read)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > cap:
            raise error_cls(f"{label} exceeds limit of {cap} bytes")
    if deadline is not None and time.monotonic() > deadline:
        raise timeout_error_cls(f"{label} timed out")
    return bytes(buf)

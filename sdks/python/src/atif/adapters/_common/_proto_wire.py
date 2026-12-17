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

"""Zero-dependency pure-Python protobuf wire format decoders."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

WIRE_VARINT = 0
WIRE_FIXED64 = 1
WIRE_LEN = 2
WIRE_START_GROUP = 3
WIRE_END_GROUP = 4
WIRE_FIXED32 = 5

MAX_PROTO_DEPTH = 32


def read_varint(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    """Reads a base-128 protobuf varint from `buf[pos:]`, returning `(value, next_pos)`."""
    result = 0
    shift = 0
    limit = len(buf)
    while pos < limit:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift >= 70:
            raise ValueError("Malformed protobuf varint (>70 bits)")
    raise ValueError("Truncated protobuf varint")


def to_signed_i64(val: int) -> int:
    """Interprets an unsigned 64-bit integer as a signed two's-complement 64-bit int."""
    val &= (1 << 64) - 1
    return val - (1 << 64) if val & (1 << 63) else val


def skip_group(
    buf: bytes | memoryview,
    pos: int,
    group_field: int,
    *,
    max_depth: int = MAX_PROTO_DEPTH,
    limit_error_cls: type[ValueError] = ValueError,
) -> int:
    """Skips a (deprecated) protobuf group iteratively, with a nesting cap."""
    limit = len(buf)
    open_groups = [group_field]
    while pos < limit:
        tag, pos = read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == WIRE_END_GROUP:
            if field_num != open_groups[-1]:
                raise ValueError("Mismatched protobuf end-group tag")
            open_groups.pop()
            if not open_groups:
                return pos
        elif wire_type == WIRE_START_GROUP:
            open_groups.append(field_num)
            if len(open_groups) > max_depth:
                raise limit_error_cls(f"Protobuf group nesting exceeds {max_depth} levels")
        else:
            pos = skip_field(
                buf,
                pos,
                wire_type,
                field_num,
                max_depth=max_depth,
                limit_error_cls=limit_error_cls,
            )
    raise ValueError("Unterminated protobuf group")


def skip_field(
    buf: bytes | memoryview,
    pos: int,
    wire_type: int,
    field_num: int = 0,
    *,
    max_depth: int = MAX_PROTO_DEPTH,
    limit_error_cls: type[ValueError] = ValueError,
) -> int:
    """Advances `pos` past one protobuf field of `wire_type`."""
    if wire_type == WIRE_VARINT:
        _, pos = read_varint(buf, pos)
        return pos
    if wire_type == WIRE_FIXED64:
        if pos + 8 > len(buf):
            raise ValueError("Truncated protobuf fixed64")
        return pos + 8
    if wire_type == WIRE_LEN:
        length, pos = read_varint(buf, pos)
        if pos + length > len(buf):
            raise ValueError("Truncated protobuf length-delimited field")
        return pos + length
    if wire_type == WIRE_FIXED32:
        if pos + 4 > len(buf):
            raise ValueError("Truncated protobuf fixed32")
        return pos + 4
    if wire_type == WIRE_START_GROUP:
        return skip_group(
            buf,
            pos,
            field_num,
            max_depth=max_depth,
            limit_error_cls=limit_error_cls,
        )
    raise ValueError(f"Unsupported protobuf wire type {wire_type}")


def iter_fields(
    buf: bytes | memoryview,
    *,
    max_depth: int = MAX_PROTO_DEPTH,
    limit_error_cls: type[ValueError] = ValueError,
) -> Iterator[tuple[int, int, Any]]:
    """Yields `(field, wire_type, value)`; LEN values are `memoryview` slices."""
    pos = 0
    limit = len(buf)
    view = memoryview(buf)
    while pos < limit:
        tag, pos = read_varint(view, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == WIRE_VARINT:
            val, pos = read_varint(view, pos)
            yield field_num, wire_type, val
        elif wire_type == WIRE_FIXED64:
            if pos + 8 > limit:
                raise ValueError("Truncated protobuf fixed64")
            raw = bytes(view[pos : pos + 8])
            pos += 8
            yield field_num, wire_type, raw
        elif wire_type == WIRE_LEN:
            length, pos = read_varint(view, pos)
            if pos + length > limit:
                raise ValueError("Truncated protobuf length-delimited field")
            sub = view[pos : pos + length]
            pos += length
            yield field_num, wire_type, sub
        elif wire_type == WIRE_FIXED32:
            if pos + 4 > limit:
                raise ValueError("Truncated protobuf fixed32")
            raw = bytes(view[pos : pos + 4])
            pos += 4
            yield field_num, wire_type, raw
        elif wire_type == WIRE_START_GROUP:
            pos = skip_group(
                view,
                pos,
                field_num,
                max_depth=max_depth,
                limit_error_cls=limit_error_cls,
            )
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")


def decode_str(raw: bytes | memoryview) -> str:
    """Decodes a UTF-8 length-delimited protobuf slice with replacement."""
    return str(raw, "utf-8", errors="replace")


def decode_proto_fields(
    data: bytes | memoryview,
) -> list[tuple[int, int, int | bytes]]:
    """Decodes top-level protobuf fields into `(field_num, wire_type, int_or_bytes)`."""
    fields: list[tuple[int, int, int | bytes]] = []
    try:
        for fnum, wtype, val in iter_fields(data):
            norm: int | bytes = val.tobytes() if isinstance(val, memoryview) else val
            fields.append((fnum, wtype, norm))
    except ValueError as exc:
        if "varint" in str(exc):
            raise
    return fields


def is_dir_no_symlink(path: str | Path) -> bool:
    """Returns True if `path` is a real directory and not a symbolic link."""
    try:
        st = os.lstat(path)
        return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def regular_file_stat(path: str | Path) -> os.stat_result | None:
    """Returns `lstat` when `path` is a regular non-symlink file, else None."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


__all__ = [
    "is_dir_no_symlink",
    "regular_file_stat",
    "MAX_PROTO_DEPTH",
    "WIRE_END_GROUP",
    "WIRE_FIXED32",
    "WIRE_FIXED64",
    "WIRE_LEN",
    "WIRE_START_GROUP",
    "WIRE_VARINT",
    "decode_proto_fields",
    "decode_str",
    "iter_fields",
    "read_varint",
    "skip_field",
    "skip_group",
    "to_signed_i64",
]

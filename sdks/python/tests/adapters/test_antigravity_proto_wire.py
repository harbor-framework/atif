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

"""Unit tests for the pure-Python protobuf wire-format and symlink helpers."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from atif.adapters.antigravity import _proto_wire as pw


def _tag(field: int, wire: int) -> bytes:
    return bytes([(field << 3) | wire])


def test_varint_and_signed_i64() -> None:
    assert pw.read_varint(b"\x96\x01", 0) == (150, 2)
    with pytest.raises(ValueError, match="Truncated"):
        pw.read_varint(b"\x80", 0)
    with pytest.raises(ValueError, match=">70 bits"):
        pw.read_varint(b"\x80" * 10 + b"\x00", 0)
    assert pw.to_signed_i64(0) == 0
    assert pw.to_signed_i64((1 << 64) - 1) == -1
    assert pw.to_signed_i64(1 << 63) == -(1 << 63)


def test_iter_fields_and_skip_field_all_wire_types() -> None:
    f64 = struct.pack("<d", 3.5)
    f32 = struct.pack("<f", 1.25)
    nested_group = (
        _tag(5, pw.WIRE_START_GROUP)
        + _tag(6, pw.WIRE_START_GROUP)
        + _tag(1, pw.WIRE_VARINT)
        + b"\x07"
        + _tag(2, pw.WIRE_FIXED64)
        + f64
        + _tag(3, pw.WIRE_LEN)
        + b"\x02hi"
        + _tag(4, pw.WIRE_FIXED32)
        + f32
        + _tag(6, pw.WIRE_END_GROUP)
        + _tag(5, pw.WIRE_END_GROUP)
    )
    payload = (
        _tag(1, pw.WIRE_VARINT)
        + b"\x05"
        + _tag(2, pw.WIRE_FIXED64)
        + f64
        + _tag(3, pw.WIRE_LEN)
        + b"\x03abc"
        + _tag(4, pw.WIRE_FIXED32)
        + f32
        + nested_group
    )
    decoded = [
        (f, w, v.tobytes() if isinstance(v, memoryview) else v)
        for f, w, v in pw.iter_fields(payload)
    ]
    assert decoded == [
        (1, pw.WIRE_VARINT, 5),
        (2, pw.WIRE_FIXED64, f64),
        (3, pw.WIRE_LEN, b"abc"),
        (4, pw.WIRE_FIXED32, f32),
    ]
    assert pw.decode_str(b"ok\xff") == "ok\ufffd"
    assert pw.skip_field(nested_group, 1, pw.WIRE_START_GROUP, 5) == len(nested_group)


@pytest.mark.parametrize(
    ("buf", "wire", "match"),
    [
        (b"\x00" * 4, pw.WIRE_FIXED64, "fixed64"),
        (b"\x05ab", pw.WIRE_LEN, "length-delimited"),
        (b"\x00" * 2, pw.WIRE_FIXED32, "fixed32"),
        (b"", 6, "Unsupported"),
    ],
)
def test_skip_field_and_iter_fields_errors(buf: bytes, wire: int, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        pw.skip_field(buf, 0, wire, 1)
    with pytest.raises(ValueError, match=match):
        list(pw.iter_fields(_tag(1, wire) + buf))


def test_group_errors_and_decode_proto_fields() -> None:
    with pytest.raises(ValueError, match="Mismatched"):
        pw.skip_group(_tag(9, pw.WIRE_END_GROUP), 0, 1)
    with pytest.raises(ValueError, match="Unterminated"):
        pw.skip_group(b"", 0, 1)
    deep = _tag(1, pw.WIRE_START_GROUP) * 5
    with pytest.raises(ValueError, match="exceeds 2"):
        pw.skip_group(deep, 0, 1, max_depth=2)

    # decode_proto_fields returns prefix on non-varint truncation but re-raises varint errors.
    truncated_len = _tag(1, pw.WIRE_VARINT) + b"\x02" + _tag(2, pw.WIRE_LEN) + b"\x10hi"
    assert pw.decode_proto_fields(truncated_len) == [(1, pw.WIRE_VARINT, 2)]
    with pytest.raises(ValueError, match="varint"):
        pw.decode_proto_fields(_tag(1, pw.WIRE_VARINT) + b"\x80")


def test_fs_symlink_helpers(tmp_path: Path) -> None:
    real_dir = tmp_path / "dir"
    real_dir.mkdir()
    real_file = real_dir / "f.txt"
    real_file.write_text("hi", encoding="utf-8")
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    link_file = tmp_path / "link_file"
    link_file.symlink_to(real_file)

    assert pw.is_dir_no_symlink(real_dir) is True
    assert pw.is_dir_no_symlink(link_dir) is False
    assert pw.is_dir_no_symlink(real_file) is False
    assert pw.is_dir_no_symlink(tmp_path / "missing") is False

    assert pw.regular_file_stat(real_file) is not None
    assert pw.regular_file_stat(link_file) is None
    assert pw.regular_file_stat(real_dir) is None
    assert pw.regular_file_stat(tmp_path / "missing") is None

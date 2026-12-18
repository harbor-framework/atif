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

"""Low-level OTLP protobuf Common/Resource/Scope field decoders."""

from __future__ import annotations

import base64
import math
import struct
from collections.abc import Iterator
from typing import Any

from atif.adapters._common._proto_wire import (
    WIRE_FIXED64,
    WIRE_LEN,
    WIRE_VARINT,
    decode_str,
    iter_fields,
    to_signed_i64,
)

from .limits import MAX_ID_BYTES, Budget, OtlpLimitError


def iter_pb(buf: bytes | memoryview, budget: Budget) -> Iterator[tuple[int, int, Any]]:
    """Iterates protobuf fields enforcing the per-request AnyValue/group nesting budget."""
    return iter_fields(
        buf,
        max_depth=budget.limits.max_anyvalue_depth,
        limit_error_cls=OtlpLimitError,
    )


def decode_pb_id(raw: bytes | memoryview) -> str:
    """Decodes a binary trace or span ID to hex, rejecting oversized IDs."""
    if len(raw) > MAX_ID_BYTES:
        raise ValueError(f"Malformed OTLP trace/span id (longer than {MAX_ID_BYTES} bytes)")
    return raw.hex()


def _decode_pb_array(buf: bytes | memoryview, budget: Budget, depth: int) -> list[Any]:
    items: list[Any] = []
    for af, aw, araw in iter_pb(buf, budget):
        if af == 1 and aw == WIRE_LEN:
            budget.take_values(1)
            items.append(decode_pb_any_value(araw, budget, depth + 1))
    return items


def _decode_pb_kvlist(buf: bytes | memoryview, budget: Budget, depth: int) -> dict[str, Any]:
    kv: dict[str, Any] = {}
    for kf, kw, kraw in iter_pb(buf, budget):
        if kf == 1 and kw == WIRE_LEN:
            budget.take_values(1)
            k, v = decode_pb_key_value(kraw, budget, depth + 1)
            if k:
                kv[k] = v
    return kv


def decode_pb_any_value(buf: bytes | memoryview, budget: Budget, depth: int) -> Any:
    """Decodes an OTLP `AnyValue` protobuf message."""
    budget.check_depth(depth)
    val: Any = None
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            val = decode_str(raw)
        elif fnum == 2 and wtype == WIRE_VARINT:
            val = bool(raw)
        elif fnum == 3 and wtype == WIRE_VARINT:
            val = to_signed_i64(raw)
        elif fnum == 4 and wtype == WIRE_FIXED64:
            dbl = struct.unpack("<d", raw)[0]
            val = dbl if math.isfinite(dbl) else None
        elif fnum == 5 and wtype == WIRE_LEN:
            val = _decode_pb_array(raw, budget, depth)
        elif fnum == 6 and wtype == WIRE_LEN:
            val = _decode_pb_kvlist(raw, budget, depth)
        elif fnum == 7 and wtype == WIRE_LEN:
            try:
                val = str(raw, "utf-8")
            except UnicodeDecodeError:
                val = base64.b64encode(raw).decode("ascii")
    return val


def decode_pb_key_value(buf: bytes | memoryview, budget: Budget, depth: int = 1) -> tuple[str, Any]:
    """Decodes an OTLP `KeyValue` protobuf message."""
    key = ""
    value: Any = None
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            key = decode_str(raw)
        elif fnum == 2 and wtype == WIRE_LEN:
            value = decode_pb_any_value(raw, budget, depth)
    return key, value


def decode_pb_attribute(
    attrs: dict[str, Any], buf: bytes | memoryview, budget: Budget, count: int
) -> int:
    """Decodes one entity attribute into `attrs`; returns the entity's new count."""
    count += 1
    budget.take_attribute(count)
    k, v = decode_pb_key_value(buf, budget)
    if k:
        attrs[k] = v
    return count


def decode_pb_resource(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    """Decodes an OTLP `Resource` protobuf message."""
    attrs: dict[str, Any] = {}
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(attrs, raw, budget, n_attrs)
    return {"attributes": attrs}


def decode_pb_scope(buf: bytes | memoryview, budget: Budget) -> dict[str, Any]:
    """Decodes an OTLP `InstrumentationScope` protobuf message."""
    name = ""
    version = ""
    attrs: dict[str, Any] = {}
    n_attrs = 0
    for fnum, wtype, raw in iter_pb(buf, budget):
        if fnum == 1 and wtype == WIRE_LEN:
            name = decode_str(raw)
        elif fnum == 2 and wtype == WIRE_LEN:
            version = decode_str(raw)
        elif fnum == 3 and wtype == WIRE_LEN:
            n_attrs = decode_pb_attribute(attrs, raw, budget, n_attrs)
    return {"name": name, "version": version, "attributes": attrs}

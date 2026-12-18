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

"""Per-request OTLP decode budgets, limit errors, and malformed-input guard."""

from __future__ import annotations

import functools
import struct
from collections.abc import Callable
from dataclasses import dataclass

# Maximum nesting depth of OTLP `AnyValue` (array/kvlist) values, counting an
# attribute value as depth 1. Also caps nested protobuf start-group tags.
MAX_ANYVALUE_DEPTH = 32
# Maximum number of spans (traces) or log records (logs) in one request.
MAX_SPANS_PER_REQUEST = 50_000
MAX_LOG_RECORDS_PER_REQUEST = 50_000
# Maximum number of resource/scope container entries (`resourceSpans`,
# `scopeSpans`, `resourceLogs`, `scopeLogs`) in one request.
MAX_CONTAINERS_PER_REQUEST = 50_000
# Maximum number of events / links on a single span, and across one request.
MAX_EVENTS_PER_SPAN = 1_024
MAX_LINKS_PER_SPAN = 1_024
MAX_EVENTS_PER_REQUEST = 200_000
MAX_LINKS_PER_REQUEST = 200_000
# Maximum number of attributes on one entity (resource, scope, span, event,
# link or log record).
MAX_ATTRIBUTES_PER_ENTITY = 4_096
# Maximum number of attribute values materialised for one request: every
# attribute, every nested array element and kvlist entry, plus the resource and
# scope attributes counted once per span or log record they are attached to
# (they are copied onto every staged row).
MAX_ATTRIBUTE_VALUES_PER_REQUEST = 2_000_000
# Maximum approximate size in bytes of all attribute keys and values (and log
# bodies) materialised for one request: string and bytes lengths, 8 per other
# scalar, with resource and scope attributes again counted once per span or log
# record they are copied onto.
MAX_ATTRIBUTE_BYTES_PER_REQUEST = 256 * 1024 * 1024
# For encoded payloads, the attribute byte budget is also capped relative to
# the body length (16x, with a 64 MiB floor so normal requests are unaffected
# while tiny JSON/base64 payloads cannot amplify across copied resource attrs).
ATTRIBUTE_BYTES_PER_BODY_BYTE = 16
MIN_ATTRIBUTE_BYTES_BUDGET = 64 * 1024 * 1024
SCALAR_COST_BYTES = 8
# Trace and span ids are 16 and 8 bytes; anything longer than this is rejected.
MAX_ID_BYTES = 32
MAX_ID_CHARS = 2 * MAX_ID_BYTES
# Session ids longer than this are treated as absent (they are copied onto
# every span, log row and event of their trace).
MAX_SESSION_ID_CHARS = 256
# ATIF translation may emit at most this many times the approximate size of its
# decoded input (but always at least the floor), so values copied onto many
# events (agent names, session ids, working directories) cannot amplify.
MAX_TRANSLATION_AMPLIFICATION = 16
MIN_TRANSLATION_OUTPUT_BUDGET_BYTES = 16 * 1024 * 1024


class OtlpLimitError(ValueError):
    """Raised when an OTLP payload exceeds a decode budget.

    It subclasses `ValueError`, so callers that already reject malformed input
    keep working; the HTTP layer maps it to 413 (Payload Too Large).
    """


@dataclass(frozen=True)
class OtlpLimits:
    """Per-request OTLP decode budgets; each field defaults to its module constant."""

    max_anyvalue_depth: int = MAX_ANYVALUE_DEPTH
    max_spans: int = MAX_SPANS_PER_REQUEST
    max_log_records: int = MAX_LOG_RECORDS_PER_REQUEST
    max_events_per_span: int = MAX_EVENTS_PER_SPAN
    max_links_per_span: int = MAX_LINKS_PER_SPAN
    max_events: int = MAX_EVENTS_PER_REQUEST
    max_links: int = MAX_LINKS_PER_REQUEST
    max_attributes_per_entity: int = MAX_ATTRIBUTES_PER_ENTITY
    max_attribute_values: int = MAX_ATTRIBUTE_VALUES_PER_REQUEST
    max_attribute_bytes: int = MAX_ATTRIBUTE_BYTES_PER_REQUEST
    attribute_bytes_per_body_byte: int = ATTRIBUTE_BYTES_PER_BODY_BYTE
    min_attribute_bytes_budget: int = MIN_ATTRIBUTE_BYTES_BUDGET
    max_translation_amplification: int = MAX_TRANSLATION_AMPLIFICATION
    min_translation_output_budget_bytes: int = MIN_TRANSLATION_OUTPUT_BUDGET_BYTES
    max_containers: int = MAX_CONTAINERS_PER_REQUEST


DEFAULT_OTLP_LIMITS = OtlpLimits()


class Budget:
    """Mutable per-request counters checked against `OtlpLimits`."""

    __slots__ = (
        "containers",
        "events",
        "limits",
        "links",
        "log_records",
        "max_attribute_bytes",
        "spans",
        "value_bytes",
        "values",
    )

    def __init__(self, limits: OtlpLimits | None = None, *, body_len: int | None = None) -> None:
        self.limits = limits or DEFAULT_OTLP_LIMITS
        self.max_attribute_bytes = self.limits.max_attribute_bytes
        if body_len is not None:
            self.max_attribute_bytes = min(
                self.max_attribute_bytes,
                max(
                    self.limits.min_attribute_bytes_budget,
                    self.limits.attribute_bytes_per_body_byte * body_len,
                ),
            )
        self.containers = 0
        self.spans = 0
        self.log_records = 0
        self.events = 0
        self.links = 0
        self.values = 0
        self.value_bytes = 0

    def take_container(self) -> None:
        self.containers += 1
        if self.containers > self.limits.max_containers:
            raise OtlpLimitError(
                f"OTLP request exceeds {self.limits.max_containers} resource/scope containers"
            )

    def take_span(self) -> None:
        self.spans += 1
        if self.spans > self.limits.max_spans:
            raise OtlpLimitError(f"OTLP request exceeds {self.limits.max_spans} spans")

    def take_log_record(self) -> None:
        self.log_records += 1
        if self.log_records > self.limits.max_log_records:
            raise OtlpLimitError(f"OTLP request exceeds {self.limits.max_log_records} log records")

    def take_event(self, on_span: int) -> None:
        self.events += 1
        if on_span > self.limits.max_events_per_span:
            raise OtlpLimitError(f"OTLP span exceeds {self.limits.max_events_per_span} events")
        if self.events > self.limits.max_events:
            raise OtlpLimitError(f"OTLP request exceeds {self.limits.max_events} span events")

    def take_link(self, on_span: int) -> None:
        self.links += 1
        if on_span > self.limits.max_links_per_span:
            raise OtlpLimitError(f"OTLP span exceeds {self.limits.max_links_per_span} links")
        if self.links > self.limits.max_links:
            raise OtlpLimitError(f"OTLP request exceeds {self.limits.max_links} span links")

    def take_values(self, count: int = 1) -> None:
        self.values += count
        if self.values > self.limits.max_attribute_values:
            raise OtlpLimitError(
                f"OTLP request exceeds {self.limits.max_attribute_values} attribute values"
            )

    def take_bytes(self, count: int) -> None:
        self.value_bytes += count
        if self.value_bytes > self.max_attribute_bytes:
            raise OtlpLimitError(
                f"OTLP request exceeds {self.max_attribute_bytes} bytes of attribute data"
            )

    def check_attribute_count(self, on_entity: int) -> None:
        if on_entity > self.limits.max_attributes_per_entity:
            raise OtlpLimitError(
                f"OTLP entity exceeds {self.limits.max_attributes_per_entity} attributes"
            )

    def take_attribute(self, on_entity: int) -> None:
        self.check_attribute_count(on_entity)
        self.take_values(1)

    def check_depth(self, depth: int) -> None:
        if depth > self.limits.max_anyvalue_depth:
            raise OtlpLimitError(
                f"OTLP AnyValue nesting exceeds {self.limits.max_anyvalue_depth} levels"
            )


# Exceptions that malformed (wrongly typed or absurd) input can trigger deep in
# the decoders. Public entry points convert them into `ValueError`.
_MALFORMED_INPUT_ERRORS: tuple[type[BaseException], ...] = (
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    RecursionError,
    OverflowError,
    struct.error,
)


def reject_malformed[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Re-raises non-`ValueError` decode failures of `fn` as `ValueError`."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except _MALFORMED_INPUT_ERRORS as exc:
            raise ValueError(f"Malformed OTLP payload ({type(exc).__name__})") from exc

    return wrapper

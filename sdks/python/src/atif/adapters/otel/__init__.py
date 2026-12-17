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

"""Lightweight OTLP/HTTP trace & GenAI log parser emitting ATIF v2.0 streams."""

from __future__ import annotations

from .adapter import OtelAdapter
from .buffer import OtlpBuffer, looks_like_otel, translate_otel_to_atif_events
from .parse.session import SESSION_ID_ATTR_KEYS
from .reconstruct import reconstruct_otlp_requests_from_staged, translate_staged_otel_to_bundles
from .records import OtelLogRecord, OtelSpanRecord
from .staging import extract_otel_log_records, extract_otel_span_records
from .translator import (
    OtlpAtifTranslator,
    consolidate_otlp_events_to_bundles,
    translate_otlp_logs_to_atif_events,
    translate_otlp_traces,
    translate_otlp_traces_to_atif_events,
)
from .wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from .wire.limits import (
    ATTRIBUTE_BYTES_PER_BODY_BYTE,
    DEFAULT_OTLP_LIMITS,
    MAX_ANYVALUE_DEPTH,
    MAX_ATTRIBUTE_BYTES_PER_REQUEST,
    MAX_ATTRIBUTE_VALUES_PER_REQUEST,
    MAX_ATTRIBUTES_PER_ENTITY,
    MAX_CONTAINERS_PER_REQUEST,
    MAX_EVENTS_PER_REQUEST,
    MAX_EVENTS_PER_SPAN,
    MAX_ID_BYTES,
    MAX_ID_CHARS,
    MAX_LINKS_PER_REQUEST,
    MAX_LINKS_PER_SPAN,
    MAX_LOG_RECORDS_PER_REQUEST,
    MAX_SESSION_ID_CHARS,
    MAX_SPANS_PER_REQUEST,
    MAX_TRANSLATION_AMPLIFICATION,
    MIN_ATTRIBUTE_BYTES_BUDGET,
    MIN_TRANSLATION_OUTPUT_BUDGET_BYTES,
    OtlpLimitError,
    OtlpLimits,
)

__all__ = [
    "ATTRIBUTE_BYTES_PER_BODY_BYTE",
    "DEFAULT_OTLP_LIMITS",
    "MAX_ANYVALUE_DEPTH",
    "MAX_ATTRIBUTES_PER_ENTITY",
    "MAX_ATTRIBUTE_BYTES_PER_REQUEST",
    "MAX_ATTRIBUTE_VALUES_PER_REQUEST",
    "MAX_CONTAINERS_PER_REQUEST",
    "MAX_EVENTS_PER_REQUEST",
    "MAX_EVENTS_PER_SPAN",
    "MAX_ID_BYTES",
    "MAX_ID_CHARS",
    "MAX_LINKS_PER_REQUEST",
    "MAX_LINKS_PER_SPAN",
    "MAX_LOG_RECORDS_PER_REQUEST",
    "MAX_SESSION_ID_CHARS",
    "MAX_SPANS_PER_REQUEST",
    "MAX_TRANSLATION_AMPLIFICATION",
    "MIN_ATTRIBUTE_BYTES_BUDGET",
    "MIN_TRANSLATION_OUTPUT_BUDGET_BYTES",
    "SESSION_ID_ATTR_KEYS",
    "OtelAdapter",
    "OtelLogRecord",
    "OtelSpanRecord",
    "OtlpAtifTranslator",
    "OtlpBuffer",
    "OtlpLimitError",
    "OtlpLimits",
    "consolidate_otlp_events_to_bundles",
    "decode_otlp_logs_payload",
    "decode_otlp_traces_payload",
    "extract_otel_log_records",
    "extract_otel_span_records",
    "looks_like_otel",
    "reconstruct_otlp_requests_from_staged",
    "translate_otel_to_atif_events",
    "translate_otlp_logs_to_atif_events",
    "translate_otlp_traces",
    "translate_otlp_traces_to_atif_events",
    "translate_staged_otel_to_bundles",
]

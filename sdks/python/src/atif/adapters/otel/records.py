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

"""Pure-Python dataclasses representing staged OpenTelemetry spans and log records."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class OtelSpanRecord:
    """Normalized OpenTelemetry span staged for cross-batch reconstruction."""

    trace_id: str
    span_id: str
    parent_span_id: str = ""
    session_id: str | None = None
    service_name: str | None = None
    scope_name: str | None = None
    scope_version: str | None = None
    span_name: str = ""
    span_kind: str | None = None
    operation_name: str | None = None
    provider_name: str | None = None
    agent_name: str | None = None
    request_model: str | None = None
    response_model: str | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    status_code: str | None = None
    status_message: str | None = None
    start_time_unix_nano: int = 0
    end_time_unix_nano: int = 0
    duration_ns: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    resource_attributes: dict[str, Any] | None = None
    scope_attributes: dict[str, Any] | None = None
    attributes: dict[str, Any] | None = None
    events: list[dict[str, Any]] | None = None
    links: list[dict[str, Any]] | None = None
    raw_span: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class OtelLogRecord:
    """Normalized OpenTelemetry log/event record staged for cross-batch reconstruction."""

    log_id: str
    trace_id: str = ""
    span_id: str = ""
    session_id: str | None = None
    service_name: str | None = None
    scope_name: str | None = None
    scope_version: str | None = None
    event_name: str = ""
    severity_number: int = 0
    severity_text: str = ""
    time_unix_nano: int = 0
    observed_time_unix_nano: int = 0
    resource_attributes: dict[str, Any] | None = None
    scope_attributes: dict[str, Any] | None = None
    attributes: dict[str, Any] | None = None
    body: Any = None
    raw_log: dict[str, Any] | None = None


__all__ = ["OtelLogRecord", "OtelSpanRecord"]

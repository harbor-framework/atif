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

"""Parity tests for OTel HTTP/gRPC/finish-reason error codes and message ranking."""

from __future__ import annotations

import json
import time
from typing import Any

from atif.adapters.otel.parse.error_codes import (
    extract_grpc_status_code,
    extract_http_status_code,
    infer_error_category,
    is_span_error,
)
from atif.adapters.otel.parse.errors import DescendantError, extract_span_error_info
from atif.adapters.otel.parse.semconv import map_otel_stop_reason
from atif.adapters.otel.parse.span_model import OtelSpan, ParsedOtelLogRecord
from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    consolidate_otlp_events_to_bundles,
)
from atif.adapters.otel.wire.decode import (
    decode_otlp_logs_payload,
    decode_otlp_traces_payload,
)
from atif.v2 import (
    AtifEventsDocument,
    AtifTrajectoriesDocument,
    DocumentMeta,
    EventRecord,
)

from ._compat import (
    validate_events_document_strict,
    validate_raw_record_strict,
    validate_trajectories_document_strict,
)


def kv(key: str, val: Any) -> dict[str, Any]:
    """Builds an OTLP JSON KeyValue attribute entry."""
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    return {"key": key, "value": {"stringValue": str(val)}}


def wire_span(
    tid: str,
    sid: str,
    name: str,
    start_s: int,
    end_s: int,
    *,
    parent: str = "",
    status: dict[str, Any] | None = None,
    attrs: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Builds an OTLP JSON span dict with deterministic timestamps."""
    out: dict[str, Any] = {
        "traceId": tid,
        "spanId": sid,
        "name": name,
        "startTimeUnixNano": str(1760000000_000000000 + start_s * 100_000_000),
        "endTimeUnixNano": str(1760000000_000000000 + end_s * 100_000_000),
    }
    if parent:
        out["parentSpanId"] = parent
    if status:
        out["status"] = status
    if attrs:
        out["attributes"] = [kv(k, v) for k, v in attrs.items()]
    if events:
        out["events"] = events
    return out


def translate_strict(
    spans: list[dict[str, Any]],
    logs: list[dict[str, Any]] | None = None,
) -> AtifTrajectoriesDocument:
    """Translates wire OTLP traces/logs and validates both ATIF-E and consolidated ATIF v2.0."""
    traces_dec = decode_otlp_traces_payload({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})
    logs_dec = (
        decode_otlp_logs_payload({"resourceLogs": [{"scopeLogs": [{"logRecords": logs}]}]})
        if logs
        else None
    )
    events = OtlpAtifTranslator().translate(traces=traces_dec, logs=logs_dec)
    assert events
    parsed: list[EventRecord] = []
    for raw in events:
        validate_raw_record_strict(raw)
        if raw.get("type") == "event":
            parsed.append(EventRecord.model_validate(raw))
    validate_events_document_strict(
        AtifEventsDocument(
            meta=DocumentMeta(document_type="events", create_time="2026-10-30T18:00:00Z"),
            events=parsed,
        )
    )
    bundles = consolidate_otlp_events_to_bundles(events)
    assert len(bundles) == 1
    validate_raw_record_strict(bundles[0])
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    validate_trajectories_document_strict(doc)
    return doc


def _span_obj(
    span_id: str,
    *,
    status_code: int = 0,
    status_message: str = "",
    attrs: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    logs: list[ParsedOtelLogRecord] | None = None,
) -> OtelSpan:
    return OtelSpan(
        trace_id="aa" * 16,
        span_id=span_id,
        parent_span_id="",
        name="chat",
        kind=0,
        start_ns=1000,
        end_ns=2000,
        start_ts="2026-10-30T18:00:00Z",
        end_ts="2026-10-30T18:00:01Z",
        resource_attrs={},
        scope_name="",
        scope_version="",
        attrs=dict(attrs or {}),
        events=list(events or ()),
        status_code=status_code,
        status_message=status_message,
        has_end_time=True,
        logs=list(logs or ()),
    )


def test_http_grpc_and_error_finish_reasons() -> None:
    assert extract_http_status_code({"http.response.status_code": 503}) == 503
    assert is_span_error(0, {"http.status_code": 429}) is True
    assert is_span_error(0, {"http.response.status_code": 200}) is False

    assert extract_grpc_status_code({"rpc.grpc.status_code": 0}) is None
    assert extract_grpc_status_code({"rpc.grpc.status_code": "OK"}) is None
    for code_num, expected_name in (
        (1, "CANCELLED"),
        (4, "DEADLINE_EXCEEDED"),
        (7, "PERMISSION_DENIED"),
        (8, "RESOURCE_EXHAUSTED"),
        (14, "UNAVAILABLE"),
        (16, "UNAUTHENTICATED"),
    ):
        assert extract_grpc_status_code({"rpc.grpc.status_code": code_num}) == expected_name
        assert extract_grpc_status_code({"rpc.grpc.status_code": expected_name}) == expected_name
        assert is_span_error(0, {"rpc.grpc.status_code": code_num}) is True
    assert is_span_error(0, {"rpc.grpc.status_code": 0}) is False

    for fr in (
        "MALFORMED_FUNCTION_CALL",
        "UNEXPECTED_TOOL_CALL",
        "TOO_MANY_TOOL_CALLS",
        "NO_IMAGE",
        "IMAGE_OTHER",
        "ERROR",
        "FAILED",
    ):
        assert is_span_error(0, {}, finish_reason=fr) is True
        assert map_otel_stop_reason(fr) == "errored"

    doc = translate_strict(
        [
            wire_span(
                "11" * 16,
                "11" * 8,
                "chat gemini-4-neon",
                0,
                10,
                attrs={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.conversation.id": "sess-fr-err",
                    "gen_ai.response.finish_reason": "MALFORMED_FUNCTION_CALL",
                    "gen_ai.input.messages": json.dumps([{"role": "user", "content": "hi"}]),
                },
            )
        ]
    )
    step = doc.trajectories[0].steps[-1]
    assert step.stop_reason == "errored"
    assert step.error is not None and step.error.code == "MALFORMED_FUNCTION_CALL"


def test_error_message_precedence_and_sentinel_filtering() -> None:
    log_rec = ParsedOtelLogRecord(
        trace_id="aa" * 16,
        span_id="s1",
        time_ns=1500,
        ts="2026-10-30T18:00:00Z",
        event_name="",
        body="log error detail",
        attrs={},
        resource_attrs={},
        scope_name="",
        severity_number=17,
        severity_text="ERROR",
    )
    child_exc = _span_obj(
        "c1",
        status_code=2,
        status_message="Error",
        events=[{"name": "exception", "attributes": {"exception.message": "child model exc"}}],
    )
    desc = DescendantError(
        span_id="d1",
        span_name="http.call",
        exc_message="desc exc detail",
        status_message="desc status detail",
    )
    self_sp = _span_obj(
        "s1",
        status_code=2,
        status_message="Internal error",
        events=[{"name": "exception", "attributes": {"exception.message": "self exc detail"}}],
        logs=[log_rec],
    )
    e1 = extract_span_error_info(self_sp, child_spans=[child_exc], descendant_error=desc)
    assert e1 is not None and e1["message"] == "self exc detail"

    no_self_exc = _span_obj("s1", status_code=2, status_message="Unknown error", logs=[log_rec])
    e2 = extract_span_error_info(no_self_exc, child_spans=[child_exc], descendant_error=desc)
    assert e2 is not None and e2["message"] == "child model exc"

    e3 = extract_span_error_info(no_self_exc, descendant_error=desc)
    assert e3 is not None and e3["message"] == "desc exc detail"
    e4 = extract_span_error_info(
        no_self_exc,
        descendant_error=DescendantError("d1", "http.call", status_message="desc status detail"),
    )
    assert e4 is not None and e4["message"] == "desc status detail"

    e5 = extract_span_error_info(no_self_exc)
    assert e5 is not None and e5["message"] == "log error detail"


def test_infer_error_category_linear_on_long_uppercase_message() -> None:
    """Long uppercase runs must not trigger quadratic regex backtracking in `_split_camel`."""
    huge_upper = "A" * 50_000
    t0 = time.perf_counter()
    cat = infer_error_category(code="HTTPTimeoutError", message=huge_upper, default="llm_error")
    elapsed = time.perf_counter() - t0
    assert cat == "timeout"
    assert elapsed < 0.5
    assert (
        infer_error_category(code=huge_upper, message=huge_upper, default="llm_error")
        == "llm_error"
    )

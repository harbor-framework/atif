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

"""Regression and mutation-killing tests for OTel parity error, boundary, and compaction rules."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.parse.error_codes import infer_error_category, is_span_error
from atif.adapters.otel.parse.errors import DescendantError, extract_span_error_info
from atif.adapters.otel.parse.span_model import OtelSpan, ParsedOtelLogRecord
from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    consolidate_otlp_events_to_bundles,
)
from atif.adapters.otel.wire.decode import decode_otlp_traces_payload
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


def _kv(key: str, val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _wire_span(
    tid: str,
    sid: str,
    name: str,
    start_s: int,
    end_s: int,
    *,
    parent: str = "",
    status: dict[str, Any] | None = None,
    attrs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "traceId": tid,
        "spanId": sid,
        "name": name,
        "startTimeUnixNano": str(1_760_000_000_000_000_000 + start_s * 1_000_000_000),
        "endTimeUnixNano": str(1_760_000_000_000_000_000 + end_s * 1_000_000_000),
    }
    if parent:
        out["parentSpanId"] = parent
    if status:
        out["status"] = status
    if attrs:
        out["attributes"] = [_kv(k, v) for k, v in attrs.items()]
    return out


def _translate_strict(spans: list[dict[str, Any]]) -> AtifTrajectoriesDocument:
    traces_dec = decode_otlp_traces_payload({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})
    events = OtlpAtifTranslator().translate(traces=traces_dec)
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


def test_real_failures_not_erased_as_cancelled_and_camelcase_categories() -> None:
    """Non-cancellation failures keep errors; CamelCase exception names categorize properly."""
    cases = [
        (
            "a1" * 16,
            {"code": 2, "message": "Failed to execute cancel_order: order already shipped"},
            {"error.type": "ValueError"},
            "errored",
        ),
        (
            "a2" * 16,
            {"code": 2, "message": "transaction conflict"},
            {"rpc.grpc.status_code": 10},
            "errored",
        ),
        (
            "a3" * 16,
            {"code": 2, "message": "Connection aborted."},
            {"error.type": "ConnectionError", "http.response.status_code": 500},
            "errored",
        ),
        (
            "a4" * 16,
            {"code": 2, "message": "upstream unavailable"},
            {
                "gen_ai.response.finish_reasons": json.dumps(["cancelled"]),
                "error.type": "InternalServerError",
                "http.response.status_code": 503,
            },
            "cancelled",
        ),
    ]
    for tid, status, extra, expected_stop in cases:
        doc = _translate_strict(
            [
                _wire_span(
                    tid,
                    "0000000000000001",
                    "invoke_agent",
                    0,
                    5,
                    attrs={"gen_ai.operation.name": "invoke_agent"},
                ),
                _wire_span(
                    tid,
                    "0000000000000002",
                    "chat",
                    1,
                    4,
                    parent="0000000000000001",
                    status=status,
                    attrs={"gen_ai.operation.name": "chat", **extra},
                ),
            ]
        )
        ag = [s for s in doc.trajectories[0].steps if s.source == "agent"]
        assert len(ag) == 1
        assert ag[0].stop_reason == expected_stop
        assert ag[0].error is not None

    assert infer_error_category(code="TimeoutError", message="boom") == "timeout"
    assert infer_error_category(code="httpx.ReadTimeout", message="boom") == "timeout"
    assert infer_error_category(code="openai.RateLimitError", message="boom") == "rate_limit"


def test_http_threshold_explicit_ok_and_healthy_child_status_filtering() -> None:
    """HTTP threshold is >= 400; explicit OK suppresses heuristics; healthy children ignored."""
    assert not is_span_error(0, {"http.response.status_code": 399})
    assert is_span_error(0, {"http.response.status_code": 400})
    assert not is_span_error(1, {"http.response.status_code": 404})
    assert not is_span_error("STATUS_CODE_OK", {"rpc.grpc.status_code": "NOT_FOUND"})

    def mk(
        sid: str,
        name: str,
        attrs: dict[str, Any],
        logs: list[ParsedOtelLogRecord] | None = None,
    ) -> OtelSpan:
        return OtelSpan(
            "aa" * 16,
            sid,
            "",
            name,
            1,
            1,
            2,
            "",
            "",
            {},
            "",
            "",
            attrs,
            status_code=1,
            status_message="OK",
            logs=logs or [],
        )

    err_log = ParsedOtelLogRecord(
        "aa" * 16, "s1", 10, "", "", "database unreachable", {}, {}, "", 17, "ERROR"
    )
    ok_span = mk("s1", "execute_tool lookup", {"http.response.status_code": 404}, [err_log])
    assert extract_span_error_info(ok_span, descendant_error=DescendantError("d", "http")) is None

    # Healthy child with status_message="OK" must never shadow parent's real error code/log.
    parent_err = mk("p1", "chat", {"error.type": "RuntimeError"}, [err_log])
    healthy_child = mk("c1", "chat", {})
    info = extract_span_error_info(parent_err, child_spans=[healthy_child])
    assert info is not None
    assert info["message"] == "database unreachable"


def test_descendant_error_stops_at_nested_tool_and_agent_boundaries() -> None:
    """Failing OTHER spans beneath nested TOOL/AGENT children must not lift onto outer hop/tool."""
    tid = "b5" * 16
    spans = [
        _wire_span(tid, "0000000000000001", "chat", 0, 10, attrs={"gen_ai.operation.name": "chat"}),
        _wire_span(
            tid,
            "0000000000000002",
            "execute_tool sub",
            1,
            5,
            parent="0000000000000001",
            status={"code": 1},
            attrs={"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "sub"},
        ),
        _wire_span(
            tid,
            "0000000000000003",
            "http_inner",
            2,
            3,
            parent="0000000000000002",
            status={"code": 2, "message": "nested failure"},
        ),
        _wire_span(
            tid,
            "0000000000000004",
            "invoke_agent child",
            6,
            9,
            parent="0000000000000001",
            attrs={"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "helper"},
        ),
        _wire_span(
            tid,
            "0000000000000005",
            "db_inner",
            7,
            8,
            parent="0000000000000004",
            status={"code": 2, "message": "child agent db err"},
        ),
    ]
    doc = _translate_strict(spans)
    root_traj = next(t for t in doc.trajectories if t.trajectory.parent_trajectory_id is None)
    root_ag = [s for s in root_traj.steps if s.source == "agent"]
    assert len(root_ag) == 1
    assert root_ag[0].error is None


def test_compaction_adjacent_only_and_declined_or_errored_omitted() -> None:
    """Compactions never jump over hops; declined and errored compactions emit no steps."""

    def chat(tid: str, sid: str, s: int, e: int, txt: str, parent: str = "") -> dict[str, Any]:
        out_json = json.dumps([{"role": "assistant", "content": txt}])
        attrs = {"gen_ai.operation.name": "chat", "gen_ai.output.messages": out_json}
        return _wire_span(tid, sid, "chat", s, e, parent=parent, attrs=attrs)

    def comp(
        tid: str,
        sid: str,
        s: int,
        e: int,
        summary: str,
        parent: str = "",
        status: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "gen_ai.operation.name": "compact_events",
            "gen_ai.compaction.summary": summary,
            **(extra or {}),
        }
        return _wire_span(
            tid, sid, "compact_events", s, e, parent=parent, status=status, attrs=attrs
        )

    root_a = {"gen_ai.operation.name": "invoke_agent"}
    # Case 1: H1@1, C1@3, H2@4, C2@6 -> H1 clean, H2 gets S1, C2 becomes standalone system step.
    t1, r1 = "c1" * 16, "0000000000000001"
    doc1 = _translate_strict(
        [
            _wire_span(t1, r1, "invoke_agent", 0, 10, attrs=root_a),
            chat(t1, "0000000000000002", 1, 2, "H1", r1),
            comp(t1, "0000000000000003", 3, 3, "S1", r1),
            chat(t1, "0000000000000004", 4, 5, "H2", r1),
            comp(t1, "0000000000000005", 6, 7, "S2", r1),
        ]
    )
    ag1 = [s for s in doc1.trajectories[0].steps if s.source == "agent"]
    sys1 = [s for s in doc1.trajectories[0].steps if s.source == "system" and s.compaction]
    assert len(ag1) == 2 and ag1[0].compaction is None
    assert ag1[1].compaction is not None and ag1[1].compaction.summary == "S1"
    assert len(sys1) == 1 and sys1[0].compaction is not None and sys1[0].compaction.summary == "S2"

    # Case 2: C1@1, C2@2, H1@3, H2@5 -> C1 standalone system step, H1 gets S2, H2 clean.
    t2, r2 = "c2" * 16, "0000000000000001"
    doc2 = _translate_strict(
        [
            _wire_span(t2, r2, "invoke_agent", 0, 10, attrs=root_a),
            comp(t2, "0000000000000002", 1, 1, "S1", r2),
            comp(t2, "0000000000000003", 2, 2, "S2", r2),
            chat(t2, "0000000000000004", 3, 4, "H1", r2),
            chat(t2, "0000000000000005", 5, 6, "H2", r2),
        ]
    )
    ag2 = [s for s in doc2.trajectories[0].steps if s.source == "agent"]
    sys2 = [s for s in doc2.trajectories[0].steps if s.source == "system" and s.compaction]
    assert len(ag2) == 2 and ag2[1].compaction is None
    assert ag2[0].compaction is not None and ag2[0].compaction.summary == "S2"
    assert len(sys2) == 1 and sys2[0].compaction is not None and sys2[0].compaction.summary == "S1"

    # Case 3: Declined AND errored compactions emit zero compaction fields or system steps.
    t3 = "c3" * 16
    doc3 = _translate_strict(
        [
            comp(
                t3,
                "0000000000000001",
                1,
                2,
                "skip-declined",
                extra={"gen_ai.compaction.declined": True},
            ),
            comp(
                t3, "0000000000000002", 3, 4, "skip-errored", status={"code": 2, "message": "boom"}
            ),
            chat(t3, "0000000000000003", 5, 6, "hi"),
        ]
    )
    assert not any(s.compaction is not None for s in doc3.trajectories[0].steps)
    assert not any(s.source == "system" for s in doc3.trajectories[0].steps)

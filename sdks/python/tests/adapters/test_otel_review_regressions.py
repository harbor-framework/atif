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

"""Regression tests for OTel receiver hardening, performance, and multi-turn edge cases."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

from atif.adapters._common._helpers import sha256_urn_for_bytes
from atif.adapters.otel.parse.metrics import extract_step_metrics
from atif.adapters.otel.parse.reasoning import build_media_content_part
from atif.adapters.otel.parse.salvage import parse_json_lenient
from atif.adapters.otel.translator import (
    OtlpAtifTranslator,
    consolidate_otlp_events_to_bundles,
    translate_otlp_logs_to_atif_events,
    translate_otlp_traces_to_atif_events,
)
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload, decode_otlp_traces_payload
from atif.v2 import AtifTrajectoriesDocument, EventRecord, StepMetrics

from .helpers_otel_flavors import wrap_spans
from .helpers_otlp_pb import kv_json, kv_str


def _span(
    tid: str,
    sid: str,
    name: str,
    start: int,
    end: int,
    attrs: list[dict[str, Any]],
    *,
    parent: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "traceId": tid,
        "spanId": sid,
        "name": name,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(end),
        "attributes": attrs,
    }
    if parent:
        out["parentSpanId"] = parent
    return out


def _user_texts(doc: AtifTrajectoriesDocument) -> list[str]:
    return [
        p.text
        for s in doc.trajectories[0].steps
        if s.source == "user"
        for p in (s.content or [])
        if p.text
    ]


def test_salvage_deep_brackets_and_commas_bounded() -> None:
    t0 = time.perf_counter()
    assert parse_json_lenient("[" * 50_000 + "," * 50_000) is None
    assert parse_json_lenient("[" * 64 + "," * 50_000) is None
    assert (time.perf_counter() - t0) < 0.5
    assert parse_json_lenient('[{"a": 1}, {"b": 2}, {"c": "trun') == [
        {"a": 1},
        {"b": 2},
        {"c": "trun"},
    ]


def test_metrics_zero_cache_and_negative_clamping_validate() -> None:
    cases: list[tuple[dict[str, Any], dict[str, int]]] = [
        (
            {"gen_ai.usage.cache_read.input_tokens": 0},
            {"input_tokens": 0, "cache_read_tokens": 0},
        ),
        (
            {"gen_ai.usage.cache_creation.input_tokens": 0},
            {"input_tokens": 0, "cache_write_tokens": 0},
        ),
        (
            {"gen_ai.usage.reasoning_tokens": 0},
            {"output_tokens": 0, "reasoning_tokens": 0},
        ),
        (
            {
                "gen_ai.usage.input_tokens": 5,
                "gen_ai.usage.cache_read.input_tokens": -10,
                "gen_ai.usage.cache_creation.input_tokens": 10,
            },
            {"input_tokens": 15, "cache_read_tokens": 0, "cache_write_tokens": 10},
        ),
        (
            {
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.input_tokens": 5,
                "gen_ai.usage.cache_read.input_tokens": -10,
                "gen_ai.usage.cache_creation.input_tokens": 10,
            },
            {"input_tokens": 15, "cache_read_tokens": 0, "cache_write_tokens": 10},
        ),
        (
            {"gen_ai.usage.output_tokens": -5, "gen_ai.usage.reasoning_tokens": 3},
            {"output_tokens": 3, "reasoning_tokens": 3},
        ),
    ]
    for attrs, expected in cases:
        raw = extract_step_metrics(attrs, duration_ms=None, response_id=None)
        assert raw is not None
        validated = StepMetrics.model_validate(raw)
        for field, val in expected.items():
            assert getattr(validated, field) == val


def test_oversized_media_decodes_base64_and_falls_back_on_invalid() -> None:
    raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 280
    b64 = base64.b64encode(raw).decode("ascii")
    wrapped_b64 = "\n".join(b64[i : i + 76] for i in range(0, len(b64), 76))
    part = build_media_content_part("image/png", data=wrapped_b64)
    assert part["type"] == "image"
    assert part["source"]["digest"] == sha256_urn_for_bytes(raw)
    assert part["source"]["size_bytes"] == len(raw)
    assert "uri" not in part["source"]

    invalid = "not-valid-base64!!!" * 4_000
    fallback = build_media_content_part("image/png", data=invalid)
    raw_invalid = invalid.encode("utf-8")
    assert fallback["source"]["digest"] == sha256_urn_for_bytes(raw_invalid)
    assert fallback["source"]["size_bytes"] == len(raw_invalid)


def test_large_trace_2000_spans_linear_scaling() -> None:
    tid = "0000000000000000000000000000cc01"
    root_sid = "1000000000000000"
    t0 = 1764200000_000000000
    n_pairs = 1_000
    spans = [
        _span(
            tid,
            root_sid,
            "invoke_agent scale-agent",
            t0,
            t0 + (n_pairs + 1) * 10_000,
            [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "scale-agent"),
            ],
        )
    ]
    for i in range(n_pairs):
        cid = f"call_{i}"
        start = t0 + (i + 1) * 10_000
        out_msgs = [
            {
                "role": "assistant",
                "parts": [
                    {"type": "tool_call", "id": cid, "name": "read_file", "arguments": {"i": i}}
                ],
            }
        ]
        spans.append(
            _span(
                tid,
                f"200000000000{i:04x}",
                "chat gemini-4-neon",
                start,
                start + 4_000,
                [
                    kv_str("gen_ai.operation.name", "chat"),
                    kv_json("gen_ai.output.messages", out_msgs),
                ],
                parent=root_sid,
            )
        )
        spans.append(
            _span(
                tid,
                f"300000000000{i:04x}",
                "execute_tool read_file",
                start + 5_000,
                start + 8_000,
                [
                    kv_str("gen_ai.operation.name", "execute_tool"),
                    kv_str("gen_ai.tool.name", "read_file"),
                    kv_str("gen_ai.tool.call.id", cid),
                    kv_str("gen_ai.tool.call.result", f"ok-{i}"),
                ],
                parent=root_sid,
            )
        )

    decoded = decode_otlp_traces_payload(wrap_spans(spans, "scale-svc"))
    t_start = time.perf_counter()
    events = OtlpAtifTranslator().translate(traces=decoded)
    elapsed = time.perf_counter() - t_start
    assert elapsed < 2.0, f"2000-span translation took {elapsed:.3f}s (expected < 2.0s)"
    agent_steps = [
        ev for ev in events if ev.get("event", {}).get("step", {}).get("source") == "agent"
    ]
    assert len(agent_steps) == n_pairs


def test_non_atif_app_log_with_type_event_does_not_crash_consolidation() -> None:
    tid = "0000000000000000000000000000cc02"
    t0 = 1764200100_000000000
    records = [
        {
            "traceId": tid,
            "timeUnixNano": str(t0),
            "body": {
                "stringValue": json.dumps({"type": "event", "event": {"msg": "button_click"}})
            },
        },
        {
            "traceId": tid,
            "timeUnixNano": str(t0 + 1_000),
            "body": {
                "stringValue": '{"type": "event", "trajectory_id": "t1", "event": {"event_id": "e'
            },
        },
        {
            "traceId": tid,
            "timeUnixNano": str(t0 + 2_000),
            "attributes": [kv_str("event.name", "gen_ai.user.message")],
            "body": {"stringValue": "Hello"},
        },
    ]
    payload = {
        "resourceLogs": [
            {
                "resource": {"attributes": [kv_str("service.name", "web-app")]},
                "scopeLogs": [{"logRecords": records}],
            }
        ]
    }
    events = translate_otlp_logs_to_atif_events(payload)
    for ev in events:
        EventRecord.model_validate(ev)
    bundles = consolidate_otlp_events_to_bundles(events)
    assert len(bundles) == 1
    doc = AtifTrajectoriesDocument.model_validate(bundles[0])
    assert _user_texts(doc) == ["Hello"]


def test_repeated_user_message_preserved_in_standalone_logs() -> None:
    tid = "0000000000000000000000000000cc03"
    t0 = 1764200200_000000000
    u_cont = {"role": "user", "parts": [{"type": "text", "content": "continue"}]}
    a_1 = {"role": "assistant", "parts": [{"type": "text", "content": "Step 1 done."}]}
    a_2 = {"role": "assistant", "parts": [{"type": "text", "content": "Step 2 done."}]}
    records = [
        {
            "traceId": tid,
            "timeUnixNano": str(t0 + step_ns),
            "attributes": [
                kv_str("event.name", "gen_ai.client.inference.operation.details"),
                kv_json("gen_ai.input.messages", inp),
                kv_json("gen_ai.output.messages", out),
            ],
        }
        for step_ns, inp, out in (
            (0, [u_cont], [a_1]),
            (1_000, [u_cont], [a_1]),
            (2_000, [u_cont, a_1, u_cont], [a_2]),
        )
    ]
    payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": records}]}]}
    events = OtlpAtifTranslator().translate(logs=decode_otlp_logs_payload(payload))
    doc = AtifTrajectoriesDocument.model_validate(consolidate_otlp_events_to_bundles(events)[0])
    assert _user_texts(doc) == ["continue", "continue"]


def test_repeated_user_message_preserved_in_multihop_trace_with_invocation_id() -> None:
    tid = "0000000000000000000000000000cc04"
    root_sid = "4000000000000000"
    t0 = 1764200300_000000000
    u_cont = {"role": "user", "parts": [{"type": "text", "content": "continue"}]}
    a_1 = {"role": "assistant", "parts": [{"type": "text", "content": "Part 1."}]}
    a_2 = {"role": "assistant", "parts": [{"type": "text", "content": "Part 2."}]}
    hops = (
        ("4000000000000001", "chat turn-1", 1_000_000, [u_cont], [a_1]),
        ("4000000000000002", "chat turn-1-retry", 3_000_000, [u_cont], [a_1]),
        ("4000000000000003", "chat turn-2", 5_000_000, [u_cont, a_1, u_cont], [a_2]),
    )
    spans = [
        _span(
            tid,
            root_sid,
            "invoke_agent chat-agent",
            t0,
            t0 + 10_000_000,
            [
                kv_str("gen_ai.operation.name", "invoke_agent"),
                kv_str("gen_ai.agent.name", "chat-agent"),
                kv_str("gcp.vertex.agent.invocation_id", "inv-shared-1"),
            ],
        ),
        *[
            _span(
                tid,
                sid,
                name,
                t0 + off,
                t0 + off + 1_000_000,
                [
                    kv_str("gen_ai.operation.name", "chat"),
                    kv_json("gen_ai.input.messages", inp),
                    kv_json("gen_ai.output.messages", out),
                ],
                parent=root_sid,
            )
            for sid, name, off, inp, out in hops
        ],
    ]
    events = translate_otlp_traces_to_atif_events(wrap_spans(spans, "chat-svc"))
    doc = AtifTrajectoriesDocument.model_validate(consolidate_otlp_events_to_bundles(events)[0])
    assert _user_texts(doc) == ["continue", "continue"]

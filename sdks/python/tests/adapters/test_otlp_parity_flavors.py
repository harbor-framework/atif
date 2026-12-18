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

"""Parity tests for LangSmith, Traceloop, OpenInference, PydanticAI, merged tools, and sessions."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.parse.classify import (
    SpanKind,
    classify_span,
    extract_tool_name,
    is_merged_tool_span,
)
from atif.adapters.otel.parse.pydantic_ai import extract_pydantic_ai_messages
from atif.adapters.otel.parse.session import clean_session_id, extract_explicit_session_id
from atif.adapters.otel.parse.span_model import OtelSpan
from atif.adapters.otel.staging import extract_otel_span_records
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
    return {"key": key, "value": {"stringValue": str(val)}}


def _sp(name: str = "s", attrs: dict[str, Any] | None = None) -> OtelSpan:
    return OtelSpan(
        trace_id="aa" * 16,
        span_id="bb" * 8,
        parent_span_id="",
        name=name,
        kind=0,
        start_ns=1000,
        end_ns=2000,
        start_ts="2026-10-30T18:00:00Z",
        end_ts="2026-10-30T18:00:01Z",
        resource_attrs={},
        scope_name="",
        scope_version="",
        attrs=dict(attrs or {}),
    )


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


def test_langsmith_traceloop_openinference_merged_tools_and_sessions() -> None:
    assert classify_span(_sp(attrs={"langsmith.span.kind": "llm"})) == SpanKind.LLM
    assert classify_span(_sp(attrs={"langsmith.span.kind": "tool"})) == SpanKind.TOOL
    assert classify_span(_sp(attrs={"langsmith.span.kind": "retriever"})) == SpanKind.TOOL
    assert classify_span(_sp(attrs={"langsmith.span.kind": "chain"})) == SpanKind.AGENT
    assert classify_span(_sp(attrs={"langsmith.span.kind": "agent"})) == SpanKind.AGENT

    assert classify_span(_sp(attrs={"traceloop.span.kind": "llm"})) == SpanKind.LLM
    assert classify_span(_sp(attrs={"traceloop.span.kind": "workflow"})) == SpanKind.AGENT
    assert classify_span(_sp(attrs={"traceloop.span.kind": "agent"})) == SpanKind.AGENT
    assert classify_span(_sp(attrs={"traceloop.span.kind": "task"})) == SpanKind.AGENT
    tl_tool = _sp(attrs={"traceloop.span.kind": "tool", "traceloop.entity.name": "web_search"})
    assert classify_span(tl_tool) == SpanKind.TOOL
    assert extract_tool_name(tl_tool) == "web_search"

    assert classify_span(_sp(attrs={"openinference.span.kind": "retriever"})) == SpanKind.TOOL
    assert classify_span(_sp(attrs={"openinference.span.kind": "reranker"})) == SpanKind.TOOL

    for name in (
        "execute_tool (merged)",
        "execute_tool (merged tools)",
        "execute_tool (merged) #2",
        "batch (merged tools)",
    ):
        assert is_merged_tool_span(_sp(name=name)) is True
    assert is_merged_tool_span(_sp(attrs={"gen_ai.tool.name": "(merged tools)"})) is True

    for bad in ("default", "unknown", "0", "none", "null", "<not specified>"):
        assert clean_session_id(bad) is None
    assert extract_explicit_session_id({"atif.trajectory.id": "traj-99"}) == "traj-99"
    assert extract_explicit_session_id({"conversation_id": "conv-77"}) == "conv-77"
    assert extract_explicit_session_id({"session.id": "default", "conversation_id": "c-1"}) == "c-1"

    # Staging extracts langsmith/traceloop operation_name and traceloop tool name.
    staged = extract_otel_span_records(
        {
            "resourceSpans": [
                {
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": "77" * 16,
                                    "spanId": "77" * 8,
                                    "name": "search",
                                    "startTimeUnixNano": "1760000000000000000",
                                    "endTimeUnixNano": "1760000001000000000",
                                    "attributes": [
                                        _kv("traceloop.span.kind", "tool"),
                                        _kv("traceloop.entity.name", "doc_retriever"),
                                    ],
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    )
    assert len(staged) == 1
    assert staged[0].operation_name == "tool"
    assert staged[0].tool_name == "doc_retriever"


def test_pydantic_ai_all_messages_events_both_formats() -> None:
    # 1) Event-shaped pydantic_ai.all_messages_events with multi-turn split.
    pyd_events = [
        {"event.name": "gen_ai.system.message", "body": {"content": "Be concise."}},
        {"event.name": "gen_ai.user.message", "body": {"content": "What is 2+2?"}},
        {"event.name": "gen_ai.assistant.message", "body": {"content": "Let me calculate."}},
        {"event.name": "gen_ai.user.message", "body": {"content": "Just the number."}},
        {"event.name": "gen_ai.choice", "body": {"message": {"role": "assistant", "content": "4"}}},
    ]
    doc1 = _translate_strict(
        [
            {
                "traceId": "66" * 16,
                "spanId": "66" * 8,
                "name": "pydantic_ai.model",
                "startTimeUnixNano": "1760000000000000000",
                "endTimeUnixNano": "1760000001000000000",
                "attributes": [
                    _kv("conversation_id", "sess-pyd-1"),
                    _kv("pydantic_ai.all_messages_events", json.dumps(pyd_events)),
                ],
            }
        ]
    )
    tws1 = doc1.trajectories[0]
    assert tws1.session_id == "sess-pyd-1"
    assert tws1.trajectory.agent is not None
    assert tws1.trajectory.agent.system_instructions == "Be concise."
    user_steps1 = [s for s in tws1.steps if s.source == "user"]
    ag_steps1 = [s for s in tws1.steps if s.source == "agent"]
    assert user_steps1 and user_steps1[-1].message_text == "Just the number."
    assert len(ag_steps1) == 1 and ag_steps1[0].message_text == "4"

    # 2) Plain role-message array in `all_messages_events`.
    plain_msgs = [
        {"role": "system", "content": "Helper"},
        {"role": "user", "content": "Ping"},
        {"role": "assistant", "content": "Pong"},
    ]
    doc2 = _translate_strict(
        [
            {
                "traceId": "67" * 16,
                "spanId": "67" * 8,
                "name": "model_request",
                "startTimeUnixNano": "1760000000000000000",
                "endTimeUnixNano": "1760000001000000000",
                "attributes": [
                    _kv("atif.trajectory.id", "sess-pyd-2"),
                    _kv("all_messages_events", json.dumps(plain_msgs)),
                ],
            }
        ]
    )
    tws2 = doc2.trajectories[0]
    assert tws2.session_id == "sess-pyd-2"
    ag_steps2 = [s for s in tws2.steps if s.source == "agent"]
    assert len(ag_steps2) == 1 and ag_steps2[0].message_text == "Pong"


def test_session_resource_path_sentinel_tails_rejected() -> None:
    """Resource paths whose extracted session tail is a sentinel must be rejected."""
    for bad in (
        "projects/p/locations/l/sessions/default",
        "projects/p/sessions/0",
        "projects/p/sessions/unknown",
        "projects/p/locations/l/sessions/none",
    ):
        assert clean_session_id(bad) is None
    assert clean_session_id("projects/p/locations/l/sessions/sess-real") == "sess-real"


def test_session_id_precedence_and_langsmith_embedding() -> None:
    """Explicit session keys outrank `atif.trajectory.id`; LangSmith embedding is OTHER."""
    assert (
        extract_explicit_session_id(
            {"gen_ai.conversation.id": "sess-1", "atif.trajectory.id": "traj-abc"}
        )
        == "sess-1"
    )
    assert extract_explicit_session_id({"atif.trajectory.id": "traj-only"}) == "traj-only"

    emb = _sp(
        "embed_docs",
        attrs={"langsmith.span.kind": "embedding", "gen_ai.request.model": "text-embedding-3"},
    )
    assert classify_span(emb) == SpanKind.OTHER


def test_pydantic_ai_flat_all_messages_events_format() -> None:
    """Flat PydanticAI `all_messages_events` dicts (without body/attributes) preserve content."""
    flat_events = [
        {
            "event.name": "gen_ai.user.message",
            "content": "What is 2+2?",
            "role": "user",
            "gen_ai.message.index": 0,
        },
        {
            "event.name": "gen_ai.tool.message",
            "id": "call_1",
            "name": "get_weather",
            "content": "72F",
            "role": "tool",
        },
        {
            "event.name": "gen_ai.choice",
            "index": 0,
            "message": {"role": "assistant", "content": "4"},
            "finish_reason": "stop",
        },
    ]
    parsed_in = extract_pydantic_ai_messages(
        [{"pydantic_ai.all_messages_events": flat_events}], direction="input"
    )
    assert parsed_in is not None
    tool_msgs = [m for m in parsed_in[0] if m["role"] == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_response"]["name"] == "get_weather"
    doc = _translate_strict(
        [
            {
                "traceId": "68" * 16,
                "spanId": "68" * 8,
                "name": "chat",
                "startTimeUnixNano": "1760000000000000000",
                "endTimeUnixNano": "1760000001000000000",
                "attributes": [
                    _kv("gen_ai.conversation.id", "sess-pyd-flat"),
                    _kv("pydantic_ai.all_messages_events", json.dumps(flat_events)),
                ],
            }
        ]
    )
    tws = doc.trajectories[0]
    assert tws.session_id == "sess-pyd-flat"
    user_steps = [s for s in tws.steps if s.source == "user"]
    ag_steps = [s for s in tws.steps if s.source == "agent"]
    assert user_steps and user_steps[-1].message_text == "What is 2+2?"
    assert len(ag_steps) == 1 and ag_steps[0].message_text == "4"

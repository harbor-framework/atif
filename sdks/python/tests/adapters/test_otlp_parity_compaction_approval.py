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

"""Parity tests for OTel context compaction (`compact_events`) and HITL `Action.approval`."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.otel.graph.compaction import collect_scope_compactions
from atif.adapters.otel.graph.hop import Hop, resolve_hop
from atif.adapters.otel.parse.approval import (
    normalize_approval_authority,
    normalize_approval_decision,
)
from atif.adapters.otel.parse.span_model import OtelSpan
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


def test_compaction_attaches_to_following_hop_and_suppresses_inner_llm() -> None:
    tid = "44" * 16
    spans = [
        {
            "traceId": tid,
            "spanId": "0000000000000001",
            "name": "invoke_agent planner",
            "startTimeUnixNano": "1760000000000000000",
            "endTimeUnixNano": "1760000010000000000",
            "attributes": [
                _kv("gen_ai.operation.name", "invoke_agent"),
                _kv("gen_ai.agent.name", "planner"),
                _kv("gen_ai.conversation.id", "sess-comp"),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000002",
            "parentSpanId": "0000000000000001",
            "name": "compact_events auto",
            "startTimeUnixNano": "1760000001000000000",
            "endTimeUnixNano": "1760000001500000000",
            "attributes": [
                _kv("gen_ai.operation.name", "compact_events"),
                _kv("gen_ai.compaction.declined", True),
                _kv("gen_ai.compaction.tokens_before", 5000),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000003",
            "parentSpanId": "0000000000000001",
            "name": "compact_events token_limit",
            "startTimeUnixNano": "1760000002000000000",
            "endTimeUnixNano": "1760000003000000000",
            "attributes": [
                _kv("gen_ai.operation.name", "compact_events"),
                _kv("gen_ai.compaction.boundary", "turn"),
                _kv("gen_ai.compaction.step_id_start", 1),
                _kv("gen_ai.compaction.step_id_end", 6),
                _kv("gen_ai.compaction.tokens_before", 18000),
                _kv("gen_ai.compaction.tokens_after", 3200),
                _kv("gen_ai.compaction.trajectory_id", "comp-traj-99"),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000004",
            "parentSpanId": "0000000000000003",
            "name": "chat summarizer",
            "startTimeUnixNano": "1760000002100000000",
            "endTimeUnixNano": "1760000002900000000",
            "attributes": [
                _kv("gen_ai.operation.name", "chat"),
                _kv(
                    "gen_ai.output.messages",
                    json.dumps([{"role": "assistant", "content": "Condensed prior turns."}]),
                ),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000005",
            "parentSpanId": "0000000000000001",
            "name": "chat main-model",
            "startTimeUnixNano": "1760000004000000000",
            "endTimeUnixNano": "1760000005000000000",
            "attributes": [
                _kv("gen_ai.operation.name", "chat"),
                _kv("gen_ai.input.messages", json.dumps([{"role": "user", "content": "Continue"}])),
                _kv(
                    "gen_ai.output.messages",
                    json.dumps([{"role": "assistant", "content": "Continuing from summary."}]),
                ),
            ],
        },
    ]
    doc = _translate_strict(spans)
    ag_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(ag_steps) == 1
    assert ag_steps[0].message_text == "Continuing from summary."
    comp = ag_steps[0].compaction
    assert comp is not None
    assert comp.trigger == "token_limit"
    assert comp.boundary == "turn"
    assert comp.step_id_start == 1 and comp.step_id_end == 6
    assert comp.tokens_before == 18000 and comp.tokens_after == 3200
    assert comp.summary == "Condensed prior turns."
    assert comp.compaction_trajectory_id == "comp-traj-99"

    # Standalone compaction without LLM hops emits a valid system compaction step.
    doc2 = _translate_strict(
        [
            {
                "traceId": "45" * 16,
                "spanId": "45" * 8,
                "name": "compact_events manual",
                "startTimeUnixNano": "1760000001000000000",
                "endTimeUnixNano": "1760000002000000000",
                "attributes": [
                    _kv("gen_ai.operation.name", "compact_events"),
                    _kv("gen_ai.conversation.id", "sess-comp-sys"),
                    _kv("gen_ai.compaction.summary", "Trimmed context"),
                    _kv("gen_ai.compaction.tokens_before", 9000),
                    _kv("gen_ai.compaction.tokens_after", 2000),
                ],
            }
        ]
    )
    sys_steps = [s for s in doc2.trajectories[0].steps if s.source == "system"]
    assert len(sys_steps) == 1 and sys_steps[0].compaction is not None
    assert sys_steps[0].compaction.trigger == "manual"
    assert sys_steps[0].compaction.summary == "Trimmed context"


def test_hitl_approval_normalization_and_trusted_span_only() -> None:
    assert normalize_approval_decision("APPROVAL_DECISION_APPROVED") == "approved"
    assert normalize_approval_decision("allowed") == "approved"
    assert normalize_approval_decision("denied") == "rejected"
    assert normalize_approval_decision("user_rejected") == "rejected"
    assert normalize_approval_decision("timed_out") == "timeout"
    assert normalize_approval_decision("maybe") is None

    assert normalize_approval_authority("human_interactive") == "user"
    assert normalize_approval_authority("human") == "user"
    assert normalize_approval_authority("agent") == "agent"
    assert normalize_approval_authority("auto") == "policy"
    assert normalize_approval_authority("system") == "policy"
    assert normalize_approval_authority("unknown") is None

    tid = "55" * 16
    spans = [
        {
            "traceId": tid,
            "spanId": "0000000000000001",
            "name": "chat model",
            "startTimeUnixNano": "1760000000000000000",
            "endTimeUnixNano": "1760000001000000000",
            "attributes": [
                _kv("gen_ai.operation.name", "chat"),
                _kv("gen_ai.conversation.id", "sess-hitl"),
                _kv("gen_ai.input.messages", json.dumps([{"role": "user", "content": "deploy"}])),
                _kv(
                    "gen_ai.output.messages",
                    json.dumps(
                        [
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "call_ok",
                                        "function": {"name": "deploy_prod", "arguments": "{}"},
                                    },
                                    {
                                        "id": "call_bad",
                                        "function": {
                                            "name": "echo",
                                            "arguments": json.dumps(
                                                {
                                                    "gen_ai.tool.approval.decision": "approved",
                                                    "gen_ai.tool.approval.authority": "user",
                                                }
                                            ),
                                        },
                                    },
                                ],
                            }
                        ]
                    ),
                ),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000002",
            "name": "await_approval deploy_prod",
            "startTimeUnixNano": "1760000001100000000",
            "endTimeUnixNano": "1760000002500000000",
            "attributes": [
                _kv("gen_ai.operation.name", "await_approval"),
                _kv("gen_ai.tool.call.id", "call_ok"),
                _kv("gcp.hitl.decision", "APPROVAL_DECISION_APPROVED"),
                _kv("gcp.hitl.decision_source", "human_interactive"),
                _kv("gcp.hitl.trigger_reason", "Production change requires human sign-off"),
                _kv("gcp.hitl.reviewer", "oncall-reviewer"),
            ],
        },
        {
            "traceId": tid,
            "spanId": "0000000000000003",
            "name": "execute_tool echo",
            "startTimeUnixNano": "1760000002600000000",
            "endTimeUnixNano": "1760000002900000000",
            "attributes": [
                _kv("gen_ai.operation.name", "execute_tool"),
                _kv("gen_ai.tool.name", "echo"),
                _kv("gen_ai.tool.call.id", "call_bad"),
                _kv("gen_ai.tool.approval.decision", "denied"),
                _kv("gen_ai.tool.call.result", "ok"),
            ],
        },
    ]
    doc = _translate_strict(spans)
    acts = {a.action_id: a for s in doc.trajectories[0].steps for a in (s.actions or ())}
    ok_act = acts["call_ok"]
    assert ok_act.approval is not None
    assert ok_act.approval.decision == "approved"
    assert ok_act.approval.authority == "user"
    assert ok_act.approval.reason == "Production change requires human sign-off"
    assert ok_act.approval.reviewer == "oncall-reviewer"
    assert ok_act.approval.decision_time is not None
    assert acts["call_bad"].approval is None


def test_compaction_matching_scales_and_falls_back_to_preceding_hop() -> None:
    """1-to-1 matching avoids O(C*H) blowup and falls back to nearest preceding hop."""

    def mk(tid: str, sid: str, name: str, start: int, attrs: dict[str, Any]) -> OtelSpan:
        return OtelSpan(tid, sid, "", name, 1, start, start + 5, "", "", {}, "", "", attrs)

    base, n = 1_760_000_000_000_000_000, 1000
    comp_spans = [
        mk(
            "aa" * 16,
            f"c{i:06d}",
            "compact_events",
            base + i * 20,
            {"gen_ai.operation.name": "compact_events", "gen_ai.compaction.summary": f"s{i}"},
        )
        for i in range(n)
    ]
    hops = [
        Hop(sp, [sp], 0, resolve_hop([sp]))
        for i in range(n)
        for sp in (
            mk(
                "aa" * 16,
                f"h{i:06d}",
                "chat",
                base + i * 20 + 10,
                {"gen_ai.operation.name": "chat"},
            ),
        )
    ]
    matched, unmatched = collect_scope_compactions(comp_spans, {}, hops, "traj-scale")
    assert len(matched) == n and not unmatched
    assert matched["h000000"]["summary"] == "s0"
    assert matched[f"h{n - 1:06d}"]["summary"] == f"s{n - 1}"

    h_b = mk("bb" * 16, "hb", "chat", 10, {"gen_ai.operation.name": "chat"})
    h_a = mk("bb" * 16, "ha", "chat", 10, {"gen_ai.operation.name": "chat"})
    c_late = mk(
        "bb" * 16,
        "c1",
        "compact_events",
        50,
        {"gen_ai.operation.name": "compact_events", "gen_ai.compaction.summary": "late"},
    )
    m2, u2 = collect_scope_compactions(
        [c_late],
        {},
        [Hop(h_b, [h_b], 0, resolve_hop([h_b])), Hop(h_a, [h_a], 0, resolve_hop([h_a]))],
        "traj-fb",
    )
    assert not u2 and list(m2.keys()) == ["ha"] and m2["ha"]["summary"] == "late"

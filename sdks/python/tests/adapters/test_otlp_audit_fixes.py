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

"""Regression tests for OTLP P0-1, P0-2, and P1-12..18 (decode, hop resolution, errors)."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters.otel.emit.emit_llm import emit_hop_step
from atif.adapters.otel.graph.hop import Hop, resolve_hop
from atif.adapters.otel.graph.hop_grouping import collect_hops, timing_span
from atif.adapters.otel.graph.prompt_index import ScopePromptIndex
from atif.adapters.otel.graph.scope import ScopeMap
from atif.adapters.otel.graph.scope_helpers import Scope
from atif.adapters.otel.parse.flavors import parse_indexed_messages
from atif.adapters.otel.parse.metadata import is_span_error
from atif.adapters.otel.parse.semconv import extract_model_meta_from_attrs
from atif.adapters.otel.parse.span_model import (
    OtelSpan,
    ParsedOtelLogRecord,
    TrajectoryState,
)
from atif.adapters.otel.staging import _normalize_span_kind_str
from atif.adapters.otel.wire.decode import decode_otlp_logs_payload
from atif.adapters.otel.wire.json_norm import (
    normalize_id,
    parse_nano_int,
    unwrap_any_value,
)

from .helpers_otlp_pb import pb_fixed64_f64, pb_kv_raw, pb_len, pb_log_request_with_body, pb_str


def _sp(span_id: str, **kw: Any) -> OtelSpan:
    defaults: dict[str, Any] = {
        "trace_id": "01" * 16,
        "span_id": span_id,
        "parent_span_id": "",
        "name": "chat",
        "kind": 1,
        "start_ns": 100,
        "end_ns": 200,
        "start_ts": "2026-01-01T00:00:00Z",
        "end_ts": "2026-01-01T00:00:01Z",
        "resource_attrs": {},
        "scope_name": "",
        "scope_version": "",
        "attrs": {},
        "has_end_time": True,
    }
    defaults.update(kw)
    return OtelSpan(**defaults)


def _log(**kw: Any) -> ParsedOtelLogRecord:
    defaults: dict[str, Any] = {
        "trace_id": "tr1",
        "span_id": "",
        "time_ns": 100,
        "ts": "2026-01-01T00:00:00Z",
        "event_name": "",
        "body": None,
        "attrs": {},
        "resource_attrs": {},
        "scope_name": "test",
        "index": 0,
    }
    defaults.update(kw)
    return ParsedOtelLogRecord(**defaults)


def test_p0_1_and_p1_14_15_hop_resolution() -> None:
    ev_sp = _sp(
        "s1",
        attrs={
            "gen_ai.operation.name": "chat",
            "gen_ai.input.messages_ref": "gs://b/in.json",
            "gen_ai.response.finish_reasons": "[]",
        },
        events=[
            {
                "name": "gen_ai.client.inference.operation.details",
                "attributes": {
                    "gen_ai.input.messages": [{"role": "user", "content": "from-event"}],
                    "gen_ai.output.messages": [{"role": "assistant", "content": "reply-event"}],
                },
            }
        ],
    )
    hop = resolve_hop([ev_sp])
    assert hop.input_msgs[0]["parts"] == [{"text": "from-event"}]
    assert hop.output_msgs[0]["parts"] == [{"text": "reply-event"}]
    assert "gen_ai.input.messages" not in hop.unresolved_refs
    assert hop.finish_reason is None

    outer = _sp("o1", attrs={"gen_ai.response.model": "outer-model"})
    inner = _sp(
        "i1",
        parent_span_id="o1",
        attrs={"gen_ai.response.model": "inner-model"},
        logs=[
            _log(
                body={"gen_ai.output.messages": [{"role": "assistant", "content": "from-body"}]},
                attrs={"gen_ai.output.messages": [{"role": "assistant", "content": "from-attr"}]},
            )
        ],
    )
    merged = resolve_hop([outer, inner])
    assert merged.eff_attrs["gen_ai.response.model"] == "inner-model"
    assert merged.output_msgs[0]["parts"] == [{"text": "from-body"}]


def test_p0_2_parallel_and_zero_ts_siblings_not_collapsed() -> None:
    r1 = _sp(
        "a",
        start_ns=0,
        end_ns=0,
        attrs={"gen_ai.output.messages": [{"role": "assistant", "content": "A"}]},
    )
    r2 = _sp(
        "b",
        start_ns=0,
        end_ns=0,
        attrs={"gen_ai.output.messages": [{"role": "assistant", "content": "B"}]},
    )
    rmap = {"a": r1, "b": r2}
    assert len(collect_hops([r1, r2], rmap, ScopeMap.build([r1, r2], rmap))) == 2

    ag = _sp(
        "ag",
        name="invoke_agent main",
        start_ns=0,
        end_ns=1000,
        attrs={"gen_ai.operation.name": "invoke_agent"},
    )
    p1 = _sp(
        "p1",
        parent_span_id="ag",
        start_ns=100,
        end_ns=500,
        attrs={"gen_ai.output.messages": [{"role": "assistant", "content": "X"}]},
    )
    p2 = _sp(
        "p2",
        parent_span_id="ag",
        start_ns=150,
        end_ns=400,
        attrs={"gen_ai.output.messages": [{"role": "assistant", "content": "Y"}]},
    )
    pmap = {"ag": ag, "p1": p1, "p2": p2}
    assert len(collect_hops([ag, p1, p2], pmap, ScopeMap.build([ag, p1, p2], pmap))) == 2

    # Empty wrapper enclosing inner sibling still merges; timing_span picks smallest duration.
    wrap = _sp(
        "w", parent_span_id="ag", start_ns=100, end_ns=500, attrs={"gen_ai.operation.name": "chat"}
    )
    inner = _sp(
        "in",
        parent_span_id="ag",
        start_ns=150,
        end_ns=350,
        attrs={
            "gen_ai.operation.name": "chat",
            "gen_ai.output.messages": [{"role": "assistant", "content": "Z"}],
        },
    )
    wmap = {"ag": ag, "w": wrap, "in": inner}
    hops = collect_hops([ag, wrap, inner], wmap, ScopeMap.build([ag, wrap, inner], wmap))
    assert len(hops) == 1
    assert timing_span(Hop(wrap, [inner, wrap], 0, hops[0].content)).span_id == "in"

    # Dangling-parent orphans and start_ns=0 spans are not merged.
    o1 = _sp("o1", parent_span_id="missing", start_ns=100, end_ns=500)
    o2 = _sp("o2", parent_span_id="missing", start_ns=150, end_ns=300)
    assert (
        len(
            collect_hops(
                [o1, o2], {"o1": o1, "o2": o2}, ScopeMap.build([o1, o2], {"o1": o1, "o2": o2})
            )
        )
        == 2
    )
    z1 = _sp("z1", parent_span_id="ag", start_ns=0, end_ns=500)
    z2 = _sp("z2", parent_span_id="ag", start_ns=100, end_ns=300)
    zmap = {"ag": ag, "z1": z1, "z2": z2}
    assert len(collect_hops([ag, z1, z2], zmap, ScopeMap.build([ag, z1, z2], zmap))) == 2

    # Empty wrapper with two overlapping children having distinct response_ids keeps both separate.
    c1 = _sp(
        "c1", parent_span_id="ag", start_ns=120, end_ns=300, attrs={"gen_ai.response.id": "r1"}
    )
    c2 = _sp(
        "c2", parent_span_id="ag", start_ns=140, end_ns=320, attrs={"gen_ai.response.id": "r2"}
    )
    cmap = {"ag": ag, "w": wrap, "c1": c1, "c2": c2}
    assert (
        len(collect_hops([ag, wrap, c1, c2], cmap, ScopeMap.build([ag, wrap, c1, c2], cmap))) == 2
    )


def test_p1_12_13_16_17_18_wire_semconv_and_errors() -> None:
    # Protobuf native kvlist with "stringValue" key is NOT double-unwrapped; NaN double -> None.
    kv_entries = (
        pb_len(1, pb_kv_raw("stringValue", pb_str(1, "hello")))
        + pb_len(1, pb_kv_raw("other", pb_str(1, "kept")))
        + pb_len(1, pb_kv_raw("bad_dbl", pb_fixed64_f64(4, float("nan"))))
    )
    req = pb_log_request_with_body(pb_len(6, kv_entries))
    decoded = decode_otlp_logs_payload(req, content_type="application/x-protobuf")
    body = decoded["resource_logs"][0]["scope_logs"][0]["log_records"][0]["body"]
    assert body == {"stringValue": "hello", "other": "kept", "bad_dbl": None}

    with pytest.raises(ValueError, match="longer"):
        normalize_id([1] * 100)
    assert unwrap_any_value({"boolValue": "false"}) is False
    assert unwrap_any_value({"bytesValue": "héllo"}) == "héllo"
    assert parse_nano_int(True) == 0
    assert parse_nano_int("1700000000000000001.0") == 1700000000000000001
    assert parse_nano_int(-5) == 0

    vertex_model = "projects/p/locations/us-central1/publishers/google/models/gemini-4-neon"
    meta = extract_model_meta_from_attrs(
        {"gen_ai.provider.name": "gcp.vertex.agent", "gen_ai.response.model": vertex_model}
    )
    assert meta == {"name": "gemini-4-neon", "provider": "google"}

    idx_msgs = parse_indexed_messages(
        {"gen_ai.prompt.².content": "x"}, "gen_ai.prompt", default_role="user", strip_message=False
    )
    assert idx_msgs == []
    assert _normalize_span_kind_str(True) is None
    assert is_span_error("2", {}) is True
    assert is_span_error(0, {"gcp.label.error.type": "RateLimit"}) is True

    # Inner span error not masked by outer OK wrapper; unfinished span omits duration_ms.
    outer = _sp(
        "o1",
        status_code=1,
        start_ns=100,
        end_ns=100,
        has_end_time=False,
        attrs={"gen_ai.operation.name": "chat"},
    )
    inner = _sp(
        "i1",
        parent_span_id="o1",
        status_code=2,
        status_message="Quota exceeded on inner",
        start_ns=100,
        end_ns=100,
        has_end_time=False,
        attrs={"error.type": "RateLimit"},
    )
    hop = Hop(outer, [outer, inner], 0, resolve_hop([outer, inner]))
    out_evs: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    emit_hop_step(
        trace_id=outer.trace_id,
        hop=hop,
        hi=0,
        hops=[hop],
        assigned_tools=[],
        unpaired_children=[],
        span_by_id={"o1": outer, "i1": inner},
        scopes=ScopeMap([Scope()], {}),
        root_traj_id=outer.trace_id,
        t_state=TrajectoryState(outer.trace_id, "s1", "ag"),
        used_action_ids=set(),
        action_of_tool={},
        lifted_mcp_by_span_id={},
        cwd="",
        env_name=None,
        next_event_id=lambda p: p,
        out_events=out_evs,
        nested_tools_by_parent={},
        prompt_index=ScopePromptIndex([hop], [0]),
        hop_pos=0,
    )
    ag_step = out_evs[-1][1]["event"]["step"]
    assert ag_step["error"]["message"] == "Quota exceeded on inner"
    assert "duration_ms" not in ag_step.get("metrics", {})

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

"""Multi-source content resolution for one logical LLM hop."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..parse.classify import log_event_name
from ..parse.flavors import (
    extract_indexed_messages,
    extract_vercel_ai_input,
    extract_vercel_ai_output,
)
from ..parse.messages import (
    DETAILS_ATTR_KEYS,
    FALLBACK_INPUT_KEYS,
    FALLBACK_OUTPUT_KEYS,
    INPUT_ATTR_KEYS,
    OUTPUT_ATTR_KEYS,
    REF_ATTR_PAIRS,
    SYSTEM_ATTR_KEYS,
    extract_details_payload,
    merge_span_details,
)
from ..parse.msg_norm import extract_system_text, normalize_message_list
from ..parse.pydantic_ai import extract_pydantic_ai_messages
from ..parse.reasoning import allows_implicit_adk_reasoning
from ..parse.salvage import attr_get, attr_str, decode_payload
from ..parse.span_model import OtelSpan, ParsedOtelLogRecord
from .hop_events import collect_event_and_log_messages, extract_finish_reason

_DETAILS_EVENT_NAME = "gen_ai.client.inference.operation.details"


def _span_event_detail_maps(sp: OtelSpan) -> list[dict[str, Any]]:
    maps: list[dict[str, Any]] = []
    for ev in sp.events:
        if ev.get("name") != _DETAILS_EVENT_NAME:
            continue
        raw_a = ev.get("attributes")
        ev_attrs: Mapping[str, Any] = raw_a if isinstance(raw_a, Mapping) else {}
        combined = {k: v for k, v in ev_attrs.items() if v is not None}
        content_map = extract_details_payload(ev_attrs.get("gen_ai.event.content"))
        for k, v in content_map.items():
            if v is not None:
                combined[k] = v
        if combined:
            maps.append(combined)
    return maps


@dataclass
class HopContent:
    """Resolved prompt, response, system instructions, refs, and merged attrs for one LLM hop."""

    input_msgs: list[dict[str, Any]] = field(default_factory=list)
    input_source: str | None = None
    output_msgs: list[dict[str, Any]] = field(default_factory=list)
    output_source: str | None = None
    system_text: str | None = None
    finish_reason: str | None = None
    truncated: list[str] = field(default_factory=list)
    unresolved_refs: dict[str, str] = field(default_factory=dict)
    eff_attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class Hop:
    """One logical LLM call (outer wrapper + nested/overlapping LLM spans + resolved content)."""

    primary: OtelSpan
    group: list[OtelSpan]
    scope: int
    content: HopContent


@dataclass(frozen=True)
class _Candidate:
    msgs: list[dict[str, Any]]
    source: str
    truncated: bool


def _pick_candidate(cands: Sequence[_Candidate]) -> _Candidate | None:
    fallback: _Candidate | None = None
    for cand in cands:
        if not cand.msgs:
            continue
        if not cand.truncated:
            return cand
        if fallback is None:
            fallback = cand
    return fallback


def _attr_candidates(
    maps: Sequence[Mapping[str, Any]],
    keys: Sequence[str],
    *,
    default_role: str,
    source: str,
    out: list[_Candidate],
    implicit_reasoning: bool = True,
) -> None:
    for amap in maps:
        for key in keys:
            dec = decode_payload(attr_get(amap, key))
            if dec is not None:
                msgs = normalize_message_list(
                    dec.value, default_role=default_role, implicit_reasoning=implicit_reasoning
                )
                if msgs:
                    out.append(_Candidate(msgs=msgs, source=source, truncated=dec.truncated))


def _merge_hop_attrs(
    group: Sequence[OtelSpan],
    event_details_by_span: Mapping[int, Sequence[Mapping[str, Any]]],
    logs: Sequence[ParsedOtelLogRecord],
    body_maps: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Merges attrs outer-to-inner so inner spans, detail events, and log bodies win."""
    eff: dict[str, Any] = {}
    for sp in group:
        for k, v in merge_span_details(sp).items():
            if v is not None and (k not in eff or eff[k] in (None, "", [])):
                eff[k] = v
    for sp in group:
        for k, v in sp.attrs.items():
            if v is not None and v not in ("", []):
                eff[k] = v
        for ev_map in event_details_by_span.get(id(sp), ()):
            for k, v in ev_map.items():
                if v is not None and v not in ("", []):
                    eff[k] = v
    for rec in logs:
        for k, v in rec.attrs.items():
            if v is not None and v not in ("", []):
                eff[k] = v
    for bm in body_maps:
        for k, v in bm.items():
            if v is not None and v not in ("", []):
                eff[k] = v
    return eff


def _resolve_inputs(
    hop: HopContent,
    span_maps: Sequence[Mapping[str, Any]],
    log_maps: Sequence[Mapping[str, Any]],
    legacy_in: list[dict[str, Any]],
    *,
    implicit_reasoning: bool = True,
) -> None:
    cands: list[_Candidate] = []

    def add(maps: Sequence[Mapping[str, Any]], keys: Sequence[str], src: str) -> None:
        _attr_candidates(
            maps,
            keys,
            default_role="user",
            source=src,
            out=cands,
            implicit_reasoning=implicit_reasoning,
        )

    add(span_maps, INPUT_ATTR_KEYS, "span")
    idx_in = extract_indexed_messages(
        span_maps,
        openinference_prefix="llm.input_messages",
        openllmetry_prefix="gen_ai.prompt",
        default_role="user",
        implicit_reasoning=implicit_reasoning,
    )
    if idx_in is not None:
        cands.append(_Candidate(msgs=idx_in[0], source=idx_in[1], truncated=False))
    if vercel_in := extract_vercel_ai_input(span_maps, implicit_reasoning=implicit_reasoning):
        cands.append(_Candidate(msgs=vercel_in[0], source="vercel_ai", truncated=vercel_in[1]))
    add(log_maps, INPUT_ATTR_KEYS, "log")
    add(span_maps, ("gcp.vertex.agent.llm_request",), "adk_llm_request")
    if legacy_in:
        cands.append(_Candidate(msgs=legacy_in, source="log_events", truncated=False))
    if pyd_in := extract_pydantic_ai_messages(
        span_maps, direction="input", implicit_reasoning=implicit_reasoning
    ):
        cands.append(_Candidate(msgs=pyd_in[0], source="pydantic_ai", truncated=pyd_in[1]))
    add(span_maps, FALLBACK_INPUT_KEYS, "span")
    add(log_maps, FALLBACK_INPUT_KEYS, "log")

    picked = _pick_candidate(cands)
    if picked is None:
        return
    hop.input_source = picked.source
    if picked.truncated:
        hop.truncated.append("input")
    sys_chunks: list[str] = []
    for msg in picked.msgs:
        if msg["role"] in ("system", "developer"):
            txt = "\n\n".join(str(p["text"]) for p in msg["parts"] if p.get("text"))
            if txt.strip():
                sys_chunks.append(txt.strip())
        else:
            hop.input_msgs.append(msg)
    if sys_chunks:
        hop.system_text = "\n\n".join(sys_chunks)


def _resolve_outputs(
    hop: HopContent,
    span_maps: Sequence[Mapping[str, Any]],
    log_maps: Sequence[Mapping[str, Any]],
    legacy_out: list[dict[str, Any]],
    *,
    implicit_reasoning: bool = True,
) -> None:
    cands: list[_Candidate] = []

    def add(maps: Sequence[Mapping[str, Any]], keys: Sequence[str], src: str) -> None:
        _attr_candidates(
            maps,
            keys,
            default_role="assistant",
            source=src,
            out=cands,
            implicit_reasoning=implicit_reasoning,
        )

    add(span_maps, OUTPUT_ATTR_KEYS, "span")
    if (vercel_out := extract_vercel_ai_output(span_maps)) is not None:
        cands.append(_Candidate(msgs=vercel_out[0], source="vercel_ai", truncated=vercel_out[1]))
    idx_out = extract_indexed_messages(
        span_maps,
        openinference_prefix="llm.output_messages",
        openllmetry_prefix="gen_ai.completion",
        default_role="assistant",
        implicit_reasoning=implicit_reasoning,
    )
    if idx_out is not None:
        cands.append(_Candidate(msgs=idx_out[0], source=idx_out[1], truncated=False))
    add(log_maps, OUTPUT_ATTR_KEYS, "log")
    add(span_maps, ("gcp.vertex.agent.llm_response",), "adk_llm_response")
    if legacy_out:
        cands.append(_Candidate(msgs=legacy_out, source="log_events", truncated=False))
    if pyd_out := extract_pydantic_ai_messages(
        span_maps, direction="output", implicit_reasoning=implicit_reasoning
    ):
        cands.append(_Candidate(msgs=pyd_out[0], source="pydantic_ai", truncated=pyd_out[1]))
    add(span_maps, FALLBACK_OUTPUT_KEYS, "span")
    add(log_maps, FALLBACK_OUTPUT_KEYS, "log")

    picked = _pick_candidate(cands)
    if picked is None:
        return
    hop.output_source = picked.source
    if picked.truncated:
        hop.truncated.append("output")
    hop.output_msgs = [m for m in picked.msgs if m["role"] not in ("system", "developer", "user")]


def resolve_hop(group: Sequence[OtelSpan]) -> HopContent:
    """Resolves prompt, output, system instructions, finish reason, and refs for one LLM hop."""
    hop = HopContent()
    inner_first = list(reversed(group))
    event_details_by_span = {id(sp): _span_event_detail_maps(sp) for sp in inner_first}
    span_maps: list[Mapping[str, Any]] = []
    for sp in inner_first:
        ev_maps = event_details_by_span[id(sp)]
        if ev_maps:
            span_maps.extend(reversed(ev_maps))
        span_maps.append(sp.attrs)
    logs = sorted(
        (rec for sp in inner_first for rec in sp.logs), key=lambda r: (r.time_ns, r.index)
    )
    body_maps: list[dict[str, Any]] = []
    for rec in logs:
        b = extract_details_payload(rec.body)
        if not b:
            continue
        if log_event_name(rec) == _DETAILS_EVENT_NAME or any(
            attr_get(b, k) is not None for k in DETAILS_ATTR_KEYS
        ):
            body_maps.append(b)
    log_maps: list[Mapping[str, Any]] = [*body_maps, *(rec.attrs for rec in logs)]
    hop.eff_attrs = _merge_hop_attrs(group, event_details_by_span, logs, body_maps)
    scope_name = next((sp.scope_name for sp in inner_first if sp.scope_name), "")
    implicit = allows_implicit_adk_reasoning(hop.eff_attrs, scope_name)
    legacy_in, legacy_out, ev_sys = collect_event_and_log_messages(
        inner_first, logs, implicit_reasoning=implicit
    )

    _resolve_inputs(hop, span_maps, log_maps, legacy_in, implicit_reasoning=implicit)
    _resolve_outputs(hop, span_maps, log_maps, legacy_out, implicit_reasoning=implicit)

    all_maps = (*span_maps, *log_maps)
    for amap in all_maps:
        found_sys = next(
            (txt for k in SYSTEM_ATTR_KEYS if (txt := extract_system_text(attr_get(amap, k)))),
            None,
        )
        if found_sys:
            hop.system_text = found_sys
            break
    else:
        if ev_sys and hop.system_text is None:
            hop.system_text = ev_sys

    hop.finish_reason = extract_finish_reason(span_maps, log_maps, logs, spans=inner_first)

    resolved_bases = {
        base_key
        for _, base_key in REF_ATTR_PAIRS
        if any(
            (dec := decode_payload(attr_get(amap, base_key))) is not None and not dec.truncated
            for amap in all_maps
        )
    }
    if hop.input_msgs and "input" not in hop.truncated:
        resolved_bases.add("gen_ai.input.messages")
    if hop.output_msgs and "output" not in hop.truncated:
        resolved_bases.add("gen_ai.output.messages")
    sys_trunc = any(
        (d := decode_payload(attr_get(m, "gen_ai.system_instructions"))) is not None and d.truncated
        for m in all_maps
    )
    if hop.system_text and not sys_trunc:
        resolved_bases.add("gen_ai.system_instructions")
    for amap in all_maps:
        for ref_key, base_key in REF_ATTR_PAIRS:
            if base_key not in resolved_bases and (uri := attr_str(amap, (ref_key,))):
                hop.unresolved_refs.setdefault(base_key, uri)
    return hop

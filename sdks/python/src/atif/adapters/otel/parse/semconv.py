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

"""OpenTelemetry GenAI/ecosystem model, tool definition, and status semantic conventions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .classify import is_llm_span
from .errors import error_info_category, is_error_finish_reason, is_explicit_ok_status
from .flavor_meta import extract_flavor_model_params, extract_flavor_raw_tools
from .messages import merge_span_details
from .metadata import (
    build_environment_definitions,
    build_error_info,
    collect_evaluations,
    extract_span_error_info,
    is_span_error,
)
from .salvage import (
    attr_get,
    attr_str,
    decode_payload,
    is_empty_json_literal,
    parse_json_strict_safe,
    sanitize_json_value,
)
from .span_model import OtelSpan
from .stop_reason import map_otel_stop_reason

_FRAMEWORK_PROVIDERS = frozenset({"langchain", "langgraph", "gcp.vertex.agent", "openai"})
_GENERIC_MODEL_PATH_SEGMENTS = frozenset({"models", "endpoints", "versions", "deployments"})


def extract_model_meta_from_attrs(attrs: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extracts ATIF `ModelMetadata` from OTel GenAI/OpenInference/Vercel attributes."""
    raw_model = attr_str(
        attrs, ("gen_ai.response.model", "gen_ai.request.model", "llm.model_name", "ai.model.id")
    )
    provider_name = attr_str(
        attrs, ("gen_ai.provider.name", "gen_ai.system", "llm.provider", "ai.model.provider")
    )
    model_name = raw_model
    if raw_model and "/" in raw_model:
        segs = [s.strip() for s in raw_model.split("/") if s.strip()]
        if len(segs) >= 2:
            tail = segs[-1]
            vendor: str | None = None
            if len(segs) >= 4 and segs[-2].lower() == "models" and segs[-4].lower() == "publishers":
                vendor = segs[-3]
            elif segs[-2].lower() not in _GENERIC_MODEL_PATH_SEGMENTS:
                vendor = segs[-2]
            if vendor and (provider_name is None or provider_name.lower() in _FRAMEWORK_PROVIDERS):
                provider_name = vendor
            model_name = tail

    reasoning_effort = attr_str(
        attrs, ("gen_ai.request.reasoning_effort", "openai.request.reasoning_effort")
    )
    params = extract_flavor_model_params(attrs)
    param_keys = (
        ("temperature", "gen_ai.request.temperature"),
        ("top_p", "gen_ai.request.top_p"),
        ("top_k", "gen_ai.request.top_k"),
        ("max_tokens", "gen_ai.request.max_tokens"),
        ("frequency_penalty", "gen_ai.request.frequency_penalty"),
        ("presence_penalty", "gen_ai.request.presence_penalty"),
        ("stop_sequences", "gen_ai.request.stop_sequences"),
        ("seed", "gen_ai.request.seed"),
        ("output_type", "gen_ai.output.type"),
        ("choice_count", "gen_ai.request.choice.count"),
    )
    for out_k, src_k in param_keys:
        val = attr_get(attrs, src_k)
        if val is None or val == "":
            continue
        clean_val = sanitize_json_value(val)
        if clean_val is not None and clean_val != "":
            params[out_k] = clean_val
    if not (model_name or provider_name or reasoning_effort or params):
        return None
    meta: dict[str, Any] = {}
    if model_name:
        meta["name"] = model_name
    if provider_name:
        meta["provider"] = provider_name
    if reasoning_effort:
        meta["reasoning_effort"] = reasoning_effort
    if params:
        meta["parameters"] = sanitize_json_value(params)
    return meta


def extract_tool_definitions_from_attrs(attrs: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extracts deduplicated ATIF `ToolDefinition` dicts from all supported OTel flavors."""
    raw_items: list[Any] = []
    raw = attr_get(attrs, "gen_ai.tool.definitions")
    if isinstance(raw, str):
        dec = decode_payload(raw)
        raw = dec.value if dec is not None else None
    if isinstance(raw, Mapping):  # a single definition (e.g. a one-line JSON Lines ref)
        raw = [raw]
    if isinstance(raw, list):
        raw_items.extend(raw)
    raw_items.extend(extract_flavor_raw_tools(attrs))

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_item in raw_items:
        if isinstance(raw_item, str):
            dec_item = decode_payload(raw_item)
            item = dec_item.value if dec_item is not None else None
        else:
            item = raw_item
        if not isinstance(item, Mapping):
            continue
        raw_fn = item.get("function")
        fn: Mapping[str, Any] = raw_fn if isinstance(raw_fn, Mapping) else item
        tname = str(fn.get("name") or item.get("name") or "").strip()
        if not tname or tname in seen:
            continue
        seen.add(tname)
        td: dict[str, Any] = {"name": tname}
        desc = fn.get("description") or item.get("description")
        if desc is not None and str(desc).strip():
            td["description"] = str(desc).strip()
        schema = (
            fn.get("parameters")
            or fn.get("input_schema")
            or fn.get("inputSchema")
            or item.get("parameters")
            or item.get("input_schema")
            or item.get("inputSchema")
        )
        if isinstance(schema, str):
            p_schema = parse_json_strict_safe(schema)
            schema = p_schema if isinstance(p_schema, Mapping) else None
        if isinstance(schema, Mapping):
            td["input_schema"] = sanitize_json_value(dict(schema))
        out.append(td)
    return out


def resolve_trajectory_tools_and_skills(
    gov_span: OtelSpan,
    traj_spans: Sequence[OtelSpan],
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    """Collects deduplicated `ToolDefinition` and `SkillDefinition` entries across spans."""
    tools_by_name: dict[str, dict[str, Any]] = {}
    skills_by_name: dict[str, dict[str, Any]] = {}

    for sp in (gov_span, *traj_spans):
        eff = merge_span_details(sp) if sp.events or sp.logs else sp.attrs
        for td in extract_tool_definitions_from_attrs(eff):
            tools_by_name.setdefault(td["name"], td)
        sname = attr_str(eff, ("gen_ai.skill.name", "skill.name"))
        if sname:
            sdesc = attr_str(eff, ("gen_ai.skill.description", "skill.description"))
            sk_obj: dict[str, Any] = {"name": sname}
            if sdesc:
                sk_obj["description"] = sdesc
            skills_by_name.setdefault(sname, sk_obj)

    return (
        list(tools_by_name.values()) or None,
        list(skills_by_name.values()) or None,
    )


def _merge_model_meta(
    primary: dict[str, Any], fallback: Mapping[str, Any] | None
) -> dict[str, Any]:
    if not fallback:
        return primary
    merged = {**fallback, **primary}
    if isinstance(fallback.get("parameters"), Mapping) and isinstance(
        primary.get("parameters"), Mapping
    ):
        merged["parameters"] = {**fallback["parameters"], **primary["parameters"]}
    return merged


def _span_eff_attrs(sp: OtelSpan) -> Mapping[str, Any]:
    return merge_span_details(sp) if (sp.events or sp.logs) else sp.attrs


def resolve_trajectory_model_meta(
    gov_span: OtelSpan,
    traj_spans: Sequence[OtelSpan],
) -> dict[str, Any] | None:
    """Finds the best-effort `ModelMetadata` across governing, LLM, and fallback spans."""
    meta = extract_model_meta_from_attrs(
        _span_eff_attrs(gov_span)
    ) or extract_model_meta_from_attrs(gov_span.resource_attrs)
    if meta and meta.get("name"):
        return meta
    for sp in traj_spans:
        if is_llm_span(sp):
            cand = extract_model_meta_from_attrs(_span_eff_attrs(sp))
            if cand and cand.get("name"):
                return _merge_model_meta(cand, meta)
    for sp in traj_spans:
        cand = extract_model_meta_from_attrs(_span_eff_attrs(sp))
        if cand:
            return _merge_model_meta(cand, meta)
    return meta


def extract_agent_version(sp: OtelSpan) -> str | None:
    """Extracts agent/service version string from span or resource attributes."""
    return attr_str(sp.attrs, ("gen_ai.agent.version", "agent.version")) or attr_str(
        sp.resource_attrs, ("gen_ai.agent.version", "agent.version", "service.version")
    )


def _extract_finish_reason_attr(attrs: Mapping[str, Any]) -> str | None:
    for key in (
        "gen_ai.response.finish_reasons",
        "gen_ai.response.finish_reason",
        "ai.response.finishReason",
    ):
        val = attr_get(attrs, key)
        if isinstance(val, list):
            items = [
                item.strip()
                for item in val
                if isinstance(item, str) and item.strip() and not is_empty_json_literal(item)
            ]
            if items:
                return next((x for x in items if is_error_finish_reason(x)), items[0])
        elif isinstance(val, str):
            stripped = val.strip()
            if not stripped or is_empty_json_literal(stripped):
                continue
            dec = decode_payload(stripped)
            if dec is not None and isinstance(dec.value, list):
                items = [
                    item.strip()
                    for item in dec.value
                    if isinstance(item, str) and item.strip() and not is_empty_json_literal(item)
                ]
                if items:
                    return next((x for x in items if is_error_finish_reason(x)), items[0])
                continue
            return stripped
    return None


def build_trajectory_status_fields(gov_span: OtelSpan) -> dict[str, Any]:
    """Derives Trajectory `status` and structured `error` from an enclosing agent/root span."""
    raw_finish = _extract_finish_reason_attr(gov_span.attrs)
    err_info = extract_span_error_info(gov_span, finish_reason=raw_finish)
    cat = error_info_category(err_info)
    if map_otel_stop_reason(raw_finish, errored=err_info is not None, error_category=cat) == (
        "cancelled"
    ):
        return {"status": "cancelled"}
    if err_info is not None:
        return {"status": "failed", "error": err_info}
    if gov_span.has_end_time and not is_llm_span(gov_span):
        return {"status": "completed"}
    if gov_span.has_end_time and is_explicit_ok_status(gov_span.status_code):
        return {"status": "completed"}
    return {}


def build_agent_meta_from_spans(
    agent_name: str,
    gov_span: OtelSpan,
    traj_spans: Sequence[OtelSpan],
    *,
    check_resource_agent_id: bool = False,
) -> dict[str, Any]:
    """Builds the ATIF `Trajectory.agent` metadata block from governing and member spans."""
    agent_meta: dict[str, Any] = {"name": agent_name}
    ag_id = attr_str(gov_span.attrs, ("gen_ai.agent.id", "agent.id"))
    if ag_id is None and check_resource_agent_id:
        ag_id = attr_str(gov_span.resource_attrs, ("gen_ai.agent.id",))
    if ag_id:
        agent_meta["identifier"] = ag_id
    ag_ver = extract_agent_version(gov_span)
    if ag_ver:
        agent_meta["version"] = ag_ver
    ag_model = resolve_trajectory_model_meta(gov_span, traj_spans)
    if ag_model:
        agent_meta["model"] = ag_model
    ag_tools, ag_skills = resolve_trajectory_tools_and_skills(gov_span, traj_spans)
    if ag_tools:
        agent_meta["tools"] = ag_tools
    if ag_skills:
        agent_meta["skills"] = ag_skills
    return agent_meta


__all__ = [
    "build_agent_meta_from_spans",
    "build_environment_definitions",
    "build_error_info",
    "build_trajectory_status_fields",
    "collect_evaluations",
    "extract_agent_version",
    "extract_model_meta_from_attrs",
    "extract_span_error_info",
    "extract_tool_definitions_from_attrs",
    "is_span_error",
    "map_otel_stop_reason",
    "resolve_trajectory_model_meta",
    "resolve_trajectory_tools_and_skills",
]

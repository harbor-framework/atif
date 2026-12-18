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

"""OpenTelemetry span classification (`SpanKind`) and re-exported identity helpers."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from .classify_names import (
    DELEGATION_TOOL_NAMES,
    EVENT_NAME_KEYS,
    TOOL_CALL_ID_KEYS,
    TOOL_NAME_KEYS,
    TOOL_TYPE_KEYS,
    clean_call_id,
    explicit_agent_name,
    extract_tool_call_id,
    extract_tool_name,
    is_a2a_span,
    is_compaction_span,
    is_delegation_tool,
    is_merged_tool_span,
    is_placeholder_call_id,
    log_event_name,
    resolve_agent_name,
)
from .salvage import attr_get, attr_str
from .span_model import INFERENCE_SPAN_EVENT_NAMES, LLM_SIGNAL_ATTR_KEYS, OtelSpan

__all__ = [
    "DELEGATION_TOOL_NAMES",
    "EVENT_NAME_KEYS",
    "TOOL_CALL_ID_KEYS",
    "TOOL_NAME_KEYS",
    "TOOL_TYPE_KEYS",
    "SpanKind",
    "classify_span",
    "clean_call_id",
    "explicit_agent_name",
    "extract_tool_call_id",
    "extract_tool_name",
    "is_a2a_span",
    "is_compaction_span",
    "is_delegation_tool",
    "is_llm_span",
    "is_merged_tool_span",
    "is_placeholder_call_id",
    "is_tool_span",
    "log_event_name",
    "resolve_agent_name",
]


class SpanKind(StrEnum):
    """High-level semantic category of an OpenTelemetry span."""

    LLM = "llm"
    TOOL = "tool"
    AGENT = "agent"
    OTHER = "other"


_VERCEL_LLM_OPS = frozenset(
    {
        "ai.generatetext.dogenerate",
        "ai.streamtext.dostream",
        "ai.generateobject.dogenerate",
        "ai.streamobject.dostream",
    }
)
_VERCEL_AGENT_OPS = frozenset(
    {
        "ai.generatetext",
        "ai.streamtext",
        "ai.generateobject",
        "ai.streamobject",
    }
)
_OI_KIND_MAP: Mapping[str, SpanKind] = MappingProxyType(
    {
        "llm": SpanKind.LLM,
        "tool": SpanKind.TOOL,
        "retriever": SpanKind.TOOL,
        "reranker": SpanKind.TOOL,
        "agent": SpanKind.AGENT,
        "chain": SpanKind.AGENT,
        "workflow": SpanKind.AGENT,
        "embedding": SpanKind.OTHER,
    }
)
_LS_KIND_MAP: Mapping[str, SpanKind] = MappingProxyType(
    {
        "llm": SpanKind.LLM,
        "tool": SpanKind.TOOL,
        "retriever": SpanKind.TOOL,
        "chain": SpanKind.AGENT,
        "agent": SpanKind.AGENT,
        "embedding": SpanKind.OTHER,
    }
)
_TL_KIND_MAP: Mapping[str, SpanKind] = MappingProxyType(
    {
        "llm": SpanKind.LLM,
        "tool": SpanKind.TOOL,
        "workflow": SpanKind.AGENT,
        "agent": SpanKind.AGENT,
        "task": SpanKind.AGENT,
    }
)


def _classify_by_operation(sp: OtelSpan) -> SpanKind | None:
    op = (attr_str(sp.attrs, ("gen_ai.operation.name",)) or "").lower()
    if op in ("chat", "generate_content", "text_completion", "completion", "call_llm", "generate"):
        return SpanKind.LLM
    if op in (
        "invoke_agent",
        "invoke_workflow",
        "execute_agent",
        "execute_task",
        "create_agent",
        "subagent",
    ):
        return SpanKind.AGENT
    if op in ("embeddings", "compact_events"):
        return SpanKind.OTHER
    if is_a2a_span(sp) and explicit_agent_name(sp) is not None:
        return SpanKind.AGENT
    if op in ("execute_tool", "tool", "await_approval"):
        return SpanKind.TOOL
    return None


def _classify_by_flavor_kind(sp: OtelSpan) -> SpanKind | None:
    for attr_key, kind_map in (
        ("openinference.span.kind", _OI_KIND_MAP),
        ("langsmith.span.kind", _LS_KIND_MAP),
        ("traceloop.span.kind", _TL_KIND_MAP),
    ):
        kind_val = (attr_str(sp.attrs, (attr_key,)) or "").lower()
        if kind_val in kind_map:
            return kind_map[kind_val]
    ai_op = (attr_str(sp.attrs, ("ai.operationId",)) or "").lower()
    if ai_op == "ai.toolcall":
        return SpanKind.TOOL
    if ai_op in _VERCEL_LLM_OPS:
        return SpanKind.LLM
    if ai_op in _VERCEL_AGENT_OPS:
        return SpanKind.AGENT
    return None


def _classify_by_name_or_attrs(sp: OtelSpan) -> SpanKind:
    if is_compaction_span(sp):
        return SpanKind.OTHER
    name_l = sp.name.strip().lower()
    if name_l in ("call_llm", "chat", "text_completion") or name_l.startswith(
        ("generate_content", "chat ", "call_llm ", "text_completion ")
    ):
        return SpanKind.LLM
    if name_l.startswith(
        ("execute_tool", "await_approval", "tools/call ", "tool:", "tool.")
    ) or name_l.endswith(".tool"):
        return SpanKind.TOOL
    if (
        name_l.startswith(
            (
                "invoke_agent",
                "invoke_workflow",
                "agenttool",
                "subagent:",
                "execute_task ",
                "agent run ",
            )
        )
        or name_l in ("execute_task", "agent run")
        or name_l.endswith(".workflow")
    ):
        return SpanKind.AGENT
    if any(attr_get(sp.attrs, k) is not None for k in LLM_SIGNAL_ATTR_KEYS) or any(
        ev.get("name") in INFERENCE_SPAN_EVENT_NAMES for ev in sp.events
    ):
        return SpanKind.LLM
    if attr_str(sp.attrs, TOOL_NAME_KEYS):
        return SpanKind.TOOL
    return SpanKind.OTHER


def classify_span(sp: OtelSpan) -> SpanKind:
    """Classifies an OTel span into `LLM`, `TOOL`, `AGENT`, or `OTHER`."""
    return (
        _classify_by_operation(sp) or _classify_by_flavor_kind(sp) or _classify_by_name_or_attrs(sp)
    )


def is_llm_span(sp: OtelSpan) -> bool:
    """Returns True when `classify_span(sp)` is `SpanKind.LLM`."""
    return classify_span(sp) == SpanKind.LLM


def is_tool_span(sp: OtelSpan) -> bool:
    """Returns True when `classify_span(sp)` is `SpanKind.TOOL`."""
    return classify_span(sp) == SpanKind.TOOL

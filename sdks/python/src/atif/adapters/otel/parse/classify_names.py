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

"""Span identity, agent/tool name extraction, and A2A/compaction/merged-tool predicates."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .salvage import attr_str, is_pure_digits
from .span_model import OtelSpan, ParsedOtelLogRecord

_A2A_SPLIT_RE = re.compile(r"[./ :\-]+")

TOOL_NAME_KEYS: tuple[str, ...] = (
    "gen_ai.tool.name",
    "mcp.tool.name",
    "tool.name",
    "ai.toolCall.name",
)
TOOL_CALL_ID_KEYS: tuple[str, ...] = (
    "gen_ai.tool.call.id",
    "tool.call.id",
    "tool_call.id",
    "ai.toolCall.id",
)
TOOL_TYPE_KEYS: tuple[str, ...] = ("gen_ai.tool.type", "tool.type")
EVENT_NAME_KEYS: tuple[str, ...] = ("event.name", "gcp.label.event.name", "gen_ai.event.name")

DELEGATION_TOOL_NAMES = frozenset(
    {
        "invoke_subagent",
        "invoke_agent",
        "invoke_workflow",
        "transfer_to_agent",
        "handoff_to_agent",
        "delegate_to_agent",
        "call_agent",
        "call_subagent",
        "run_subagent",
        "spawn_agent",
    }
)
_PLACEHOLDER_CALL_IDS = frozenset({"", "<not specified>", "none", "null", "n/a"})


def is_placeholder_call_id(raw_id: Any) -> bool:
    """Returns True when a tool call id is empty or a sentinel placeholder."""
    if raw_id is None:
        return True
    return str(raw_id).strip().lower() in _PLACEHOLDER_CALL_IDS


def clean_call_id(raw_id: Any) -> str | None:
    """Returns a trimmed non-placeholder call id, or `None`."""
    if is_placeholder_call_id(raw_id):
        return None
    return str(raw_id).strip()


def is_a2a_span(sp: OtelSpan) -> bool:
    """Returns True when `sp` represents an Agent-to-Agent (A2A) protocol boundary span."""
    rpc_sys = attr_str(sp.attrs, ("rpc.system",))
    if rpc_sys and rpc_sys.lower() == "a2a":
        return True
    if any(k.removeprefix("gcp.label.").startswith("a2a.") for k in sp.attrs):
        return True
    return any(seg == "a2a" for seg in _A2A_SPLIT_RE.split(sp.name.lower()) if seg)


def is_compaction_span(sp: OtelSpan) -> bool:
    """Returns True when `sp` represents a `compact_events` context compaction span."""
    op = (attr_str(sp.attrs, ("gen_ai.operation.name",)) or "").lower()
    if op == "compact_events":
        return True
    sname = sp.name.strip().lower()
    return sname == "compact_events" or sname.startswith("compact_events ")


def is_merged_tool_span(sp: OtelSpan) -> bool:
    """Returns True for synthetic merged parallel tool wrapper spans."""
    tname = (attr_str(sp.attrs, ("gen_ai.tool.name", "tool.name")) or "").lower()
    sname = sp.name.strip().lower()
    return (
        tname == "(merged tools)"
        or sname in ("execute_tool (merged)", "execute_tool (merged tools)")
        or sname.startswith("execute_tool (merged)")
        or sname.endswith("(merged tools)")
    )


def explicit_agent_name(sp: OtelSpan) -> str | None:
    """Extracts an explicit non-numeric agent name from span attributes or span name."""
    name_attr = attr_str(
        sp.attrs,
        (
            "gen_ai.agent.name",
            "gen_ai.subagent.name",
            "gen_ai.workflow.name",
            "gcp.vertex.agent.name",
            "agent.name",
            "openinference.agent.name",
        ),
    )
    if name_attr and not is_pure_digits(name_attr):
        return name_attr

    s_name = sp.name.strip()
    for prefix in (
        "invoke_agent ",
        "create_agent ",
        "invoke_workflow ",
        "agenttool ",
        "subagent:",
        "invoke_agent:",
    ):
        if s_name.lower().startswith(prefix):
            rest = s_name[len(prefix) :].strip()
            if rest and not is_pure_digits(rest):
                return rest

    op = (attr_str(sp.attrs, ("gen_ai.operation.name",)) or "").lower()
    is_non_agent_op = (
        op in ("execute_task", "execute_tool", "tool")
        or s_name.lower() == "execute_task"
        or s_name.lower().startswith("execute_task ")
    )
    if not is_non_agent_op:
        wf_name = attr_str(sp.attrs, ("traceloop.workflow.name", "ai.telemetry.functionId"))
        if wf_name and not is_pure_digits(wf_name):
            return wf_name
        if s_name.lower().endswith(".workflow"):
            base = s_name[: -len(".workflow")].strip()
            if base and not is_pure_digits(base):
                return base
    return None


def extract_tool_name(sp: OtelSpan) -> str:
    """Extracts the canonical raw tool name from a tool span."""
    found = attr_str(sp.attrs, TOOL_NAME_KEYS)
    if found:
        return found
    tl_kind = (attr_str(sp.attrs, ("traceloop.span.kind",)) or "").lower()
    if tl_kind == "tool":
        tl_name = attr_str(sp.attrs, ("traceloop.entity.name",))
        if tl_name:
            return tl_name
    s_name = sp.name.strip()
    low = s_name.lower()
    for pfx in ("execute_tool ", "tools/call ", "await_approval "):
        if low.startswith(pfx):
            rest = s_name[len(pfx) :].strip()
            if rest:
                return rest
    if low.endswith(".tool"):
        base = s_name[: -len(".tool")].strip()
        if base:
            return base
    return s_name or "tool"


def is_delegation_tool(sp: OtelSpan) -> bool:
    """Returns True when a tool span represents an agent delegation or routing handoff tool."""
    ttype = attr_str(sp.attrs, TOOL_TYPE_KEYS)
    if ttype and ttype.lower() == "agenttool":
        return True
    return extract_tool_name(sp).lower() in DELEGATION_TOOL_NAMES


def log_event_name(rec: ParsedOtelLogRecord) -> str | None:
    """Resolves a log record's event name from `event_name`, `event.name`, or `gcp.label.*`."""
    if rec.event_name and rec.event_name.strip():
        return rec.event_name.strip()
    return attr_str(rec.attrs, EVENT_NAME_KEYS)


def resolve_agent_name(
    spans: Sequence[OtelSpan],
    logs: Sequence[ParsedOtelLogRecord],
    *,
    override: str | None = None,
) -> str:
    """Resolves the display agent name for a scope or trace."""
    if override and override.strip():
        return override.strip()
    for sp in spans:
        explicit = explicit_agent_name(sp)
        if explicit:
            return explicit
    for rec in logs:
        ag = attr_str(
            rec.attrs, ("gen_ai.agent.name", "gen_ai.subagent.name", "gcp.vertex.agent.name")
        )
        if ag and not is_pure_digits(ag):
            return ag
    for sp in spans:
        svc = attr_str(sp.resource_attrs, ("gen_ai.agent.name", "service.name"))
        if svc and not is_pure_digits(svc):
            return svc
    for sp in spans:
        svc = attr_str(sp.resource_attrs, ("service.name",))
        if svc:
            return svc
        if sp.scope_name:
            return sp.scope_name
    return "otel-agent"


def extract_tool_call_id(attrs: Mapping[str, Any]) -> str | None:
    """Returns a non-placeholder tool call ID from `attrs`, if present."""
    return clean_call_id(attr_str(attrs, TOOL_CALL_ID_KEYS))

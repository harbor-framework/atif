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

"""Gateway MCP child-span lifting and suppression for OTel tool spans."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping

from atif.adapters._common import clean_mcp_server_name

from ..parse.classify import is_llm_span, is_merged_tool_span, is_tool_span
from ..parse.messages import merge_span_details
from ..parse.salvage import attr_str
from ..parse.span_model import OtelSpan


def _is_gateway_mcp_child(ch: OtelSpan, parent_tool_sp: OtelSpan) -> bool:
    if is_llm_span(ch):
        return False
    ch_m = (attr_str(ch.attrs, ("mcp.method.name",)) or "").lower()
    if ch_m == "tools/call" or ch.name.strip().lower().startswith("tools/call"):
        return True
    if attr_str(
        ch.attrs,
        (
            "mcp.server.name",
            "gen_ai.mcp.server.name",
            "mcp.tool.name",
            "gcp.mcp.server.destination.id",
            "gcp.resource.destination.id",
        ),
    ):
        return True
    p_tool = attr_str(parent_tool_sp.attrs, ("gen_ai.tool.name", "tool.name")) or ""
    c_tool = attr_str(ch.attrs, ("gen_ai.tool.name", "tool.name")) or ""
    return bool(
        c_tool
        and p_tool
        and c_tool != p_tool
        and not p_tool.lower().startswith("invoke_subagent")
        and attr_str(ch.attrs, ("server.address",))
    )


def suppress_gateway_mcp_spans(
    trace_spans_sorted: list[OtelSpan],
    children_map: Mapping[str, list[OtelSpan]],
    span_traj: Mapping[str, str],
    root_traj_id: str,
) -> tuple[set[str], dict[str, dict[str, str]]]:
    """Lifts child gateway MCP attributes onto enclosing tool spans and returns suppressed IDs."""
    suppressed_ids: set[str] = set()
    lifted_mcp: dict[str, dict[str, str]] = {}
    for sp in trace_spans_sorted:
        if (
            not is_tool_span(sp)
            or is_merged_tool_span(sp)
            or (sp.span_id and sp.span_id in suppressed_ids)
        ):
            continue
        sp_tid = span_traj.get(sp.span_id, root_traj_id)
        queue: deque[OtelSpan] = deque(children_map.get(sp.span_id, []) if sp.span_id else [])
        visited: set[str] = {sp.span_id} if sp.span_id else set()
        while queue:
            ch = queue.popleft()
            if ch.span_id:
                if ch.span_id in visited:
                    continue
                visited.add(ch.span_id)
            if span_traj.get(ch.span_id, root_traj_id) != sp_tid:
                continue
            if is_llm_span(ch):
                continue
            if _is_gateway_mcp_child(ch, sp):
                if ch.span_id:
                    suppressed_ids.add(ch.span_id)
                ch_eff = merge_span_details(ch) if (ch.events or ch.logs) else ch.attrs
                slot = lifted_mcp.setdefault(sp.span_id, {})
                srv = clean_mcp_server_name(
                    attr_str(
                        ch_eff,
                        (
                            "mcp.server.name",
                            "gen_ai.mcp.server.name",
                            "gen_ai.tool.server",
                            "gcp.mcp.server.destination.id",
                            "gcp.resource.destination.id",
                        ),
                    )
                )
                if srv and "server_name" not in slot:
                    slot["server_name"] = srv
                addr = attr_str(ch_eff, ("server.address",)) or ""
                if addr and "server_address" not in slot:
                    slot["server_address"] = addr
                ch_sname = ch.name.strip()
                tail = (
                    ch_sname.split(" ", 1)[1].strip()
                    if ch_sname.lower().startswith("tools/call ")
                    else ""
                )
                mtool = (
                    attr_str(ch_eff, ("mcp.tool.name", "gen_ai.tool.name", "tool.name"))
                    or tail
                    or ""
                )
                if mtool and "tool_name" not in slot:
                    slot["tool_name"] = mtool
            if ch.span_id:
                queue.extend(children_map.get(ch.span_id, []))
    return suppressed_ids, lifted_mcp

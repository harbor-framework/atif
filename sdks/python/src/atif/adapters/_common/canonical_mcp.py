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

"""MCP prefix parsing, sentinel server filtering, and canonical MCP helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present
from atif.adapters._common.normalize import attr_first_present

_MCP_ARG_KEYS = (
    "ServerName",
    "server_name",
    "serverName",
    "mcp_server",
    "server_resource_name",
)
_MCP_PROVIDER_ARG_KEYS = (*_MCP_ARG_KEYS, "providerIdentifier")
_MCP_ATTR_KEYS = ("mcp.server.name", "gen_ai.mcp.server.name", "gen_ai.tool.server")

_MCP_SENTINEL_SERVERS = frozenset(
    {
        "",
        "unknown",
        "default",
        "default_mcp",
        "none",
        "null",
        "undefined",
    }
)


def clean_mcp_server_name(val: Any) -> str | None:
    """Normalizes an MCP server name, returning `None` for empty or sentinel values."""
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    s_low = s.lower()
    if s_low in _MCP_SENTINEL_SERVERS or s_low.endswith(":mcp:default"):
        return None
    return s


def _split_underscore_mcp_tool(rest: str) -> tuple[str | None, str] | None:
    if "_" not in rest:
        return None
    segs = rest.split("_")
    if len(segs) >= 3:
        norm0 = segs[0].replace("-", "_")
        rem = "_".join(segs[1:])
        if norm0 and rem.startswith(norm0 + "_"):
            tool = rem[len(norm0) + 1 :]
            if tool:
                return clean_mcp_server_name(f"{segs[0]}_{norm0}"), tool
        if "-" in segs[1]:
            tool = "_".join(segs[2:])
            if tool:
                return clean_mcp_server_name(f"{segs[0]}_{segs[1]}"), tool
    raw_srv, tool = rest.split("_", 1)
    return (clean_mcp_server_name(raw_srv), tool) if tool else None


def split_adapter_mcp_tool_name(tool_name: str) -> tuple[str | None, str] | None:
    """Splits case-insensitive `mcp__`, `mcp-`, or `mcp_` into `(server_or_none, tool)`."""
    t = (tool_name or "").strip()
    t_low = t.lower()
    if t_low.startswith("mcp__"):
        parts = t.split("__", 2)
        if len(parts) == 3 and parts[2]:
            return clean_mcp_server_name(parts[1]), parts[2]
        return None
    if t_low.startswith("mcp-"):
        rest = t[4:]
        if "__" in rest:
            raw_srv, tool = rest.split("__", 1)
        elif "-" in rest:
            raw_srv, tool = rest.split("-", 1)
        elif "_" in rest:
            raw_srv, tool = rest.split("_", 1)
        else:
            return None
        tool_clean = tool.strip()
        if not raw_srv.strip() or not tool_clean:
            return None
        return clean_mcp_server_name(raw_srv), tool_clean
    if t_low.startswith("mcp_") and t_low not in ("mcp_tool", "mcp_tool_call"):
        return _split_underscore_mcp_tool(t[4:])
    return None


def parse_adapter_mcp_tool_name(tool_name: str) -> tuple[str, str] | None:
    """Extracts `(server_name, unprefixed_tool)` from `mcp__`, `mcp-`, or `mcp_` prefixes."""
    split = split_adapter_mcp_tool_name(tool_name)
    if split is not None and split[0] is not None:
        return split[0], split[1]
    return None


def sanitize_mcp_in_canonical(canon: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strips sentinel `mcp.server_name` (`unknown`/`default`/empty) from canonical dicts."""
    if canon is None:
        return None
    mcp_obj = canon.get("mcp")
    if isinstance(mcp_obj, Mapping):
        clean_srv = clean_mcp_server_name(mcp_obj.get("server_name"))
        if clean_srv is None:
            canon = {k: v for k, v in canon.items() if k != "mcp"}
            if not any(k not in ("type", "reason", "extensions") for k in canon):
                return None
        elif clean_srv != mcp_obj.get("server_name"):
            canon = dict(canon)
            canon["mcp"] = {**dict(mcp_obj), "server_name": clean_srv}
    return canon


def extract_explicit_mcp_server(
    args: Mapping[str, Any],
    attrs: Mapping[str, Any] | None = None,
    *,
    allow_provider_id: bool = False,
    allow_server_key: bool = False,
) -> str | None:
    """Extracts a validated MCP server name from tool args or span attributes."""
    keys = _MCP_PROVIDER_ARG_KEYS if allow_provider_id else _MCP_ARG_KEYS
    if allow_server_key:
        keys = (*keys, "server")
    raw = first_present(args, *keys)
    if raw is None and isinstance(attrs, Mapping):
        raw = attr_first_present(attrs, *_MCP_ATTR_KEYS)
    return clean_mcp_server_name(raw)


def resolve_mcp_context(
    tool_name: str,
    t_lower: str,
    args: Mapping[str, Any],
    attrs: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Resolves `(effective_tool_lower, mcp_provenance)` from name, args, and attrs."""
    split = split_adapter_mcp_tool_name(tool_name)
    if split is not None:
        srv, unprefixed = split
        eff_lower = unprefixed.lower()
        if srv is not None:
            return eff_lower, {"server_name": srv, "tool_name": unprefixed}
        clean_srv = extract_explicit_mcp_server(args, attrs)
        if clean_srv is not None:
            m_tool = str(first_present(args, "ToolName", "tool_name", "toolName") or unprefixed)
            return eff_lower, {"server_name": clean_srv, "tool_name": m_tool}
        return eff_lower, None
    clean_srv = extract_explicit_mcp_server(args, attrs)
    if clean_srv is not None:
        m_tool = str(first_present(args, "ToolName", "tool_name", "toolName") or tool_name)
        return t_lower, {"server_name": clean_srv, "tool_name": m_tool}
    return t_lower, None

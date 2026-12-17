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

"""ATIF-E action builders and tool execution span emitters for OTel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common import clean_mcp_server_name
from atif.adapters._common._helpers import safe_optional_int
from atif.adapters._common.canonical import canonicalize_action

from ..parse.approval import extract_span_approval
from ..parse.errors import DescendantError
from ..parse.metadata import build_error_info, extract_span_error_info, is_span_error
from ..parse.reasoning import OTEL_EXT_NS
from ..parse.salvage import attr_int, attr_str
from ..parse.span_model import OtelSpan
from .emit_tool_parts import (
    TOOL_ARG_KEYS,
    TOOL_RESULT_KEYS,
    build_tool_output_parts,
    subagent_delegation_action,
    tool_span_arguments,
    tool_span_result,
)

__all__ = [
    "TOOL_ARG_KEYS",
    "TOOL_RESULT_KEYS",
    "build_completed_tool_action",
    "build_tool_output_parts",
    "enrich_mcp_and_skill",
    "subagent_delegation_action",
    "tool_span_arguments",
    "tool_span_result",
]


def enrich_mcp_and_skill(
    *,
    sp: OtelSpan,
    tool_name: str,
    eff_attrs: Mapping[str, Any],
    lifted_mcp: Mapping[str, str] | None,
    canonical: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Attaches MCP provenance, span-level skill metadata, and `com.harborframework.otel` exts."""
    mcp_server = clean_mcp_server_name(
        attr_str(
            eff_attrs,
            (
                "mcp.server.name",
                "gen_ai.mcp.server.name",
                "gen_ai.tool.server",
                "gcp.mcp.server.destination.id",
                "gcp.resource.destination.id",
            ),
        )
        or (lifted_mcp.get("server_name") if lifted_mcp else None)
    )
    server_addr = (
        attr_str(eff_attrs, ("server.address",))
        or str((lifted_mcp.get("server_address") if lifted_mcp else "") or "").strip()
    )
    lifted_tool_name = (
        attr_str(eff_attrs, ("mcp.tool.name",))
        or str((lifted_mcp.get("tool_name") if lifted_mcp else "") or "").strip()
    )
    if mcp_server is None and lifted_mcp and server_addr:
        mcp_server = server_addr
    if mcp_server:
        canonical = dict(canonical) if canonical is not None else {"type": "mcp_tool"}
        mcp_obj: dict[str, Any] = {
            "server_name": mcp_server,
            "tool_name": lifted_tool_name or tool_name,
        }
        if server_addr:
            mcp_obj["server_identifier"] = server_addr
        canonical["mcp"] = mcp_obj

    skill_name = attr_str(eff_attrs, ("gen_ai.skill.name", "skill.name")) or ""
    if skill_name:
        if canonical is None:
            canonical = {"type": "skill_activate", "skill_activate": {"skill_name": skill_name}}
        else:
            for sk_key in ("skill_activate", "skill_reference", "skill_script"):
                if isinstance(canonical.get(sk_key), dict) and not canonical[sk_key].get(
                    "skill_name"
                ):
                    canonical[sk_key]["skill_name"] = skill_name

    otel_act_ext: dict[str, Any] = {"trace_id": sp.trace_id, "span_id": sp.span_id}
    if mcp_server:
        otel_act_ext["mcp_server_name"] = mcp_server
    if server_addr:
        otel_act_ext["mcp_server_address"] = server_addr
    if lifted_tool_name:
        otel_act_ext["mcp_tool_name"] = lifted_tool_name
    if skill_name:
        otel_act_ext["skill_name"] = skill_name
    act_exts: dict[str, Any] = {OTEL_EXT_NS: otel_act_ext}
    if skill_name:
        act_exts["com.harborframework.otel.skill"] = {"name": skill_name}
    return canonical, act_exts


def build_completed_tool_action(  # noqa: PLR0913 - structured tool action builder
    *,
    action_id: str,
    tool_name: str,
    sp: OtelSpan,
    eff_attrs: Mapping[str, Any],
    nested: Sequence[OtelSpan] = (),
    args_dict: dict[str, Any] | None = None,
    cwd: str = "",
    lifted_mcp: Mapping[str, str] | None = None,
    child_subagent: tuple[str, str] | None = None,
    env_name: str | None = None,
    descendant_error: DescendantError | None = None,
) -> tuple[dict[str, Any], bool]:
    """Builds a completed ATIF v2.0 `Action` dict from a tool span as `(action, settled)`."""
    eff_args = args_dict if args_dict is not None else tool_span_arguments(sp, eff_attrs)
    raw_result = tool_span_result(sp, nested, eff_attrs)
    err_info = extract_span_error_info(
        sp,
        eff_attrs=eff_attrs,
        child_spans=nested,
        descendant_error=descendant_error,
        default_message="Tool execution failed",
        default_category="tool_error",
    )
    approval = extract_span_approval(sp)
    if approval is None:
        for nsp in nested:
            approval = extract_span_approval(nsp)
            if approval is not None:
                break

    exit_code = attr_int(eff_attrs, ("exit_code", "process.exit_code"))
    if isinstance(raw_result, Mapping) and exit_code is None:
        exit_code = safe_optional_int(raw_result.get("exit_code"))
    errored = err_info is not None or is_span_error(sp.status_code, eff_attrs)
    if exit_code is not None and exit_code != 0:
        errored = True
        if err_info is None:
            err_info = build_error_info(
                f"Tool exited with code {exit_code}",
                code=f"exit_code_{exit_code}",
                category="tool_error",
            )
    if errored and err_info is None:
        err_info = build_error_info("Tool execution failed", category="tool_error")

    out_parts = build_tool_output_parts(
        raw_result, error_message=err_info["message"] if err_info is not None else None
    )
    canonical = canonicalize_action(
        tool_name, eff_args, cwd=cwd, exit_code=exit_code, extra_attrs=eff_attrs
    )
    canonical, act_exts = enrich_mcp_and_skill(
        sp=sp,
        tool_name=tool_name,
        eff_attrs=eff_attrs,
        lifted_mcp=lifted_mcp,
        canonical=canonical,
    )
    if child_subagent is not None:
        child_tid, child_agent = child_subagent
        if canonical is None or canonical.get("type") in ("subagent", "mcp_tool", "extension"):
            sub_canon: dict[str, Any] = {
                "type": "subagent",
                "subagent": {"trajectory_id": child_tid, "agent_name": child_agent},
            }
            if canonical is not None and "mcp" in canonical:
                sub_canon["mcp"] = canonical["mcp"]
            canonical = sub_canon
        else:
            act_exts[OTEL_EXT_NS]["subagent_trajectory_id"] = child_tid
            act_exts[OTEL_EXT_NS]["subagent_name"] = child_agent

    act_payload: dict[str, Any] = {
        "action_id": action_id,
        "type": "tool",
        "name": tool_name,
        "errored": errored,
        "start_time": sp.start_ts,
        "end_time": sp.end_ts,
        "extensions": act_exts,
    }
    if env_name:
        act_payload["environment_name"] = env_name
    if eff_args:
        act_payload["arguments"] = eff_args
    if approval is not None:
        act_payload["approval"] = approval
    if out_parts is not None:
        act_payload["output"] = out_parts
    if errored and err_info is not None:
        act_payload["error"] = err_info
    if canonical is not None:
        act_payload["canonical"] = canonical
    settled = raw_result is not None or errored
    return act_payload, settled

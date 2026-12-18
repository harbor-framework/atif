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

"""Pure-dict canonical action normalization for zero-dependency harness adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import (
    first_present,
    infer_canonical_type,
    parse_codex_apply_patch,
    parse_json_safe,
    unwrap_cursor_tool_call,
)
from atif.adapters._common.canonical_builders import (
    COMPLEX_DISPATCH,
    canon_script_exec,
    canon_shell,
    canon_shell_send_input,
    eval_spec,
)
from atif.adapters._common.canonical_mcp import (
    extract_explicit_mcp_server,
    resolve_mcp_context,
    sanitize_mcp_in_canonical,
    split_adapter_mcp_tool_name,
)
from atif.adapters._common.canonical_rules import (
    MANAGE_TASK_ALIAS,
    REQUIRED_SPEC_FIELDS,
    SCRIPT_TOOLS,
    SHELL_INPUT_TOOLS,
    SHELL_LANGS,
    SHELL_TOOLS,
    SIMPLE_SPEC_DISPATCH,
)
from atif.adapters._common.canonical_skill_helpers import extract_otel_skill_slug
from atif.adapters._common.canonical_skills import match_skill_or_subagent_action

_MAX_MCP_UNWRAP_DEPTH = 4
_MULTI_TOOLS = frozenset({"multi_tool_use.parallel", "parallel", "batch", "multi"})
_MCP_WRAPPER_NAMES = frozenset({"call_mcp_tool", "mcp_tool", "mcptoolcall", "mcp_tool_call"})
_MCP_WRAP_KEYS = frozenset(
    {
        "ServerName",
        "server_name",
        "serverName",
        "mcp_server",
        "server",
        "providerIdentifier",
        "ToolName",
        "tool_name",
        "toolName",
        "tool",
        "Arguments",
        "arguments",
        "ToolArguments",
        "args",
    }
)


def _map_multi(args: Mapping[str, Any], cwd: str, depth: int) -> dict[str, Any] | None:
    raw_calls = (
        args.get("tool_uses")
        or args.get("tool_calls")
        or args.get("actions")
        or args.get("invocations")
    )
    if depth >= _MAX_MCP_UNWRAP_DEPTH or not isinstance(raw_calls, list):
        return {"type": "multi", "multi": {"actions": []}}
    sub_actions: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        sub_name = str(item.get("recipient_name") or item.get("tool") or item.get("name") or "")
        sub_name = sub_name.removeprefix("functions.")
        sub_args = item.get("parameters") or item.get("arguments") or item.get("input") or {}
        if not isinstance(sub_args, Mapping):
            sub_args = {}
        sub_can = _canonicalize_action_impl(
            sub_name, dict(sub_args), cwd=cwd, depth=depth + 1, allow_otel_skill_fallback=False
        )
        if sub_can is not None:
            sub_actions.append(sub_can)
    return {"type": "multi", "multi": {"actions": sub_actions}}


def _fallback_canonical_action(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    cwd: str = "",
    exit_code: int | None = None,
    extra_attrs: Mapping[str, Any] | None = None,
    depth: int = 0,
) -> dict[str, Any] | None:
    """Build an ATIF v2.0 ``CanonicalAction`` dictionary from raw tool inputs."""
    t_name = str(tool_name or "").strip()
    if not t_name:
        return None
    args = dict(arguments)
    attrs = dict(extra_attrs) if isinstance(extra_attrs, Mapping) else {}
    t_lower, mcp_prov = resolve_mcp_context(t_name, t_name.lower(), args, attrs)

    if t_lower in _MULTI_TOOLS:
        multi = _map_multi(args, cwd, depth)
        if multi is not None and mcp_prov is not None:
            multi["mcp"] = mcp_prov
        return multi

    if t_lower == "apply_patch":
        patch_raw = first_present(args, "input", "patch", "raw", "diff")
        if isinstance(patch_raw, str):
            parsed = parse_codex_apply_patch(patch_raw)
            if parsed is not None:
                if mcp_prov is not None:
                    parsed["mcp"] = mcp_prov
                return parsed

    out: dict[str, Any] = {"mcp": mcp_prov} if mcp_prov is not None else {}
    manage_op = (
        str(args.get("Action") or args.get("action") or "").lower()
        if t_lower == "manage_task"
        else ""
    )
    has_script_arg = first_present(args, "script", "code") is not None
    lang_val = str(first_present(args, "language", "lang") or "").strip().lower()
    if t_lower in SHELL_TOOLS or (has_script_arg and lang_val in SHELL_LANGS):
        out["shell_command"] = canon_shell(args, cwd, exit_code)
    elif t_lower in SHELL_INPUT_TOOLS or manage_op == "send_input":
        val = canon_shell_send_input(args)
        if val is not None:
            out["shell_send_input"] = val
    elif manage_op in MANAGE_TASK_ALIAS:
        field, specs = SIMPLE_SPEC_DISPATCH[MANAGE_TASK_ALIAS[manage_op]]
        val = eval_spec(specs, args, required_keys=REQUIRED_SPEC_FIELDS.get(field, ()))
        if val is not None:
            out[field] = val
    elif t_lower in SCRIPT_TOOLS:
        out["script_exec"] = canon_script_exec(args, exit_code)
    elif t_lower in COMPLEX_DISPATCH:
        field, fn = COMPLEX_DISPATCH[t_lower]
        val = fn(args)
        if val is not None:
            out[field] = val
    elif t_lower.endswith(".message_send"):
        _, fn = COMPLEX_DISPATCH["send_message"]
        val = fn(args)
        if val is not None:
            out["message_send"] = val
    elif has_script_arg and lang_val:
        out["script_exec"] = canon_script_exec(args, exit_code)
    elif t_lower in SIMPLE_SPEC_DISPATCH:
        field, specs = SIMPLE_SPEC_DISPATCH[t_lower]
        val = eval_spec(specs, args, required_keys=REQUIRED_SPEC_FIELDS.get(field, ()))
        if val is not None:
            out[field] = val
    elif mcp_prov is None:
        return None
    if not out:
        return None
    return infer_canonical_type(out)


def _unwrap_mcp_wrapper(
    t_name: str,
    args: dict[str, Any],
    explicit_srv: str | None,
    *,
    cwd: str,
    exit_code: int | None,
    extra_attrs: Mapping[str, Any] | None,
    depth: int,
) -> dict[str, Any] | None:
    tl_keys = (
        ("ToolName", "tool_name", "toolName", "tool")
        if t_name.lower() in _MCP_WRAPPER_NAMES
        else ("ToolName", "tool_name", "toolName")
    )
    inner_tool = str(first_present(args, *tl_keys) or "").strip()
    raw_inner_args = first_present(args, "Arguments", "arguments", "ToolArguments", "args", "input")
    if isinstance(raw_inner_args, str):
        raw_inner_args = parse_json_safe(raw_inner_args)
    inner_args = (
        dict(raw_inner_args)
        if isinstance(raw_inner_args, Mapping)
        else {k: v for k, v in args.items() if k not in _MCP_WRAP_KEYS}
    )
    mcp_prov = (
        {"server_name": explicit_srv, "tool_name": inner_tool or t_name}
        if explicit_srv is not None
        else None
    )
    if (
        inner_tool
        and inner_tool.lower() not in _MCP_WRAPPER_NAMES
        and depth < _MAX_MCP_UNWRAP_DEPTH
    ):
        sub_can = _canonicalize_action_impl(
            inner_tool,
            inner_args,
            cwd=cwd,
            exit_code=exit_code,
            extra_attrs=extra_attrs,
            depth=depth + 1,
            allow_otel_skill_fallback=(mcp_prov is None),
        )
        if sub_can is not None:
            merged = dict(sub_can)
            if mcp_prov is not None:
                merged["mcp"] = mcp_prov
            return infer_canonical_type(merged)
    return {"type": "mcp_tool", "mcp": mcp_prov} if mcp_prov is not None else None


def _pre_canonicalize_mcp_and_skills(
    tool_name: str,
    args: dict[str, Any],
    *,
    cwd: str = "",
    exit_code: int | None = None,
    extra_attrs: Mapping[str, Any] | None = None,
    depth: int = 0,
) -> tuple[bool, dict[str, Any] | None]:
    t_name = str(tool_name or "").strip()
    if not t_name:
        return True, None
    t_lower = t_name.lower()
    attrs = dict(extra_attrs) if isinstance(extra_attrs, Mapping) else {}
    raw_call_tn = args.get("toolName")
    has_call_mcp = (
        t_lower == "call"
        and isinstance(args.get("providerIdentifier"), str)
        and isinstance(raw_call_tn, str)
        and bool(raw_call_tn.strip())
    )
    allow_pid = (
        t_lower in _MCP_WRAPPER_NAMES
        or has_call_mcp
        or t_lower.startswith(("mcp__", "mcp-", "mcp_", "mcp:"))
    )
    explicit_srv = extract_explicit_mcp_server(
        args,
        attrs,
        allow_provider_id=allow_pid,
        allow_server_key=(t_lower in _MCP_WRAPPER_NAMES),
    )
    if t_lower in _MCP_WRAPPER_NAMES or has_call_mcp:
        unwrapped = _unwrap_mcp_wrapper(
            t_name,
            args,
            explicit_srv,
            cwd=cwd,
            exit_code=exit_code,
            extra_attrs=extra_attrs,
            depth=depth,
        )
        return (True, unwrapped) if unwrapped is not None else (False, None)
    split_mcp = split_adapter_mcp_tool_name(t_name)
    mcp_prov: dict[str, Any] | None = None
    eff_tool, eff_lower = t_name, t_lower
    if split_mcp is not None:
        eff_tool, eff_lower = split_mcp[1], split_mcp[1].lower()
        srv = split_mcp[0] if split_mcp[0] is not None else explicit_srv
        if srv is not None:
            mcp_prov = {"server_name": srv, "tool_name": eff_tool}
    elif explicit_srv is not None:
        mcp_prov = {"server_name": explicit_srv, "tool_name": t_name}
    skill_hit = match_skill_or_subagent_action(eff_lower, args, attrs, cwd=cwd, exit_code=exit_code)
    if skill_hit is not None:
        merged = {**skill_hit, "mcp": mcp_prov} if mcp_prov is not None else skill_hit
        return True, infer_canonical_type(merged)
    if split_mcp is not None:
        sub_can = _fallback_canonical_action(
            eff_tool, args, cwd=cwd, exit_code=exit_code, extra_attrs=extra_attrs, depth=depth
        )
        if sub_can is not None:
            merged = {**sub_can, "mcp": mcp_prov} if mcp_prov is not None else sub_can
            return True, infer_canonical_type(merged)
        return True, ({"type": "mcp_tool", "mcp": mcp_prov} if mcp_prov is not None else None)
    return False, None


def _canonicalize_action_impl(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    cwd: str = "",
    exit_code: int | None = None,
    extra_attrs: Mapping[str, Any] | None = None,
    depth: int = 0,
    allow_otel_skill_fallback: bool = True,
) -> dict[str, Any] | None:
    args_dict = dict(arguments) if isinstance(arguments, Mapping) else {}
    t_name, args_dict = unwrap_cursor_tool_call(str(tool_name or "").strip(), args_dict)
    handled, pre_res = _pre_canonicalize_mcp_and_skills(
        t_name, args_dict, cwd=cwd, exit_code=exit_code, extra_attrs=extra_attrs, depth=depth
    )
    if handled:
        result = sanitize_mcp_in_canonical(pre_res)
    else:
        result = sanitize_mcp_in_canonical(
            _fallback_canonical_action(
                t_name,
                args_dict,
                cwd=cwd,
                exit_code=exit_code,
                extra_attrs=extra_attrs,
                depth=depth,
            )
        )
    if result is None and allow_otel_skill_fallback and t_name and isinstance(extra_attrs, Mapping):
        otel_slug = extract_otel_skill_slug(extra_attrs)
        if otel_slug is not None:
            return {"type": "skill_activate", "skill_activate": {"skill_name": otel_slug}}
    return infer_canonical_type(result)


def canonicalize_action(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    cwd: str = "",
    exit_code: int | None = None,
    extra_attrs: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Normalize a harness tool call into an ATIF v2.0 ``CanonicalAction`` dict."""
    return _canonicalize_action_impl(
        tool_name, arguments, cwd=cwd, exit_code=exit_code, extra_attrs=extra_attrs
    )

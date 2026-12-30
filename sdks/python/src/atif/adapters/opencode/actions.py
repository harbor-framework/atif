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

"""Canonical action normalization for OpenCode tools."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.canonical_mcp import clean_mcp_server_name

from .norm import as_mapping, as_maps, as_seq, as_str, exit_code, nn_int

SHELL_TOOLS = frozenset({"bash", "shell"})

_TOOL_ALIASES = {
    "list": "list_dir",
    "experimental_image_generate": "generate_image",
    "patch": "apply_patch",
    "execute": "run_script",
    "handoff": "send_message",
    "codesearch": "websearch",
    "opencode_session_prompt": "send_message",
    "opencode_session_interrupt": "task_stop",
}
_ARG_ALIASES = (
    ("filePath", "file_path"),
    ("oldString", "old_string"),
    ("newString", "new_string"),
    ("patchText", "patch"),
)
_DISCOVERY_TOOLS = {
    "opencode_models": ("model", ("query", "provider")),
    "opencode_list_mcp_resources": ("mcp_resource", ("server",)),
    "opencode_read_mcp_resource": ("mcp_resource", ("uri", "server")),
}
_FILE_OPERATIONS = {
    "added": "create",
    "add": "create",
    "modified": "edit",
    "update": "edit",
    "move": "edit",
}
_EXT_GLOB_RE = re.compile(r"^\*\.([A-Za-z0-9]+)$")
_TASK_ID_RE = re.compile(r'(?:task_id: |sessionID: |<task id="|<subagent sessionID=")(ses[\w-]+)')
_MCP_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]")
_NESTED_MCP_RE = re.compile(r"^([A-Za-z0-9_-]+)\.([A-Za-z0-9_.-]+)$")
_WRITE_RESULT_RE = re.compile(r"^(Created|Wrote) file successfully(?=$|[:.\s])")


def _normalize_args(tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(args)
    for src, dst in _ARG_ALIASES:
        if src in out:
            out[dst] = out.pop(src)
    if tool in SHELL_TOOLS and "timeout" in out:
        out["timeout_ms"] = out.pop("timeout")
    elif tool == "read":
        offset, limit = nn_int(out.pop("offset", None)), nn_int(out.get("limit"))
        if offset or limit:
            start = out["line_start"] = max(offset or 1, 1)
            if limit:
                out["line_end"] = start + limit - 1
    elif tool == "subagent" and "agent" in out:
        out["agent_name"] = out["agent"]
    elif tool == "skill" and "id" in out:
        out["skill_name"] = out["id"]
    elif tool == "execute":
        out["language"] = "javascript"
        if "raw" in out:
            out["code"] = out["raw"]
    elif tool == "opencode_session_prompt":
        out["recipient"] = out.get("sessionID")
    elif tool == "opencode_session_interrupt":
        out["task_id"] = out.get("sessionID")
    elif tool == "question" and (questions := as_seq(out.get("questions"))):
        opts = [
            as_str(as_mapping(o).get("label"))
            for o in as_seq(as_mapping(questions[0]).get("options"))
        ]
        if choices := [o for o in opts if o]:
            out["options"] = choices
    return out


def _file_changes(meta: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return per-file change records from V1 and V2 edit metadata."""
    if changes := as_maps(meta.get("files")):
        return changes
    if results := as_seq(meta.get("results")):  # legacy V1 multiedit
        diffs = [as_str(as_mapping(r).get("diff")) for r in results]
        stats = [as_mapping(as_mapping(r).get("filediff")) for r in results]
        return [
            {
                "patch": "\n".join(d for d in diffs if d),
                "additions": sum(nn_int(s.get("additions")) or 0 for s in stats),
                "deletions": sum(nn_int(s.get("deletions")) or 0 for s in stats),
            }
        ]
    filediff = as_mapping(meta.get("filediff"))
    diff = meta.get("diff") or filediff.get("patch")
    return [{**filediff, "patch": diff}] if diff or filediff else []


def _norm_path(raw: str) -> str:
    path = raw.replace("\\", "/")
    return posixpath.normpath(path) if path else ""


def _is_abs_path(path: str) -> bool:
    return path.startswith("/") or (len(path) >= 3 and path[0].isalpha() and path[1:3] == ":/")


def _match_change(target: str, changes: list[Mapping[str, Any]]) -> Mapping[str, Any]:
    """Match a target path to a change without false suffix hits across sibling dirs."""
    if not (target := _norm_path(target)):
        return {}
    t_abs = _is_abs_path(target)
    entries = [
        (
            c,
            [
                p
                for k in ("file", "movePath", "filePath", "relativePath")
                if (p := _norm_path(as_str(c.get(k))))
            ],
        )
        for c in changes
    ]
    for change, cands in entries:
        if target in cands:
            return change
    for change, cands in entries:
        for cand in cands:
            if t_abs != _is_abs_path(cand):
                abs_p, rel_p = (target, cand) if t_abs else (cand, target)
                if abs_p.endswith(f"/{rel_p}"):
                    return change
    if "/" not in target:
        hits = [c for c, cands in entries if any(p.rsplit("/", 1)[-1] == target for p in cands)]
        if len(hits) == 1:
            return hits[0]
    return {}


def _enrich_file_write(
    fw: dict[str, Any], tool: str, meta: Mapping[str, Any], single: bool
) -> None:
    changes = _file_changes(meta)
    change: Mapping[str, Any] = {}
    if len(changes) == 1 and (single or tool not in ("patch", "apply_patch")):
        change = changes[0]
    elif changes:
        change = _match_change(str(fw.get("path") or ""), changes)
    patch = change.get("patch") or change.get("diff")
    if as_str(patch):
        fw["diff"] = patch
    added, deleted = nn_int(change.get("additions")), nn_int(change.get("deletions"))
    if added is not None:
        fw["lines_added"] = added
    if deleted is not None:
        fw["lines_deleted"] = deleted

    status = as_str(change.get("status")) or as_str(change.get("type"))
    if status in _FILE_OPERATIONS:
        fw["operation"] = _FILE_OPERATIONS[status]
    elif "operation" not in fw:
        if tool in ("edit", "multiedit"):
            fw["operation"] = "edit"
        elif tool == "write" and isinstance(meta.get("exists"), bool):
            fw["operation"] = "edit" if meta["exists"] else "create"


def subagent_id(
    args: Mapping[str, Any], meta: Mapping[str, Any], text: str, parent_id: str = ""
) -> str:
    """Return the child session ID of a ``task`` or ``subagent`` call."""
    for cand in (
        meta.get("sessionID"),
        meta.get("sessionId"),
        args.get("sessionID"),
        args.get("task_id"),
    ):
        if (cid := as_str(cand)) and cid != parent_id:
            return cid
    return next((m for m in _TASK_ID_RE.findall(text) if m != parent_id), "")


def _mcp_provenance(tool_name: str, meta: Mapping[str, Any]) -> dict[str, str] | None:
    # Only MCP App calls (behind an experimental flag) record their server.
    raw = as_str(as_mapping(meta.get("mcpApp")).get("server"))
    if not (server := clean_mcp_server_name(raw)):
        return None
    prefix = f"{_MCP_NAME_RE.sub('_', raw)}_"
    return {"server_name": server, "tool_name": tool_name.removeprefix(prefix) or tool_name}


def _nested_execute_mcp(tool: str, meta: Mapping[str, Any]) -> dict[str, str] | None:
    """Map one nested Code Mode MCP call recorded on an ``execute`` tool."""
    if tool != "execute":
        return None
    found: list[dict[str, str]] = []
    for call in as_seq(meta.get("toolCalls")):
        name = as_str(as_mapping(call).get("tool")).removeprefix("tools.")
        if (match := _NESTED_MCP_RE.match(name)) and (
            cleaned := clean_mcp_server_name(match.group(1))
        ):
            found.append({"server_name": cleaned, "tool_name": match.group(2)})
    return found[0] if len(found) == 1 else None


def normalize_opencode_action(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    *,
    cwd: str = "",
    metadata: Mapping[str, Any] | None = None,
    output_text: str = "",
    session_id: str = "",
) -> dict[str, Any] | None:
    """Normalize an OpenCode tool invocation into an ATIF ``CanonicalAction`` dict."""
    name = tool_name.strip()
    tool = name.lower()
    # Legacy batch already records each child call as its own tool part.
    if not tool or tool == "batch":
        return None
    args, meta = as_mapping(arguments), as_mapping(metadata)

    if (mcp := _mcp_provenance(name, meta)) is not None:
        inner = canonicalize_action(mcp["tool_name"], dict(args), cwd=cwd) or {"type": "mcp_tool"}
        return {**inner, "mcp": mcp}
    if tool in _DISCOVERY_TOOLS:
        kind, keys = _DISCOVERY_TOOLS[tool]
        query = as_str(first_present(args, *keys))
        return {
            "type": "resource_discovery",
            "resource_discovery": {"query": query, "types": [kind]},
        }
    if tool == "cancel":
        stops = [
            {"type": "task_stop", "task_stop": {"task_id": tid}}
            for raw in as_seq(args.get("ids"))
            if (tid := as_str(raw))
        ]
        if len(stops) > 1:
            return {"type": "multi", "multi": {"actions": stops}}
        return stops[0] if stops else None

    code = exit_code(meta) if tool in SHELL_TOOLS else None
    canon = canonicalize_action(
        _TOOL_ALIASES.get(tool, name), _normalize_args(tool, args), cwd=cwd, exit_code=code
    )
    if canon is None:
        return None
    if nested := _nested_execute_mcp(tool, meta):
        canon["mcp"] = nested
    children = as_seq(as_mapping(canon.get("multi")).get("actions")) or [canon]
    for child in children:
        if isinstance(child, dict) and isinstance(child.get("file_write"), dict):
            _enrich_file_write(child["file_write"], tool, meta, len(children) == 1)
    if (
        tool == "write"
        and isinstance(fw := canon.get("file_write"), dict)
        and "operation" not in fw
        and (verb := _WRITE_RESULT_RE.match(output_text))
    ):
        fw["operation"] = "create" if verb.group(1) == "Created" else "edit"
    if "file_search" in canon and (m := _EXT_GLOB_RE.match(as_str(args.get("include")))):
        canon["file_search"]["file_extensions"] = [f".{m.group(1)}"]
    if "subagent" in canon and (child := subagent_id(args, meta, output_text, session_id)):
        canon["subagent"]["trajectory_id"] = child
    return canon

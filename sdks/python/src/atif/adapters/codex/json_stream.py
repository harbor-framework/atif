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

"""Codex `exec --json` stream normalization and rich session/turn metadata helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp

CODEX_EXEC_JSON_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
    }
)


def looks_like_codex_exec_json(lines: Sequence[Mapping[str, Any]]) -> bool:
    """Returns True when JSONL lines follow `codex exec --json` event framing."""
    for obj in lines[:64]:
        tp = obj.get("type")
        if tp == "thread.started" and isinstance(obj.get("thread_id"), str):
            return True
        if tp in ("item.started", "item.updated", "item.completed") and isinstance(
            obj.get("item"), Mapping
        ):
            return True
        if tp == "turn.completed" and isinstance(obj.get("usage"), Mapping):
            return True
    return False


def _extract_exec_tool_spec(
    itype: str, item: Mapping[str, Any]
) -> tuple[str, dict[str, Any], Any, bool | None] | None:
    if itype == "command_execution":
        args = {"command": str(item.get("command") or "")}
        raw_out = str(item.get("aggregated_output") or "")
        ec = item.get("exit_code")
        out_val: Any = (
            {"output": raw_out, "metadata": {"exit_code": ec}}
            if isinstance(ec, int) and not isinstance(ec, bool)
            else raw_out
        )
        ok = False if item.get("status") == "failed" else None
        return ("shell_command", args, out_val, ok)
    if itype == "mcp_tool_call":
        srv = str(item.get("server") or "").strip()
        tl = str(item.get("tool") or "").strip()
        tname = f"mcp__{srv}__{tl}" if (srv and tl) else (tl or "mcp_tool")
        raw_args = item.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        res = item.get("result") if item.get("result") is not None else item.get("error") or ""
        ok = not (item.get("error") is not None or item.get("status") == "failed")
        return (tname, args, res, ok)
    if itype == "file_change":
        changes = item.get("changes")
        first_p = (
            str(changes[0].get("path") or "")
            if isinstance(changes, list) and changes and isinstance(changes[0], Mapping)
            else ""
        )
        raw_err = item.get("error")
        failed = str(item.get("status") or "").strip().lower() == "failed" or raw_err is not None
        if failed:
            if isinstance(raw_err, Mapping):
                err_text = str(raw_err.get("message") or "").strip() or "file change failed"
            else:
                err_text = str(raw_err or item.get("message") or "").strip() or "file change failed"
            return ("edit_file", {"path": first_p, "changes": changes or []}, err_text, False)
        return ("edit_file", {"path": first_p, "changes": changes or []}, "ok", None)
    if itype == "todo_list":
        return ("todo_write", {"items": item.get("items") or []}, "ok", None)
    return None


def _exec_item_to_records(
    ts: str,
    ltype: str,
    item: Mapping[str, Any],
    started_ids: set[str],
    anon_started: dict[str, int] | None = None,
) -> list[tuple[str, str, dict[str, Any]]]:
    out: list[tuple[str, str, dict[str, Any]]] = []
    itype = str(item.get("type") or "").lower()
    iid = str(item.get("id") or "").strip()
    is_done = ltype == "item.completed"

    if itype == "reasoning" and is_done:
        txt = str(item.get("text") or "").strip()
        if txt:
            out.append((ts, "response_item", {"type": "reasoning", "summary": [txt]}))
        return out
    if itype in ("agent_message", "assistant_message", "user_message") and is_done:
        role = "user" if itype == "user_message" else "assistant"
        part_type = "input_text" if role == "user" else "output_text"
        txt = str(item.get("text") or "")
        if txt:
            out.append(
                (
                    ts,
                    "response_item",
                    {
                        "type": "message",
                        "role": role,
                        "content": [{"type": part_type, "text": txt}],
                    },
                )
            )
        return out
    if itype == "error":
        if is_done:
            out.append(
                (ts, "event_msg", {"type": "error", "message": str(item.get("message") or "Error")})
            )
        return out
    if itype == "web_search":
        if ltype == "item.started":
            if iid:
                if iid in started_ids:
                    return out
                started_ids.add(iid)
            elif anon_started is not None:
                anon_started["web_search"] = anon_started.get("web_search", 0) + 1
            out.append(
                (
                    ts,
                    "response_item",
                    {
                        "type": "web_search_call",
                        "call_id": iid,
                        "action": {"query": str(item.get("query") or "")},
                        "status": "in_progress",
                    },
                )
            )
        elif is_done:
            if not iid and anon_started is not None and anon_started.get("web_search", 0) > 0:
                anon_started["web_search"] -= 1
            out.append(
                (
                    ts,
                    "response_item",
                    {
                        "type": "web_search_call",
                        "call_id": iid,
                        "action": {"query": str(item.get("query") or "")},
                        "status": "completed",
                    },
                )
            )
        return out

    tool_spec = _extract_exec_tool_spec(itype, item)
    if tool_spec is None:
        return out
    tname, targs, tout, tok = tool_spec
    fc_rec = {"type": "function_call", "call_id": iid, "name": tname, "arguments": targs}
    if iid:
        if iid not in started_ids and (ltype == "item.started" or is_done):
            started_ids.add(iid)
            out.append((ts, "response_item", fc_rec))
    else:
        anon = anon_started if anon_started is not None else {}
        if ltype == "item.started":
            anon[tname] = anon.get(tname, 0) + 1
            out.append((ts, "response_item", fc_rec))
        elif is_done:
            if anon.get(tname, 0) > 0:
                anon[tname] -= 1
            else:
                out.append((ts, "response_item", fc_rec))
    if is_done:
        res_rec: dict[str, Any] = {"type": "function_call_output", "call_id": iid, "output": tout}
        if tok is not None:
            res_rec["success"] = tok
        out.append((ts, "response_item", res_rec))
    return out


def normalize_codex_exec_json_lines(
    lines: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, dict[str, Any]]]:
    """Converts `codex exec --json` records into normalized Codex rollout tuples."""
    out: list[tuple[str, str, dict[str, Any]]] = []
    started_ids: set[str] = set()
    anon_started: dict[str, int] = {}
    for ln in lines:
        ts = normalize_timestamp(ln.get("timestamp") or ln.get("created_at"))
        ltype = str(ln.get("type") or "")
        if ltype == "thread.started":
            out.append((ts, "session_meta", {"id": str(ln.get("thread_id") or "")}))
        elif ltype in ("item.started", "item.updated", "item.completed") and isinstance(
            ln.get("item"), Mapping
        ):
            out.extend(_exec_item_to_records(ts, ltype, ln["item"], started_ids, anon_started))
        elif ltype == "turn.completed":
            if isinstance(ln.get("usage"), Mapping):
                out.append(
                    (
                        ts,
                        "event_msg",
                        {"type": "token_count", "info": {"last_token_usage": dict(ln["usage"])}},
                    )
                )
            out.append((ts, "event_msg", {"type": "task_complete"}))
        elif ltype in ("turn.failed", "error"):
            err = ln.get("error")
            raw_msg = err.get("message") if isinstance(err, Mapping) else None
            msg = str(raw_msg or ln.get("message") or "Turn failed")
            out.append((ts, "event_msg", {"type": "error", "message": msg}))
    return out


def extract_codex_instructions(data: Mapping[str, Any]) -> str:
    """Extracts system/base instructions from Codex `session_meta` or `turn_context`."""
    for key in ("base_instructions", "instructions", "developer_instructions"):
        raw = data.get(key)
        if isinstance(raw, Mapping):
            raw = raw.get("text")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def extract_codex_dynamic_tools(raw_tools: Any) -> list[dict[str, Any]] | None:
    """Converts Codex `dynamic_tools` list into ATIF `ToolDefinition` dicts.

    Returns:
        A list of `ToolDefinition` dicts, or `None` when `raw_tools` is not a list
        or contains no valid named tools.
    """
    if not isinstance(raw_tools, list):
        return None
    tools: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        td: dict[str, Any] = {"name": name}
        desc = item.get("description")
        if isinstance(desc, str) and desc.strip():
            td["description"] = desc.strip()
        schema = item.get("inputSchema") or item.get("input_schema") or item.get("parameters")
        if isinstance(schema, Mapping):
            td["input_schema"] = dict(schema)
        tools.append(td)
    return tools or None


def extract_codex_sandbox(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """Builds an ATIF `SandboxMetadata` dict from Codex `sandbox_policy` & `approval_policy`.

    Returns:
        A `SandboxMetadata` dict, or `None` when neither `sandbox_policy` nor a
        non-empty `approval_policy` is present.
    """
    sb = data.get("sandbox_policy")
    ap = str(data.get("approval_policy") or "").strip()
    if not isinstance(sb, Mapping) and not ap:
        return None
    sb_map = sb if isinstance(sb, Mapping) else {}
    mode = str(sb_map.get("mode") or sb_map.get("type") or "").strip()
    out: dict[str, Any] = {}
    if mode:
        out["type"] = mode
    elif ap:
        out["type"] = "policy"
    if mode in ("read-only", "workspace-write"):
        out["filesystem_restricted"] = True
    elif mode == "danger-full-access":
        out["filesystem_restricted"] = False
    if isinstance(sb_map.get("network_access"), bool):
        out["network_restricted"] = not sb_map["network_access"]
    elif mode in ("read-only", "workspace-write"):
        out["network_restricted"] = True
    elif mode == "danger-full-access":
        out["network_restricted"] = False
    roots = sb_map.get("writable_roots")
    if isinstance(roots, list):
        clean_roots = [str(r) for r in roots if str(r).strip()]
        if clean_roots:
            out["writable_roots"] = clean_roots
    if ap:
        out["approval_mode"] = ap
    return out or None


_CODEX_APPROVED = frozenset({"approved", "approved_for_session", "allow", "accept"})
_CODEX_REJECTED = frozenset({"denied", "abort", "reject", "rejected", "deny"})
_REASON_MAX_CHARS = 500


def codex_approval(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """Maps a Codex exec/patch approval decision event to an ATIF `approval`."""
    raw = data.get("decision")
    if isinstance(raw, Mapping):
        raw = next(iter(raw.keys()), "")
    decision = str(raw or "").strip().lower()
    if decision in _CODEX_APPROVED:
        mapped = "approved"
    elif decision in _CODEX_REJECTED:
        mapped = "rejected"
    else:
        return None
    out: dict[str, Any] = {"decision": mapped, "authority": "user"}
    reason = data.get("reason")
    if isinstance(reason, str) and reason.strip():
        out["reason"] = reason.strip()[:_REASON_MAX_CHARS]
    return out

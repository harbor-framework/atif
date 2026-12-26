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

"""Step and action payload builders for Codex rollout and chat records."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection, Mapping
from typing import Any

from atif.adapters._common import canonicalize_action
from atif.adapters._common.normalize import (
    exit_code_canonical,
    parse_optional_bool,
    parse_tool_args,
)

from .events import codex_model_meta, extract_codex_provider
from .norm import (
    CODEX_SYNTHETIC_PREFIXES,
    extract_codex_message_parts,
    extract_tool_call_spec,
    parse_codex_output_envelope,
)

CODEX_EXT_NS = "com.openai.codex"


def build_response_message_step(
    ts: str,
    data: Mapping[str, Any],
    model: str,
    *,
    model_provider: str = "openai",
) -> tuple[dict[str, Any], bool] | None:
    """Builds `(step_payload, is_user_turn_start)` for a `response_item` message, or None."""
    role = str(data.get("role") or "").lower()
    parts = extract_codex_message_parts(data.get("content"), role)
    if not parts:
        return None
    if role == "user":
        text_vals = [p["text"] for p in parts if "text" in p]
        is_env = bool(text_vals) and all(
            any(t.strip().startswith(pfx) for pfx in CODEX_SYNTHETIC_PREFIXES) for t in text_vals
        )
        src = "system" if is_env else "user"
        return (
            {"source": src, "content": parts, "start_time": ts, "end_time": ts},
            src == "user",
        )
    if role in ("developer", "system"):
        return (
            {"source": "system", "content": parts, "start_time": ts, "end_time": ts},
            False,
        )
    if role == "assistant":
        step_obj: dict[str, Any] = {
            "source": "agent",
            "content": parts,
            "start_time": ts,
            "end_time": ts,
        }
        if model:
            step_obj["model"] = codex_model_meta(model, model_provider)
        return step_obj, False
    return None


def build_agent_message_step(ts: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Builds the ATIF `user` step for an `agent_message`, model input sent by another agent."""
    step_obj: dict[str, Any] = {"source": "user", "start_time": ts, "end_time": ts}
    parts = extract_codex_message_parts(data.get("content"), "user")
    if parts:
        step_obj["content"] = parts
    route = {
        key: val.strip()
        for key in ("author", "recipient")
        if isinstance(val := data.get(key), str) and val.strip()
    }
    if route:
        step_obj["extensions"] = {CODEX_EXT_NS: route}
    return step_obj


def _extract_reasoning_texts(val: Any) -> list[str]:
    texts: list[str] = []
    if isinstance(val, list):
        for item in val:
            t = item.get("text") if isinstance(item, Mapping) else item
            if t:
                texts.append(str(t))
    elif isinstance(val, str) and val:
        texts.append(val)
    return texts


def build_reasoning_step(
    ts: str,
    data: Mapping[str, Any],
    model: str,
    *,
    model_provider: str = "openai",
) -> dict[str, Any] | None:
    """Builds an ATIF `agent` step for a Codex `reasoning` response item, or None."""
    content_parts: list[dict[str, Any]] = []
    sig = str(data.get("encrypted_content") or "").strip() or None
    for key, is_summarized in (("summary", True), ("content", False)):
        texts = _extract_reasoning_texts(data.get(key))
        if texts:
            rsn: dict[str, Any] = {"text": "\n".join(texts)}
            if is_summarized:
                rsn["summarized"] = True
            if sig and (not content_parts or not is_summarized):
                rsn["signature"] = sig
                sig = None
            content_parts.append({"reasoning": rsn})
    if not content_parts and sig:
        content_parts.append({"reasoning": {"signature": sig}})
    if not content_parts:
        return None
    step_obj: dict[str, Any] = {
        "source": "agent",
        "content": content_parts,
        "start_time": ts,
        "end_time": ts,
    }
    if model:
        step_obj["model"] = codex_model_meta(model, model_provider)
    return step_obj


def _record_canonical_variant(
    action_canonical_types: dict[str, str], cid: str, canon: Mapping[str, Any]
) -> None:
    for vkey in canon:
        if vkey not in ("type", "mcp", "reason", "extensions"):
            action_canonical_types[cid] = vkey
            break


def build_tool_call_action(
    ts: str,
    rtype: str,
    data: Mapping[str, Any],
    cwd: str,
    next_call_id: Callable[[], str],
    action_canonical_types: dict[str, str],
    *,
    unpaired_call_ids: deque[str] | None = None,
    unpaired_web_search_ids: deque[str] | None = None,
    known_call_ids: Collection[str] | None = None,
) -> dict[str, Any]:
    """Builds an ATIF tool action start payload from a Codex tool call item."""
    cid, tname, args = extract_tool_call_spec(rtype, data)
    is_ws_done = rtype == "web_search_call" and str(data.get("status") or "").lower() == "completed"
    if not cid:
        if is_ws_done and unpaired_web_search_ids:
            cid = unpaired_web_search_ids.popleft()
        else:
            cid = next_call_id()
            if rtype == "web_search_call":
                if not is_ws_done and unpaired_web_search_ids is not None:
                    unpaired_web_search_ids.append(cid)
            elif unpaired_call_ids is not None:
                unpaired_call_ids.append(cid)
    canon = canonicalize_action(tname, args, cwd=cwd)
    if is_ws_done and known_call_ids is not None and cid in known_call_ids:
        act_update: dict[str, Any] = {
            "action_id": cid,
            "end_time": ts,
            "output": [{"data": args}],
        }
        if args:
            act_update["arguments"] = args
        if canon is not None:
            act_update["canonical"] = canon
            _record_canonical_variant(action_canonical_types, cid, canon)
        return act_update
    act_obj: dict[str, Any] = {
        "action_id": cid,
        "type": "tool",
        "name": tname,
        "arguments": args,
        "start_time": ts,
    }
    if canon is not None:
        act_obj["canonical"] = canon
        _record_canonical_variant(action_canonical_types, cid, canon)
    if is_ws_done:
        act_obj["end_time"] = ts
        act_obj["output"] = [{"data": args}]
    return act_obj


def build_tool_output_action(
    ts: str,
    data: Mapping[str, Any],
    next_call_id: Callable[[], str],
    action_canonical_types: Mapping[str, str],
    *,
    unpaired_call_ids: deque[str] | None = None,
    known_call_ids: Collection[str] | None = None,
) -> dict[str, Any]:
    """Builds an ATIF tool action completion payload from a Codex output item."""
    cid = str(data.get("call_id") or data.get("id") or "").strip()
    if not cid:
        cid = unpaired_call_ids.popleft() if unpaired_call_ids else next_call_id()
    out_text, exit_code, explicit_ok = parse_codex_output_envelope(data.get("output"))
    data_ok = parse_optional_bool(data.get("success")) if data.get("success") is not None else None
    if explicit_ok is not None:
        errored = not explicit_ok
    elif data_ok is not None:
        errored = not data_ok
    elif exit_code is not None:
        errored = exit_code != 0
    else:
        errored = False
    act_update: dict[str, Any] = {
        "action_id": cid,
        "errored": errored,
        "end_time": ts,
    }
    if known_call_ids is not None and cid not in known_call_ids:
        act_update["type"] = "tool"
        act_update["name"] = str(data.get("name") or data.get("tool_name") or "tool_output")
    if out_text:
        act_update["output"] = [{"text": out_text}]
    if errored and out_text:
        act_update["error"] = {"message": out_text[:500]}
    exit_canon = exit_code_canonical(action_canonical_types.get(cid), exit_code)
    if exit_canon is not None:
        act_update["canonical"] = exit_canon
    return act_update


def build_chat_assistant_step(
    ts: str,
    parts: list[dict[str, Any]],
    data: Mapping[str, Any],
    cwd: str,
    next_call_id: Callable[[], str],
    action_canonical_types: dict[str, str],
    *,
    model: str = "",
    model_provider: str = "openai",
    pending_chat_calls: deque[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Builds an ATIF `agent` step from a chat-format assistant turn."""
    raw_tools_val = data.get("tool_calls")
    raw_tools: list[Any] = raw_tools_val if isinstance(raw_tools_val, list) else []
    if not raw_tools and data.get("function_call"):
        raw_tools = [{"function": data["function_call"]}]
    actions: list[dict[str, Any]] = []
    step_content = list(parts)
    for tc in raw_tools:
        if not isinstance(tc, Mapping):
            continue
        raw_cid = str(tc.get("id") or "").strip()
        cid = raw_cid or next_call_id()
        func = tc.get("function")
        if isinstance(func, Mapping):
            fname = str(func.get("name") or "command")
            fargs_raw = func.get("arguments") or {}
        else:
            fname = str(func or tc.get("name") or "command")
            fargs_raw = tc.get("arguments") or {}
        if not raw_cid and pending_chat_calls is not None:
            pending_chat_calls.append((fname, cid))
        fargs = parse_tool_args(fargs_raw, non_mapping_key="raw")
        step_content.append({"action_id": cid})
        act_obj: dict[str, Any] = {
            "action_id": cid,
            "type": "tool",
            "name": fname,
            "arguments": fargs,
            "start_time": ts,
        }
        canon = canonicalize_action(fname, fargs, cwd=cwd)
        if canon is not None:
            act_obj["canonical"] = canon
            _record_canonical_variant(action_canonical_types, cid, canon)
        actions.append(act_obj)
    step_obj: dict[str, Any] = {
        "source": "agent",
        "start_time": ts,
        "end_time": ts,
        "stop_reason": "tools" if actions else "completed",
    }
    eff_model = str(data.get("model") or model or "").strip()
    if eff_model:
        eff_prov = extract_codex_provider(data) or model_provider
        step_obj["model"] = codex_model_meta(eff_model, eff_prov)
    if step_content:
        step_obj["content"] = step_content
    if actions:
        step_obj["actions"] = actions
    return step_obj


def _pop_pending_chat_call(
    pending_chat_calls: deque[tuple[str, str]] | None, fname: str
) -> str | None:
    if not pending_chat_calls:
        return None
    if fname:
        for idx, (pending_name, pending_cid) in enumerate(pending_chat_calls):
            if pending_name == fname:
                del pending_chat_calls[idx]
                return pending_cid
        return None
    return pending_chat_calls.popleft()[1]


def build_chat_tool_action(
    ts: str,
    raw_content: Any,
    data: Mapping[str, Any],
    next_call_id: Callable[[], str],
    action_canonical_types: Mapping[str, str] | None = None,
    *,
    pending_chat_calls: deque[tuple[str, str]] | None = None,
    known_call_ids: Collection[str] | None = None,
) -> dict[str, Any]:
    """Builds an ATIF tool outcome payload from a chat-format tool/function message."""
    explicit_cid = str(data.get("tool_call_id") or data.get("id") or "").strip()
    fname = str(data.get("name") or "").strip()
    cid = (
        explicit_cid or _pop_pending_chat_call(pending_chat_calls, fname) or fname or next_call_id()
    )
    out_str, exit_code, explicit_ok = parse_codex_output_envelope(raw_content)
    if data.get("error"):
        errored = True
    elif explicit_ok is not None:
        errored = not bool(explicit_ok)
    elif exit_code is not None:
        errored = exit_code != 0
    else:
        errored = False
    act_update: dict[str, Any] = {
        "action_id": cid,
        "errored": errored,
        "end_time": ts,
    }
    if out_str:
        act_update["output"] = [{"text": out_str}]
    if known_call_ids is not None and cid not in known_call_ids:
        act_update["type"] = "tool"
        act_update["name"] = fname or str(data.get("tool_name") or "tool_output")
    if errored:
        err_msg = str(data.get("error") or out_str or "").strip()
        if err_msg:
            act_update["error"] = {"message": err_msg[:500]}
    can_type = action_canonical_types.get(cid) if action_canonical_types else None
    exit_canon = exit_code_canonical(can_type, exit_code)
    if exit_canon is not None:
        act_update["canonical"] = exit_canon
    return act_update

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

"""System XML metadata blocks, serving-error detection, and multi-model summary for Antigravity."""

from __future__ import annotations

import collections
import re
from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import first_present, safe_int

from .parser import extract_tag_block, is_tool_output_entry

_SKILL_BULLET_RE = re.compile(
    r"^[ \t]*-[ \t]+([A-Za-z0-9._-]+)(?:[ \t]+\(([^)]+)\))?[ \t]*:[ \t]*(.+)$"
)
_SUBAGENT_BULLET_RE = re.compile(
    r"^[ \t]*-[ \t]+([A-Za-z0-9._-]+(?:[ \t]+\([^)]+\))?)[ \t]*:[ \t]*(.+)$"
)
_SERVING_MARKER = " is no longer available. Please switch to "
_SERVING_MAX_CHARS = 256
_SERVING_PART_MAX = 80
_USER_INFO_TAG_RE = re.compile(r"<((?:[a-z0-9_]{1,32}_)?user_information)>")
_IDENTITY_TAG_RE = re.compile(r"<((?:[a-z0-9_]{1,32}_)?identity)>")


def _extract_matching_tag_blocks(text: str, tag_re: re.Pattern[str]) -> list[str]:
    """Extracts enclosed content for all non-overlapping tags matching `tag_re`."""
    blocks: list[str] = []
    pos = 0
    while True:
        match = tag_re.search(text, pos)
        if not match:
            break
        close_tag = f"</{match.group(1)}>"
        end = text.find(close_tag, match.end())
        if end < 0:
            break
        blocks.append(text[match.end() : end])
        pos = end + len(close_tag)
    return blocks


def is_serving_error(text: str) -> bool:
    """Linear-time bounded check for retired-model serving errors without regex backtracking."""
    s = (text or "").strip()
    if (
        not s
        or len(s) > _SERVING_MAX_CHARS
        or "\n" in s
        or "\r" in s
        or _SERVING_MARKER not in s
        or not s.endswith(".")
    ):
        return False
    prefix, _, rest = s.partition(_SERVING_MARKER)
    suffix = rest[:-1]
    if not (1 <= len(prefix) <= _SERVING_PART_MAX and 1 <= len(suffix) <= _SERVING_PART_MAX):
        return False
    return ". " not in prefix and ". " not in suffix


def _parse_env_block(text: str, env_out: dict[str, Any]) -> None:
    for blk in _extract_matching_tag_blocks(text, _USER_INFO_TAG_RE):
        for raw_ln in blk.splitlines():
            ln = raw_ln.strip()
            low = ln.lower()
            if "os" not in env_out and low.startswith(("os:", "the user's os version is")):
                val = (
                    (ln.split(":", 1)[1] if low.startswith("os:") else ln[24:]).strip().rstrip(".")
                )
                if val:
                    env_out["os"] = val
            elif "cwd" not in env_out and low.startswith("command working directory:"):
                cwd_val = ln.split(":", 1)[1].strip()
                if cwd_val:
                    env_out["cwd"] = cwd_val


def _parse_mcp_servers_block(mcp_blk: str) -> list[dict[str, Any]]:
    servers: list[dict[str, Any]] = []
    cur_srv: str | None = None
    cur_tools: list[str] = []
    in_tools = False

    def _flush() -> None:
        if cur_srv and "<" not in cur_srv:
            entry: dict[str, Any] = {"name": cur_srv}
            if cur_tools:
                entry["tools"] = list(dict.fromkeys(cur_tools))
            servers.append(entry)

    for raw_ln in mcp_blk.splitlines():
        ln = raw_ln.strip()
        if not ln or ln == "```":
            continue
        if ln.startswith("# "):
            _flush()
            cand_srv = ln[2:].strip()
            cur_srv = None if ("<" in cand_srv and ">" in cand_srv) else cand_srv
            cur_tools, in_tools = [], False
        elif ln in ("Eager:", "Lazy:"):
            in_tools = True
        elif in_tools and cur_srv and "<" not in ln and " " not in ln:
            cur_tools.append(ln)
    _flush()
    return servers


def _parse_skills_block(skills_blk: str) -> list[dict[str, Any]]:
    skills: list[dict[str, Any]] = []
    in_avail = False
    for raw_ln in skills_blk.splitlines():
        if raw_ln.strip().lower().startswith("available skills:"):
            in_avail = True
            continue
        if not in_avail:
            continue
        m_sk = _SKILL_BULLET_RE.match(raw_ln)
        if not m_sk:
            continue
        sk_entry: dict[str, Any] = {"name": m_sk.group(1).strip()}
        sk_uri = (m_sk.group(2) or "").strip()
        sk_desc = m_sk.group(3).strip()
        if sk_uri:
            sk_entry["uri"] = sk_uri
        if sk_desc:
            sk_entry["description"] = sk_desc
        skills.append(sk_entry)
    return skills


def _parse_subagents_block(sub_blk: str) -> list[dict[str, Any]]:
    subs: list[dict[str, Any]] = []
    in_avail = False
    for raw_ln in sub_blk.splitlines():
        low = raw_ln.strip().lower()
        if low.startswith("available subagents:"):
            in_avail = True
            continue
        if not in_avail:
            continue
        if low.startswith("the following items were excluded"):
            break
        m_sub = _SUBAGENT_BULLET_RE.match(raw_ln)
        if m_sub:
            subs.append({"name": m_sub.group(1).strip(), "description": m_sub.group(2).strip()})
    return subs


def parse_system_metadata_blocks(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extracts `(environment_fields, agent_fields)` from system/init XML blocks."""
    env_out: dict[str, Any] = {}
    agent_out: dict[str, Any] = {}
    if not text or "<" not in text:
        return env_out, agent_out

    _parse_env_block(text, env_out)
    for tag, fn in (
        ("mcp_servers", _parse_mcp_servers_block),
        ("skills", _parse_skills_block),
        ("subagents", _parse_subagents_block),
    ):
        blk = extract_tag_block(text, f"<{tag}>", f"</{tag}>")
        items = fn(blk) if blk else []
        if items:
            agent_out[tag] = items
    id_blocks = _extract_matching_tag_blocks(text, _IDENTITY_TAG_RE)
    if id_blocks and id_blocks[0].strip():
        agent_out["system_instructions"] = id_blocks[0].strip()
    return env_out, agent_out


def _merge_xml_metadata(
    raw: str, env_meta: dict[str, Any], agent_extra_meta: dict[str, Any]
) -> None:
    env_found, agent_found = parse_system_metadata_blocks(raw)
    for target, found in ((env_meta, env_found), (agent_extra_meta, agent_found)):
        for k, v in found.items():
            target.setdefault(k, v)


def absorb_entry_metadata(
    entry: Mapping[str, Any],
    text: str,
    env_meta: dict[str, Any],
    agent_extra_meta: dict[str, Any],
) -> None:
    """Merges XML environment/agent declarations and tool defs from `entry`."""
    _merge_xml_metadata(text, env_meta, agent_extra_meta)
    sys_prompt = first_present(entry, "system_prompt", "system_instruction", "systemInstructions")
    if isinstance(sys_prompt, str) and sys_prompt.strip():
        _merge_xml_metadata(sys_prompt, env_meta, agent_extra_meta)
        agent_extra_meta.setdefault("system_instructions", sys_prompt.strip())

    raw_tools = first_present(entry, "tools", "tool_declarations", "tool_definitions")
    if isinstance(raw_tools, list) and "tools" not in agent_extra_meta:
        tool_defs: list[dict[str, Any]] = []
        for item in raw_tools:
            if isinstance(item, Mapping) and item.get("name"):
                td: dict[str, Any] = {"name": str(item["name"])}
                if item.get("description"):
                    td["description"] = str(item["description"])
                tool_defs.append(td)
            elif isinstance(item, str) and item.strip():
                tool_defs.append({"name": item.strip()})
        if tool_defs:
            agent_extra_meta["tools"] = tool_defs


def build_gen_metadata_ext(matched_call: Mapping[str, Any] | None) -> dict[str, Any]:
    """Builds optional `com.google.antigravity.gen_metadata` extension dict from a call."""
    if not matched_call:
        return {}
    gen_ext: dict[str, Any] = {}
    if matched_call.get("backend"):
        gen_ext["backend"] = matched_call["backend"]
    if matched_call.get("checkpoint_index") is not None:
        gen_ext["checkpoint_index"] = matched_call["checkpoint_index"]
    for src_key in ("gen_metadata", "context_window"):
        src_map = matched_call.get(src_key)
        if not isinstance(src_map, Mapping):
            continue
        for gk in ("estimated_tokens_used", "truncation_reason", "max_context_tokens"):
            if src_map.get(gk) is not None:
                gen_ext.setdefault(gk, src_map[gk])
    return gen_ext


def summarize_generator_models(
    generator_calls: Sequence[Mapping[str, Any]],
    step_models: Sequence[str],
) -> tuple[str, int | None, list[dict[str, Any]]]:
    """Computes `(primary_model, max_context_tokens, model_summary)`."""
    calls_per_model: collections.Counter[str] = collections.Counter()
    max_ctx_by_model: dict[str, int] = {}
    global_max_ctx: int | None = None
    for call in generator_calls:
        mid = str(call.get("model_id") or "").strip()
        if mid:
            calls_per_model[mid] += 1
        cw = call.get("context_window")
        if isinstance(cw, Mapping):
            ctx_tok = safe_int(cw.get("context_window_tokens") or cw.get("max_context_tokens"))
            if ctx_tok > 0:
                if mid:
                    max_ctx_by_model[mid] = max(max_ctx_by_model.get(mid, 0), ctx_tok)
                global_max_ctx = max(global_max_ctx or 0, ctx_tok)

    steps_per_model: collections.Counter[str] = collections.Counter(
        m.strip() for m in step_models if m.strip()
    )
    if calls_per_model:
        primary = calls_per_model.most_common(1)[0][0]
        model_summary = [
            {"id": mid, "calls": count, "steps": steps_per_model.get(mid, 0)}
            for mid, count in calls_per_model.most_common()
        ]
        ctx = max_ctx_by_model.get(primary) or global_max_ctx
        return primary, ctx, model_summary

    if steps_per_model:
        primary = steps_per_model.most_common(1)[0][0]
        model_summary = (
            [{"id": mid, "calls": cnt, "steps": cnt} for mid, cnt in steps_per_model.most_common()]
            if len(steps_per_model) > 1
            else []
        )
        return primary, global_max_ctx, model_summary

    return "", global_max_ctx, []


def is_empty_agent_record(rec: Mapping[str, Any]) -> bool:
    """Returns True when an agent record carries no error, text, tools, or media."""
    has_err = str(rec.get("status") or "").upper() == "ERROR" or bool(rec.get("error"))
    has_txt = bool(str(rec.get("content") or "").strip() or str(rec.get("thinking") or "").strip())
    media = rec.get("media")
    return not (has_err or has_txt or rec.get("tool_calls") or (isinstance(media, list) and media))


def classify_antigravity_record(
    rec: Mapping[str, Any], *, has_pending_actions: bool = False
) -> str:
    """Classifies a record into skip/checkpoint/user/system/tool/agent/empty_agent."""
    st = str(rec.get("type") or "").upper()
    src = str(rec.get("source") or "").upper()
    if st == "EPHEMERAL_MESSAGE" or src == "SYSTEM_SDK":
        return "skip"
    if st == "CHECKPOINT":
        return "checkpoint"
    if st in ("USER_INPUT", "USER") or src == "USER_EXPLICIT":
        return "user"
    if st in ("SYSTEM_MESSAGE", "CONVERSATION_HISTORY", "ERROR_MESSAGE") or src == "SYSTEM":
        return "system"
    if is_tool_output_entry(
        st,
        rec.get("tool_calls"),
        str(rec.get("thinking") or ""),
        str(rec.get("content") or ""),
        has_pending_actions,
    ):
        return "tool"
    return "empty_agent" if is_empty_agent_record(rec) else "agent"


def compute_record_flags(records: Sequence[Mapping[str, Any]]) -> tuple[int, set[int]]:
    """Returns `(last_agent_idx, retried_system_error_indices)` across transcript records."""
    kinds: list[str] = []
    pending = 0
    for rec in records:
        k = classify_antigravity_record(rec, has_pending_actions=pending > 0)
        kinds.append(k)
        if k == "user":
            pending = 0
        elif k == "agent":
            tcs = rec.get("tool_calls")
            pending = (
                sum(1 for tc in tcs if isinstance(tc, Mapping) and tc.get("result") is None)
                if isinstance(tcs, list)
                else 0
            )
        elif k == "tool" and pending > 0:
            pending -= 1
    last_agent_idx = max((i for i, k in enumerate(kinds) if k == "agent"), default=-1)

    retried_sys_indices: set[int] = set()
    next_significant = ""
    for i in range(len(kinds) - 1, -1, -1):
        k = kinds[i]
        if k == "system":
            if next_significant in ("agent", "tool"):
                retried_sys_indices.add(i)
        elif k not in ("skip", "checkpoint", "empty_agent"):
            next_significant = k
    return last_agent_idx, retried_sys_indices

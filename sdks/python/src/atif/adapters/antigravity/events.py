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

"""Metrics, identity resolution, and trajectory event helpers for Antigravity logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import (
    UUID_FULL_RE,
    extract_last_uuid,
    fallback_id,
    first_present,
    safe_int,
)
from atif.adapters._common.normalize import normalize_token_metrics

from .parser import extract_leading_frontmatter_name, find_subagent_parent_sender


def extract_entry_metrics(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalizes Antigravity/Gemini or pre-normalized token counts to ATIF v2.0."""
    tu = entry.get("token_usage") or entry.get("usage")
    src: Mapping[str, Any] = tu if isinstance(tu, Mapping) and tu else entry

    if any(
        k in src
        for k in (
            "promptTokenCount",
            "candidatesTokenCount",
            "thoughtsTokenCount",
            "toolUsePromptTokenCount",
            "cachedContentTokenCount",
        )
    ):
        prompt_tok = max(0, safe_int(src.get("promptTokenCount")))
        tool_prompt_tok = max(0, safe_int(src.get("toolUsePromptTokenCount")))
        cand_tok = max(0, safe_int(src.get("candidatesTokenCount")))
        thoughts_tok = max(0, safe_int(src.get("thoughtsTokenCount")))
        cached_tok = max(0, safe_int(src.get("cachedContentTokenCount")))
        return normalize_token_metrics(
            prompt_tok + tool_prompt_tok,
            cand_tok + thoughts_tok,
            cache_read=cached_tok if ("cachedContentTokenCount" in src or cached_tok > 0) else None,
            reasoning=thoughts_tok if ("thoughtsTokenCount" in src or thoughts_tok > 0) else None,
        )

    raw_in = first_present(src, "input_tokens", "inputTokenCount")
    raw_out = first_present(src, "output_tokens", "outputTokenCount")
    raw_cache = first_present(src, "cache_read_tokens", "cacheReadTokens")
    raw_cache_write = first_present(src, "cache_write_tokens", "cacheWriteTokens")
    raw_reas = first_present(src, "reasoning_tokens", "reasoningTokenCount")
    if all(v is None for v in (raw_in, raw_out, raw_cache, raw_cache_write, raw_reas)):
        return None
    raw_in_int = max(0, safe_int(raw_in))
    out = max(0, safe_int(raw_out))
    cache_read = max(0, safe_int(raw_cache))
    cache_write = max(0, safe_int(raw_cache_write))
    reas = max(0, safe_int(raw_reas))

    # Pre-normalized / companion `token_usage` dicts (or `_inclusive` / `total_tokens`) already
    # include cache tokens in `input_tokens`; raw JSONL entries report uncached `input_tokens`.
    is_inclusive = (src is not entry) or bool(src.get("_inclusive")) or ("total_tokens" in src)
    if is_inclusive:
        uncached_in = src.get("uncached_input_tokens")
        if uncached_in is None and "uncached_input_tokens" in entry:
            uncached_in = entry["uncached_input_tokens"]
    else:
        uncached_in = (
            raw_in_int if (raw_in is not None and (cache_read > 0 or cache_write > 0)) else None
        )

    metrics: dict[str, Any] = normalize_token_metrics(
        raw_in_int,
        out,
        cache_read=cache_read if (raw_cache is not None or cache_read > 0) else None,
        cache_write=cache_write if (raw_cache_write is not None or cache_write > 0) else None,
        reasoning=reas if (raw_reas is not None or reas > 0) else None,
        additive_cache=not is_inclusive,
    )
    if uncached_in is not None:
        metrics["extensions"] = {
            "com.google.antigravity.tokens": {
                "uncached_input_tokens": max(0, safe_int(uncached_in))
            }
        }
    return metrics


def resolve_step_metrics(
    entry: Mapping[str, Any],
    call_by_step_idx: Mapping[int, Mapping[str, Any]],
    credited_calls: set[int] | None = None,
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
    """Looks up companion generator call metadata and effective step metrics."""
    step_index = entry.get("step_index")
    matched_call = (
        call_by_step_idx.get(step_index)
        if isinstance(step_index, int) and not isinstance(step_index, bool)
        else None
    )
    metrics = extract_entry_metrics(entry)
    if metrics is not None:
        if matched_call is not None and credited_calls is not None:
            credited_calls.add(id(matched_call))
        return matched_call, metrics
    if (
        matched_call
        and isinstance(matched_call.get("token_usage"), Mapping)
        and (credited_calls is None or id(matched_call) not in credited_calls)
    ):
        if credited_calls is not None:
            credited_calls.add(id(matched_call))
        metrics = extract_entry_metrics(matched_call)
    return matched_call, metrics


def resolve_step_model(
    entry: Mapping[str, Any],
    matched_call: Mapping[str, Any] | None,
) -> str:
    """Resolves the effective model identifier for a planner response step."""
    return str(
        (matched_call.get("model_id") if matched_call else "")
        or entry.get("model")
        or entry.get("model_name")
        or entry.get("modelName")
        or ""
    ).strip()


def build_compaction_step(ts: str, summary: str) -> dict[str, Any]:
    """Builds an ATIF `system` compaction step for a leading context summary."""
    return {
        "source": "system",
        "start_time": ts,
        "end_time": ts,
        "compaction": {
            "trigger": "limit",
            "boundary": "replace",
            "summary": summary,
        },
        "content": [{"text": summary}],
    }


def resolve_user_agent_name(
    clean_prompt: str,
    session_tag: str,
    current_agent_name: str,
) -> str | None:
    """Returns a more specific agent name discovered from session tags or frontmatter."""
    if current_agent_name not in ("antigravity", "subagent"):
        return None
    if session_tag:
        return session_tag
    fm_name = extract_leading_frontmatter_name(clean_prompt)
    return fm_name or None


def detect_subagent_parent_id(
    idx: int,
    saw_non_system_turn: bool,
    content_text: str,
    trajectory_id: str,
) -> str | None:
    """Extracts a distinct parent UUID from an initial `[Message]` system envelope."""
    if not ((idx == 0 or not saw_non_system_turn) and "[Message] timestamp=" in content_text):
        return None
    sender_id = find_subagent_parent_sender(content_text).strip()
    if UUID_FULL_RE.fullmatch(sender_id) and sender_id.lower() != trajectory_id.lower():
        return sender_id
    return None


def resolve_antigravity_cid(
    records: Sequence[Mapping[str, Any]],
    *,
    session_id: str,
    trajectory_id: str,
    filename: str,
    raw_data: Any,
) -> str:
    """Resolves the canonical Antigravity conversation/trajectory ID."""
    cid = (
        str(trajectory_id or "").strip()
        or str(session_id or "").strip()
        or extract_last_uuid(filename)
        or ""
    )
    if not cid:
        for rec in records:
            cand = rec.get("conversation_id") or rec.get("conversationId") or rec.get("sessionId")
            if cand and str(cand).strip():
                cid = str(cand).strip()
                break
    return cid or fallback_id("ag", raw_data)


def match_pending_action(
    pending_actions: list[dict[str, Any]],
    entry: Mapping[str, Any],
    *,
    seen_action_ids: set[str] | None = None,
    resolved_action_ids: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Matches a pending tool call by call_id, tool name, or FIFO fallback."""
    if not pending_actions:
        return None
    resp_cid = str(first_present(entry, "call_id", "tool_call_id", "id") or "").strip()
    resp_name = str(first_present(entry, "name", "tool_name", "tool") or "").strip()
    if resp_cid:
        for i, act in enumerate(pending_actions):
            if act["action_id"] == resp_cid or act.get("raw_call_id") == resp_cid:
                return pending_actions.pop(i)
        if (seen_action_ids and resp_cid in seen_action_ids) or (
            resolved_action_ids and resp_cid in resolved_action_ids
        ):
            return None
    if resp_name:
        for i, act in enumerate(pending_actions):
            if act["name"] == resp_name:
                return pending_actions.pop(i)
    return pending_actions.pop(0)


def build_finalize_trajectory_patch(
    *,
    agent_name: str,
    model: str,
    primary_model: str,
    explicit_non_planner_model: str,
    max_ctx: int | None,
    model_summary: list[dict[str, Any]],
    agent_extra_meta: Mapping[str, Any],
    env_meta: Mapping[str, Any],
    flags: tuple[bool, bool, bool],
) -> tuple[dict[str, Any], str]:
    """Builds the closing trajectory patch from `(unretried_err, last_agent_err, has_pending)`."""
    has_unretried_terminal_error, last_agent_step_errored, has_pending_actions = flags
    if explicit_non_planner_model and len(model_summary) <= 1:
        eff_model = model or primary_model
    else:
        eff_model = primary_model or model

    agent_patch: dict[str, Any] = {"name": agent_name}
    if eff_model or max_ctx:
        mod_obj: dict[str, Any] = {}
        if eff_model:
            mod_obj["name"] = eff_model
        if max_ctx:
            mod_obj["context_window_tokens"] = max_ctx
        agent_patch["model"] = mod_obj
    for ak, av in agent_extra_meta.items():
        agent_patch[ak] = av

    if has_unretried_terminal_error or last_agent_step_errored:
        final_status = "failed"
    elif has_pending_actions:
        final_status = "running"
    else:
        final_status = "completed"

    traj_patch: dict[str, Any] = {"status": final_status, "agent": agent_patch}
    if env_meta:
        traj_patch["environments"] = [dict(env_meta)]
    if model_summary:
        traj_patch["extensions"] = {"com.google.antigravity.models": {"models": model_summary}}
    return traj_patch, eff_model


def has_companion_call_metadata(call: Mapping[str, Any]) -> bool:
    """Returns True when a companion call carries model, token usage, or context-window data."""
    return bool(
        str(call.get("model_id") or "").strip()
        or call.get("token_usage")
        or call.get("context_window")
    )


def _call_metadata_score(call: Mapping[str, Any]) -> tuple[int, int, int, int]:
    hm = int(bool(str(call.get("model_id") or "").strip()))
    hu = int(bool(call.get("token_usage")))
    hc = int(bool(call.get("context_window")))
    hg = int(bool(call.get("gen_metadata")))
    return (hm + hu + hc + hg, hm, hu, hc)


def _merge_missing_call_fields(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    skip = ("step_indices", "last_step_index")
    return {
        **base,
        **{
            k: v
            for k, v in extra.items()
            if k not in skip and base.get(k) in (None, "", {}) and v not in (None, "", {})
        },
    }


def _resolve_step_collision(
    prev: Mapping[str, Any],
    call: Mapping[str, Any],
    ref_counts: dict[int, int],
    incoming_len: int,
) -> Mapping[str, Any]:
    pm = bool(str(prev.get("model_id") or "").strip())
    cm = bool(str(call.get("model_id") or "").strip())
    if pm and not prev.get("token_usage") and not cm and incoming_len == 1:
        return _merge_missing_call_fields(prev, call)
    if cm and not call.get("token_usage") and not pm and ref_counts[id(prev)] == 1:
        return _merge_missing_call_fields(call, prev)
    return call if _call_metadata_score(call) >= _call_metadata_score(prev) else prev


def build_step_call_index(
    generator_calls: Sequence[Mapping[str, Any]] | None,
) -> dict[int, Mapping[str, Any]]:
    """Indexes companion generator calls by transcript step_index."""
    by_step: dict[int, Mapping[str, Any]] = {}
    ref_counts: dict[int, int] = {}
    raw_calls: Sequence[Any] = generator_calls or ()
    for call in raw_calls:
        if not isinstance(call, Mapping) or not has_companion_call_metadata(call):
            continue
        raw_idx = call.get("step_indices") or []
        indices = list(
            dict.fromkeys(i for i in raw_idx if isinstance(i, int) and not isinstance(i, bool))
        )
        last_idx = call.get("last_step_index")
        if not indices and isinstance(last_idx, int) and not isinstance(last_idx, bool):
            indices = [last_idx + 1]
        for sidx in indices:
            prev = by_step.get(sidx)
            chosen = (
                call
                if prev is None
                else _resolve_step_collision(prev, call, ref_counts, len(indices))
            )
            if prev is not chosen:
                if prev is not None:
                    ref_counts[id(prev)] -= 1
                by_step[sidx] = chosen
                ref_counts[id(chosen)] = ref_counts.get(id(chosen), 0) + 1
    return by_step

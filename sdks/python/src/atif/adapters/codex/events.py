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

"""Trajectory metadata, rollout event builders, and ID resolution for Codex logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import extract_last_uuid, fallback_id

from .json_stream import (
    extract_codex_dynamic_tools,
    extract_codex_instructions,
    extract_codex_sandbox,
)
from .norm import parse_codex_token_usage

_COMPLETE_EVENT_TYPES = frozenset(
    {"task_complete", "task_completed", "turn_complete", "turn_completed"}
)
_PROVIDER_KEYS = ("model_provider", "modelProvider", "provider")


def extract_codex_provider(data: Mapping[str, Any]) -> str:
    """Returns an explicit non-empty model provider from a Codex payload, or empty string."""
    for key in _PROVIDER_KEYS:
        raw = data.get(key)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    return ""


def codex_model_meta(model: str, model_provider: str = "openai") -> dict[str, Any]:
    """Builds a Codex ATIF `ModelMetadata` dict using `model_provider` (default `'openai'`)."""
    return {"name": model, "provider": model_provider or "openai"}


def apply_codex_session_meta(target: Any, data: Mapping[str, Any]) -> None:
    """Applies `session_meta`/`legacy_header` fields onto a translator instance."""
    if data.get("cwd") and not target.cwd:
        target.cwd = str(data["cwd"])
    ver = data.get("cli_version") or data.get("cliVersion")
    if ver and not target.cli_version:
        target.cli_version = str(ver)
    if data.get("model") and not target.model:
        target.model = str(data["model"])
    if prov := extract_codex_provider(data):
        target.model_provider = prov
    if data.get("forked_from_id"):
        target.forked_from_id = str(data["forked_from_id"])
    git = data.get("git")
    if isinstance(git, Mapping):
        if git.get("branch"):
            target.git_branch = str(git["branch"])
        if git.get("commit_hash") or git.get("commit"):
            target.git_commit = str(git.get("commit_hash") or git.get("commit"))
        if git.get("repository_url") or git.get("repo_uri"):
            target.extras["repo_uri"] = str(git.get("repository_url") or git.get("repo_uri"))
    if (instr := extract_codex_instructions(data)) and not target.extras.get("system_instructions"):
        target.extras["system_instructions"] = instr
    if (tools := extract_codex_dynamic_tools(data.get("dynamic_tools"))) and not target.extras.get(
        "tools"
    ):
        target.extras["tools"] = tools


def apply_codex_turn_context(target: Any, data: Mapping[str, Any]) -> bool:
    """Applies `turn_context` updates onto `target`, returning True if any field changed."""
    changed = False
    collab = data.get("collaboration_mode")
    settings = collab.get("settings") if isinstance(collab, Mapping) else {}
    eff_model = str(
        data.get("model") or (settings.get("model") if isinstance(settings, Mapping) else "") or ""
    )
    eff_effort = str(
        data.get("effort")
        or (settings.get("reasoning_effort") if isinstance(settings, Mapping) else "")
        or ""
    )
    for attr, val in (
        ("model", eff_model),
        ("model_provider", extract_codex_provider(data)),
        ("reasoning_effort", eff_effort),
        ("cwd", str(data.get("cwd") or "")),
    ):
        if val and val != getattr(target, attr):
            setattr(target, attr, val)
            changed = True
    if (instr := extract_codex_instructions(data)) and not target.extras.get("system_instructions"):
        target.extras["system_instructions"] = instr
        changed = True
    if (sb := extract_codex_sandbox(data)) and sb != target.extras.get("sandbox"):
        target.extras["sandbox"] = sb
        changed = True
    return changed


def build_codex_trajectory_patch(
    *,
    cli_version: str,
    model: str,
    model_provider: str = "openai",
    reasoning_effort: str,
    cwd: str,
    git_branch: str,
    git_commit: str,
    forked_from_id: str,
    extras: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Builds the ATIF `trajectory` patch payload from Codex session state."""
    ex = extras or {}
    repo_uri = str(ex.get("repo_uri") or "")
    system_instructions = str(ex.get("system_instructions") or "")
    tools = ex.get("tools")
    sandbox = ex.get("sandbox")
    agent: dict[str, Any] = {"name": "codex-cli"}
    if cli_version:
        agent["version"] = cli_version
    if model or reasoning_effort:
        model_meta: dict[str, Any] = {"provider": model_provider or "openai"}
        if model:
            model_meta["name"] = model
        if reasoning_effort:
            model_meta["reasoning_effort"] = reasoning_effort
        agent["model"] = model_meta
    if system_instructions:
        agent["system_instructions"] = system_instructions
    if tools:
        agent["tools"] = tools
    patch: dict[str, Any] = {"agent": agent}
    env: dict[str, Any] = {}
    if cwd:
        env["cwd"] = cwd
    if sandbox:
        env["sandbox"] = sandbox
    if git_branch or git_commit or repo_uri:
        vcs: dict[str, Any] = {"system": "git"}
        for key, val in (("branch", git_branch), ("commit", git_commit), ("repo_uri", repo_uri)):
            if val:
                vcs[key] = val
        env["vcs"] = vcs
    if env:
        patch["environments"] = [env]
    if forked_from_id:
        patch["parent_trajectory_id"] = forked_from_id
        patch["parent_reason"] = "fork"
    return patch


def build_compacted_step(
    ts: str,
    data: Mapping[str, Any],
    first_event_id: str | None,
    last_event_id: str | None,
) -> dict[str, Any]:
    """Builds an ATIF `system` compaction step for a Codex `compacted` event."""
    summary = str(data.get("message") or data.get("summary") or "").strip()
    comp: dict[str, Any] = {"trigger": "limit", "boundary": "replace"}
    if summary:
        comp["summary"] = summary
    if first_event_id:
        comp["event_id_start"] = first_event_id
    if last_event_id:
        comp["event_id_end"] = last_event_id
    step_obj: dict[str, Any] = {
        "source": "system",
        "compaction": comp,
        "start_time": ts,
        "end_time": ts,
    }
    if summary:
        step_obj["content"] = [{"text": summary}]
    return step_obj


def build_token_count_step(
    data: Mapping[str, Any],
    prev_total_usage: dict[str, int] | None,
    *,
    prev_last_usage: Mapping[str, int] | None = None,
    model: str = "",
    model_provider: str = "openai",
) -> tuple[dict[str, Any] | None, dict[str, int] | None]:
    """Compute delta/last token metrics for a `token_count` event and updated cumulative."""
    info = data.get("info")
    if not isinstance(info, Mapping):
        return None, prev_total_usage
    last_usage = info.get("last_token_usage")
    total_usage = info.get("total_token_usage")
    parsed_total = (
        parse_codex_token_usage(total_usage)
        if isinstance(total_usage, Mapping) and total_usage
        else None
    )
    if (
        parsed_total is not None
        and prev_total_usage is not None
        and parsed_total == prev_total_usage
    ):
        return None, parsed_total
    step_metrics: dict[str, int] | None = None
    if isinstance(last_usage, Mapping) and last_usage:
        step_metrics = parse_codex_token_usage(last_usage)
    elif parsed_total is not None:
        if prev_total_usage is None:
            step_metrics = dict(parsed_total)
        else:
            delta = {
                k: max(0, cur_v - prev_total_usage.get(k, 0)) for k, cur_v in parsed_total.items()
            }
            if any(v > 0 for v in delta.values()):
                step_metrics = delta
    next_total = parsed_total if parsed_total is not None else prev_total_usage
    if step_metrics is None:
        return None, next_total
    cr_cw = step_metrics.get("cache_read_tokens", 0) + step_metrics.get("cache_write_tokens", 0)
    if "cache_read_tokens" in step_metrics or "cache_write_tokens" in step_metrics:
        step_metrics["input_tokens"] = max(step_metrics.get("input_tokens", 0), cr_cw)
    if "reasoning_tokens" in step_metrics:
        step_metrics["output_tokens"] = max(
            step_metrics.get("output_tokens", 0), step_metrics["reasoning_tokens"]
        )
    if (
        parsed_total is None
        and prev_last_usage is not None
        and step_metrics == dict(prev_last_usage)
    ):
        return None, next_total
    step_obj: dict[str, Any] = {"source": "agent", "metrics": step_metrics}
    if model:
        step_obj["model"] = codex_model_meta(model, model_provider)
    return step_obj, next_total


def build_event_msg_step(
    ts: str,
    etype: str,
    data: Mapping[str, Any],
    *,
    model: str = "",
    model_provider: str = "openai",
) -> dict[str, Any] | None:
    """Builds an ATIF step payload for completion, abort, or error `event_msg` records."""
    if etype in _COMPLETE_EVENT_TYPES:
        step: dict[str, Any] = {"source": "agent", "stop_reason": "completed"}
        if model:
            step["model"] = codex_model_meta(model, model_provider)
        return step
    if etype == "turn_aborted":
        reason = str(data.get("reason") or "aborted")
        step = {
            "source": "agent",
            "stop_reason": "cancelled",
            "error": {"message": f"Turn aborted: {reason}"},
        }
        if model:
            step["model"] = codex_model_meta(model, model_provider)
        return step
    if etype == "error":
        msg = str(data.get("message") or data.get("error") or "Unknown error")
        return {
            "source": "system",
            "content": [{"text": msg}],
            "error": {"message": msg},
            "stop_reason": "errored",
            "start_time": ts,
            "end_time": ts,
        }
    return None


def build_legacy_event_msg_step(
    ts: str,
    etype: str,
    data: Mapping[str, Any],
    *,
    model: str = "",
    model_provider: str = "openai",
) -> tuple[dict[str, Any], bool] | None:
    """Builds `(step_payload, is_user_turn_start)` for legacy `event_msg` text/reasoning."""
    msg_txt = str(data.get("message") or data.get("text") or "")
    if not msg_txt:
        return None
    if etype == "user_message":
        return (
            {"source": "user", "content": [{"text": msg_txt}], "start_time": ts, "end_time": ts},
            True,
        )
    if etype in ("agent_reasoning", "agent_message"):
        part: dict[str, Any] = (
            {"reasoning": {"text": msg_txt}} if etype == "agent_reasoning" else {"text": msg_txt}
        )
        step: dict[str, Any] = {
            "source": "agent",
            "content": [part],
            "start_time": ts,
            "end_time": ts,
        }
        if model:
            step["model"] = codex_model_meta(model, model_provider)
        return step, False
    return None


def resolve_codex_ids(
    records: Sequence[tuple[str, str, Mapping[str, Any]]],
    *,
    session_id: str,
    trajectory_id: str,
    filename: str,
    raw_data: Any,
) -> tuple[str, str, bool]:
    """Resolves `(session_id, trajectory_id, has_response_item_messages)` for Codex logs."""
    meta_id = ""
    has_resp_msgs = False
    for _, kind, data in records:
        if not meta_id and kind in ("session_meta", "legacy_header"):
            cand = str(
                data.get("id") or data.get("sessionId") or data.get("session_id") or ""
            ).strip()
            if cand:
                meta_id = cand
        if kind == "response_item" and str(data.get("type") or "").lower() == "message":
            has_resp_msgs = True
    eff_sid = (
        str(session_id or "").strip()
        or str(trajectory_id or "").strip()
        or meta_id
        or extract_last_uuid(filename)
        or fallback_id("codex", raw_data)
    )
    eff_tid = str(trajectory_id or "").strip() or eff_sid
    return eff_sid, eff_tid, has_resp_msgs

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

"""Trajectory metadata, parent resolution, and ATIF event fan-out helpers for Claude Code."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from atif.adapters._common import make_atif_event
from atif.adapters._common._helpers import safe_optional_int

_BEDROCK_PREFIXES = (
    "arn:aws:bedrock",
    "bedrock/",
    "anthropic.claude",
    "us.anthropic.",
    "eu.anthropic.",
    "apac.anthropic.",
    "global.anthropic.",
)
_VERTEX_PREFIXES = ("vertex/", "vertex_ai/", "projects/")
_PROVIDER_KEYS = ("provider", "model_provider", "modelProvider")


def extract_explicit_provider(entry: Mapping[str, Any], msg_obj: Mapping[str, Any]) -> str | None:
    """Returns an explicit non-empty provider field from `msg_obj` or `entry`, else `None`."""
    for src in (msg_obj, entry):
        for key in _PROVIDER_KEYS:
            raw = src.get(key)
            if raw is not None and str(raw).strip():
                return str(raw).strip()
    return None


def resolve_claude_provider(
    entry: Mapping[str, Any],
    msg_obj: Mapping[str, Any],
    model_name: str = "",
    *,
    default_provider: str | None = None,
) -> str | None:
    """Resolves model provider from explicit fields, default fallback, or model name."""
    explicit = extract_explicit_provider(entry, msg_obj)
    if explicit is not None:
        return explicit
    if default_provider is not None:
        return default_provider
    m = (model_name or "").strip().lower()
    if not m or m == "<synthetic>":
        return "anthropic"
    if m.startswith(_BEDROCK_PREFIXES) or ".anthropic.claude" in m:
        return "bedrock"
    if m.startswith(_VERTEX_PREFIXES) or ("claude" in m and "@" in m):
        return "vertex"
    if "claude" in m or m.startswith("anthropic/"):
        return "anthropic"
    return None


def next_claude_provider(
    entry: Mapping[str, Any],
    msg_obj: Mapping[str, Any],
    new_model: str,
    current_provider: str | None,
    *,
    session_provider: str | None = None,
    is_explicit: bool = False,
) -> tuple[str | None, bool, bool]:
    """Returns `(provider, is_explicit, changed)` without letting entry overrides stick."""
    explicit = extract_explicit_provider(entry, msg_obj)
    if explicit is not None:
        return explicit, True, explicit != current_provider
    if new_model:
        if session_provider is not None:
            return session_provider, True, session_provider != current_provider
        inferred = resolve_claude_provider({}, {}, new_model)
        return inferred, False, inferred != current_provider
    return current_provider, is_explicit, False


def build_claude_model_meta(model_name: str, provider: str | None = None) -> dict[str, Any]:
    """Builds a `ModelInfo` dict, omitting `provider` when none applies."""
    meta: dict[str, Any] = {"name": model_name}
    if provider:
        meta["provider"] = provider
    return meta


def extract_entry_metadata(
    entry: Mapping[str, Any], msg_obj: Mapping[str, Any]
) -> tuple[str, str, str, str]:
    """Extracts `(cwd, git_branch, cli_version, model)` from a Claude Code entry."""
    new_cwd = str(entry.get("cwd") or msg_obj.get("cwd") or "").strip()
    new_branch = str(
        entry.get("gitBranch") or entry.get("git_branch") or msg_obj.get("gitBranch") or ""
    ).strip()
    new_ver = str(
        entry.get("version")
        or entry.get("cliVersion")
        or entry.get("cli_version")
        or msg_obj.get("version")
        or ""
    ).strip()
    raw_model = str(msg_obj.get("model") or entry.get("model") or "").strip()
    new_model = raw_model if raw_model and raw_model != "<synthetic>" else ""
    return new_cwd, new_branch, new_ver, new_model


def build_init_trajectory_patch(
    *,
    cwd: str,
    git_branch: str,
    version: str,
    model_name: str,
    is_subagent: bool,
    parent_trajectory_id: str | None,
    provider: str | None = None,
    approval_mode: str = "",
    agent_role: str = "",
) -> dict[str, Any]:
    """Builds the initial `trajectory` patch payload for a Claude Code session."""
    agent_meta: dict[str, Any] = {"name": "claude-code"}
    if version:
        agent_meta["version"] = version
    if agent_role:
        agent_meta["role"] = agent_role
    if model_name:
        eff_prov = provider if provider is not None else resolve_claude_provider({}, {}, model_name)
        agent_meta["model"] = build_claude_model_meta(model_name, eff_prov)
    patch: dict[str, Any] = {"agent": agent_meta}
    env_meta: dict[str, Any] = {}
    if cwd:
        env_meta["cwd"] = cwd
    if approval_mode:
        env_meta["sandbox"] = {"approval_mode": approval_mode}
    if git_branch:
        env_meta["vcs"] = {"system": "git", "branch": git_branch}
    if env_meta:
        patch["environments"] = [env_meta]
    if is_subagent and parent_trajectory_id:
        patch["parent_trajectory_id"] = parent_trajectory_id
        patch["parent_reason"] = "subagent"
    return patch


def build_model_trajectory_patch(model_name: str, provider: str | None = None) -> dict[str, Any]:
    """Builds a discovered/updated model patch for the trajectory header."""
    eff_prov = provider if provider is not None else resolve_claude_provider({}, {}, model_name)
    return {
        "agent": {
            "name": "claude-code",
            "model": build_claude_model_meta(model_name, eff_prov),
        }
    }


def build_claude_meta_patch(
    *,
    update_agent: bool,
    update_env: bool,
    model_name: str,
    provider: str | None,
    version: str,
    cwd: str,
    git_branch: str,
    approval_mode: str = "",
) -> dict[str, Any]:
    """Builds an incremental trajectory metadata patch for Claude Code."""
    patch: dict[str, Any] = {}
    if update_agent:
        agent_patch: dict[str, Any] = (
            dict(build_model_trajectory_patch(model_name, provider=provider)["agent"])
            if model_name
            else {"name": "claude-code"}
        )
        if version:
            agent_patch["version"] = version
        patch["agent"] = agent_patch
    if update_env:
        env_meta: dict[str, Any] = {}
        if cwd:
            env_meta["cwd"] = cwd
        if approval_mode:
            env_meta["sandbox"] = {"approval_mode": approval_mode}
        if git_branch:
            env_meta["vcs"] = {"system": "git", "branch": git_branch}
        if env_meta:
            patch["environments"] = [env_meta]
    return patch


def apply_claude_entry_metadata(
    target: Any,
    entry: Mapping[str, Any],
    msg_obj: Mapping[str, Any],
    *,
    emit_patch: bool,
) -> dict[str, Any]:
    """Applies entry metadata onto `target` and returns any incremental trajectory patch."""
    new_cwd, new_branch, new_ver, new_model = extract_entry_metadata(entry, msg_obj)
    changed_cwd = bool(new_cwd and new_cwd != target.cwd)
    changed_branch = bool(new_branch and new_branch != target.git_branch)
    changed_ver = bool(new_ver and new_ver != target.version)
    changed_model = bool(new_model and new_model != target.model_name)
    target.provider, target.provider_is_explicit, changed_prov = next_claude_provider(
        entry,
        msg_obj,
        new_model,
        target.provider,
        session_provider=target.session_provider,
        is_explicit=target.provider_is_explicit,
    )
    target.cwd = new_cwd or target.cwd
    target.git_branch = new_branch or target.git_branch
    target.version = new_ver or target.version
    target.model_name = new_model or target.model_name
    if not emit_patch:
        return {}
    skip_model = target.emitted_model_provider and target.provider is None
    emit_model = (changed_model or changed_prov) and bool(target.model_name) and not skip_model
    update_agent = changed_ver or emit_model
    if not (update_agent or changed_cwd or changed_branch):
        return {}
    patch = build_claude_meta_patch(
        update_agent=update_agent,
        update_env=changed_cwd or changed_branch,
        model_name=target.model_name if emit_model else "",
        provider=target.provider,
        version=target.version,
        cwd=target.cwd,
        git_branch=target.git_branch,
        approval_mode=getattr(target, "approval_mode", ""),
    )
    if emit_model and target.provider:
        target.emitted_model_provider = True
    return patch


def build_compact_boundary_step(
    entry: Mapping[str, Any],
    ts: str,
    *,
    end_event_id: str | None,
) -> dict[str, Any]:
    """Builds the ATIF `system` compaction step for a `compact_boundary` record."""
    meta = entry.get("compactMetadata")
    meta_dict = meta if isinstance(meta, Mapping) else {}
    trigger_raw = str(meta_dict.get("trigger") or "limit").lower()
    trigger = "limit" if trigger_raw == "auto" else trigger_raw
    comp: dict[str, Any] = {"trigger": trigger, "boundary": "replace"}
    pre_tokens = safe_optional_int(meta_dict.get("preTokens"))
    if pre_tokens is not None and pre_tokens >= 0:
        comp["tokens_before"] = pre_tokens
    if end_event_id:
        comp["event_id_end"] = end_event_id
    summary_txt = str(entry.get("content") or "").strip()
    if summary_txt:
        comp["summary"] = summary_txt
    step_obj: dict[str, Any] = {
        "source": "system",
        "start_time": ts,
        "end_time": ts,
        "compaction": comp,
    }
    if summary_txt:
        step_obj["content"] = [{"text": summary_txt}]
    return step_obj


def build_summary_trajectory_patch(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Builds a `{"title": ...}` trajectory patch from a summary record, if non-empty."""
    sum_text = str(entry.get("summary") or entry.get("text") or entry.get("content") or "").strip()
    return {"title": sum_text} if sum_text else None


def resolve_kept_parent(
    raw_parent: Any,
    native_uuid_to_event_id: Mapping[str, str],
    skipped_parent_map: Mapping[str, str | None],
) -> str | None:
    """Walks skipped native UUIDs to find the nearest kept native parent UUID."""
    curr = str(raw_parent or "").strip()
    seen: set[str] = set()
    while curr and curr not in seen:
        seen.add(curr)
        if curr in native_uuid_to_event_id:
            return curr
        if curr in skipped_parent_map:
            curr = skipped_parent_map[curr] or ""
            continue
        return None
    return None


def fanout_atif_events(
    *,
    session_id: str,
    trajectory_id: str,
    native_uuid: str,
    branch_parent_event_id: str | None,
    timestamp: str,
    payloads: Sequence[tuple[str, dict[str, Any], str | None]],
    next_seq_fn: Callable[[], int],
) -> list[dict[str, Any]]:
    """Builds 1-to-K ATIF events using the `<uuid>#1 .. <uuid>` event_id convention."""
    events: list[dict[str, Any]] = []
    total = len(payloads)
    pending_branch = {"after_event_id": branch_parent_event_id} if branch_parent_event_id else None
    if pending_branch is not None and payloads and payloads[0][0] != "step":
        events.append(
            make_atif_event(
                session_id=session_id,
                trajectory_id=trajectory_id,
                event_id=f"{native_uuid}#branch",
                branch=pending_branch,
                timestamp=timestamp,
                seq=next_seq_fn(),
            )
        )
        pending_branch = None
    for idx, (kind, body, resp_id) in enumerate(payloads):
        ev_id = native_uuid if idx == total - 1 else f"{native_uuid}#{idx + 1}"
        kwargs: dict[str, Any] = {kind: body}
        events.append(
            make_atif_event(
                session_id=session_id,
                trajectory_id=trajectory_id,
                event_id=ev_id,
                branch=pending_branch if idx == 0 else None,
                timestamp=timestamp,
                response_id=resp_id,
                seq=next_seq_fn(),
                **kwargs,
            )
        )
    return events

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

"""Stateless 1:1 ATIF-E translator for Claude Code JSONL transcripts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps

from atif.adapters._common import consolidate_events, make_atif_event
from atif.adapters._common._helpers import EPOCH_ISO, normalize_timestamp
from atif.adapters._common.normalize import parse_optional_bool

from .control import build_control_trajectory_patch, reorder_early_tool_results
from .events import (
    apply_claude_entry_metadata,
    build_init_trajectory_patch,
    build_summary_trajectory_patch,
    extract_entry_metadata,
    extract_explicit_provider,
    fanout_atif_events,
    resolve_claude_provider,
    resolve_kept_parent,
)
from .norm import coerce_claude_entries, resolve_session_and_trajectory_ids
from .steps import (
    build_assistant_step_payload,
    build_system_payload,
    build_tool_result_action_payload,
    build_user_payloads,
)
from .turn_state import TurnBranchTracker


class ClaudeCodeTranslator:
    """Incremental 1:1 translator from Claude Code JSONL entries to ATIF-E.

    Attributes:
        session_id: ATIF session identifier; `trajectory_id`: ATIF trajectory identifier.
        is_subagent: Whether this stream represents a subagent; `parent_trajectory_id`: parent ID.
        cwd: Active workspace directory; `git_branch`: active Git branch; `version`: CLI version.
        model_name: Active model identifier; `provider`: resolved provider name.
        session_provider: Session-level provider; `provider_is_explicit`: explicit flag.
        emitted_model_provider: True after init event recorded model provider.
        approval_mode: Latest permission mode; `agent_role`: latest declared agent role.
        has_custom_title: True after `custom-title` overrides auto-generated `ai-title`.
    """

    def __init__(
        self,
        *,
        session_id: str,
        trajectory_id: str,
        is_subagent: bool = False,
        parent_trajectory_id: str | None = None,
        initial_cwd: str = "",
        initial_branch: str = "",
        initial_version: str = "",
        initial_model: str = "",
    ) -> None:
        self.session_id = session_id
        self.trajectory_id = trajectory_id
        self.is_subagent = is_subagent
        self.parent_trajectory_id = parent_trajectory_id
        self.cwd = initial_cwd
        self.git_branch = initial_branch
        self.version = initial_version
        self.model_name = initial_model if initial_model != "<synthetic>" else ""
        self.provider: str | None = (
            resolve_claude_provider({}, {}, self.model_name) if self.model_name else None
        )
        self.session_provider: str | None = None
        self.provider_is_explicit = False
        self.emitted_model_provider = False
        self.approval_mode = ""
        self.agent_role = ""
        self.has_custom_title = False

        self._init_emitted = False
        self._seq = 0
        self._synthetic_counter = 0
        self._last_ts = ""
        self._turn = TurnBranchTracker()
        self._native_uuid_to_event_id: dict[str, str] = {}
        self._skipped_parent_map: dict[str, str | None] = {}
        self._action_canonical_types: dict[str, str] = {}
        self._action_tool_names: dict[str, str] = {}
        self._boundary_trigger: str | None = None

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _next_synthetic_id(self, prefix: str = "cc") -> str:
        self._synthetic_counter += 1
        return f"{self.trajectory_id}:{prefix}-{self._synthetic_counter}"

    def _kept_parent(self, entry: Mapping[str, Any]) -> str | None:
        raw_parent = entry.get("logicalParentUuid") or entry.get("parentUuid")
        return resolve_kept_parent(
            raw_parent, self._native_uuid_to_event_id, self._skipped_parent_map
        )

    def _emit_trajectory(self, event_id: str, ts: str, patch: dict[str, Any]) -> dict[str, Any]:
        return make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=event_id,
            timestamp=ts,
            seq=self._next_seq(),
            trajectory=patch,
        )

    def _emit_init_if_needed(self, ts: str) -> list[dict[str, Any]]:
        if self._init_emitted:
            return []
        self._init_emitted = True
        if self.model_name and (self.provider or resolve_claude_provider({}, {}, self.model_name)):
            self.emitted_model_provider = True
        patch = build_init_trajectory_patch(
            cwd=self.cwd,
            git_branch=self.git_branch,
            version=self.version,
            model_name=self.model_name,
            is_subagent=self.is_subagent,
            parent_trajectory_id=self.parent_trajectory_id,
            provider=self.provider,
            approval_mode=self.approval_mode,
            agent_role=self.agent_role,
        )
        return [self._emit_trajectory(f"{self.trajectory_id}:init", ts, patch)]

    def _update_metadata_from_entry(
        self, entry: Mapping[str, Any], msg_obj: Mapping[str, Any], ts: str
    ) -> list[dict[str, Any]]:
        if not self._init_emitted:
            apply_claude_entry_metadata(self, entry, msg_obj, emit_patch=False)
            return self._emit_init_if_needed(ts)
        patch = apply_claude_entry_metadata(self, entry, msg_obj, emit_patch=True)
        return [self._emit_trajectory(self._next_synthetic_id("meta"), ts, patch)] if patch else []

    def _fanout(
        self,
        native_uuid: str,
        branch_parent: str | None,
        resolved_parent: str | None,
        ts: str,
        payloads: Sequence[tuple[str, dict[str, Any], str | None]],
    ) -> list[dict[str, Any]]:
        if not payloads:
            self._skipped_parent_map[native_uuid] = resolved_parent
            return []
        branch_parent = self._turn.effective_branch_parent(branch_parent, resolved_parent, payloads)
        events = fanout_atif_events(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            native_uuid=native_uuid,
            branch_parent_event_id=branch_parent,
            timestamp=ts,
            payloads=payloads,
            next_seq_fn=self._next_seq,
        )
        self._native_uuid_to_event_id[native_uuid] = native_uuid
        self._turn.record(native_uuid, branch_parent, resolved_parent, payloads)
        return events

    def _dispatch_entry(
        self,
        etype: str,
        entry: Mapping[str, Any],
        msg_obj: Mapping[str, Any],
        native_uuid: str,
        branch_parent: str | None,
        resolved_parent: str | None,
        ts: str,
    ) -> list[dict[str, Any]]:
        if etype in ("custom-title", "ai-title", "agent-name", "permission-mode"):
            self._skipped_parent_map[native_uuid] = resolved_parent
            patch = build_control_trajectory_patch(etype, entry, self)
            return [self._emit_trajectory(native_uuid, ts, patch)] if patch is not None else []
        if etype == "summary":
            self._skipped_parent_map[native_uuid] = resolved_parent
            patch = build_summary_trajectory_patch(entry)
            return [self._emit_trajectory(native_uuid, ts, patch)] if patch is not None else []
        if etype == "system":
            step_obj = build_system_payload(entry, ts, end_event_id=resolved_parent)
            if step_obj is not None and "compaction" in step_obj:
                self._boundary_trigger = step_obj["compaction"]["trigger"]
            payloads = [("step", step_obj, None)] if step_obj is not None else []
            return self._fanout(native_uuid, branch_parent, resolved_parent, ts, payloads)
        if etype == "tool_result":
            act = build_tool_result_action_payload(
                entry,
                entry,
                ts,
                next_id_fn=self._next_synthetic_id,
                action_canonical_types=self._action_canonical_types,
                action_tool_names=self._action_tool_names,
                session_id=self.session_id,
            )
            return self._fanout(
                native_uuid, branch_parent, resolved_parent, ts, [("action", act, None)]
            )
        if etype == "user":
            payloads = build_user_payloads(
                entry,
                msg_obj,
                ts,
                next_id_fn=self._next_synthetic_id,
                action_canonical_types=self._action_canonical_types,
                action_tool_names=self._action_tool_names,
                session_id=self.session_id,
                boundary_trigger=self._boundary_trigger,
            )
            if any(kind == "step" and "compaction" in body for kind, body, _ in payloads):
                self._boundary_trigger = None
            return self._fanout(native_uuid, branch_parent, resolved_parent, ts, payloads)
        if etype == "assistant":
            step_payload = build_assistant_step_payload(
                entry,
                msg_obj,
                native_uuid,
                ts,
                self.cwd,
                self._action_canonical_types,
                self._action_tool_names,
                default_provider=self.provider if self.provider_is_explicit else None,
            )
            resp_id = str(msg_obj.get("id") or entry.get("id") or "").strip() or None
            payloads = [("step", step_payload, resp_id)] if step_payload is not None else []
            return self._fanout(native_uuid, branch_parent, resolved_parent, ts, payloads)
        self._skipped_parent_map[native_uuid] = resolved_parent
        return []

    def feed(self, entry: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Translates a single Claude Code JSONL record into 0..K ATIF-E events."""
        raw_entry: Any = entry
        if not isinstance(raw_entry, Mapping):
            return []
        msg_raw = entry.get("message")
        msg_obj: Mapping[str, Any] = msg_raw if isinstance(msg_raw, Mapping) else entry

        native_uuid = str(entry.get("uuid") or "").strip() or self._next_synthetic_id("ev")
        resolved_parent = self._kept_parent(entry)

        is_sidechain = bool(parse_optional_bool(entry.get("isSidechain"))) or bool(
            parse_optional_bool(msg_obj.get("isSidechain"))
        )
        is_meta = bool(parse_optional_bool(entry.get("isMeta"))) or bool(
            parse_optional_bool(msg_obj.get("isMeta"))
        )
        etype = str(entry.get("type") or msg_obj.get("type") or msg_obj.get("role") or "").lower()
        if (
            (is_sidechain and not self.is_subagent)
            or is_meta
            or etype
            in (
                "progress",
                "file-history-snapshot",
                "queue-operation",
                "mode",
                "last-prompt",
                "attachment",
            )
        ):
            self._skipped_parent_map[native_uuid] = resolved_parent
            return []

        raw_ts = normalize_timestamp(
            entry.get("timestamp") or entry.get("created_at") or entry.get("time"),
            fallback="",
        )
        if raw_ts:
            self._last_ts = raw_ts
            ts = raw_ts
        else:
            ts = self._last_ts or EPOCH_ISO
        emitted = self._update_metadata_from_entry(entry, msg_obj, ts)

        branch_parent = self._turn.candidate_branch_parent(
            resolved_parent, self._native_uuid_to_event_id
        )

        emitted.extend(
            self._dispatch_entry(
                etype, entry, msg_obj, native_uuid, branch_parent, resolved_parent, ts
            )
        )
        return emitted


def translate_claude_code_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
) -> list[dict[str, Any]]:
    """Translates Claude Code JSONL/JSON into an ATIF-E `TrajectoryEvent` list."""
    entries, top_meta = coerce_claude_entries(raw_data)
    sid, tid, is_sub, parent_sid = resolve_session_and_trajectory_ids(
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        entries=entries,
        top_meta=top_meta,
        raw_data=raw_data,
    )
    init_cwd, init_branch, init_ver, init_model = extract_entry_metadata(top_meta, top_meta)
    translator = ClaudeCodeTranslator(
        session_id=sid,
        trajectory_id=tid,
        is_subagent=is_sub,
        parent_trajectory_id=parent_sid if is_sub else None,
        initial_cwd=init_cwd,
        initial_branch=init_branch,
        initial_version=init_ver,
        initial_model=init_model,
    )
    top_prov = extract_explicit_provider(top_meta, top_meta)
    if top_prov is not None:
        translator.session_provider = top_prov
        translator.provider = top_prov
        translator.provider_is_explicit = True
    events: list[dict[str, Any]] = []
    for entry in reorder_early_tool_results(entries):
        events.extend(translator.feed(entry))
    return events


def translate_claude_code(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translate Claude Code logs into an `AtifTrajectoriesDocument` or `TrajectoryWithSteps`."""
    events = translate_claude_code_to_atif_events(
        raw_data,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)

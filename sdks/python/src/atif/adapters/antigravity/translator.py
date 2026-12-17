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

"""ATIF-E translator for Antigravity `transcript*.jsonl` logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import atif.adapters.antigravity.companion as ag_companion
import atif.adapters.antigravity.events as ag_events
import atif.adapters.antigravity.metadata as ag_metadata
import atif.adapters.antigravity.parser as ag_parser
import atif.adapters.antigravity.steps as ag_steps
import atif.adapters.antigravity.tool_actions as ag_tool_actions
from atif.adapters._common import make_atif_event
from atif.adapters._common._helpers import normalize_timestamp, utc_now_iso


class AntigravityTranslator:
    """Translator from Antigravity transcript lines to ATIF-E `TrajectoryEvent`s."""

    def __init__(
        self,
        *,
        session_id: str,
        trajectory_id: str,
        agent_name: str = "antigravity",
        generator_calls: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        self.session_id = session_id
        self.trajectory_id = trajectory_id
        self.agent_name = agent_name
        self.model = ""
        self._explicit_non_planner_model = ""
        self._init_emitted = False
        self._saw_non_system_turn = False
        self._seq = 0
        self._ev_counter = 0
        self._last_ts = ""
        self._pending_actions: list[dict[str, Any]] = []
        self._orphan_outputs: list[tuple[int, str, dict[str, Any], dict[str, Any], str]] = []
        self._task_action_ids: dict[str, tuple[str, str | bool]] = {}
        raw_gen_calls: Sequence[Any] = generator_calls or ()
        self._generator_calls: list[Mapping[str, Any]] = [
            c
            for c in raw_gen_calls
            if isinstance(c, Mapping) and ag_companion.has_companion_call_metadata(c)
        ]
        self._call_by_step_idx = ag_companion.build_step_call_index(self._generator_calls)
        self._credited_calls: set[int] = set()
        self._step_models: list[str] = []
        self._env_meta: dict[str, Any] = {}
        self._agent_extra_meta: dict[str, Any] = {}
        self._has_unretried_terminal_error = False
        self._last_agent_step_errored = False

    def _next_event_id(self, idx: int | None = None, suffix: str = "") -> str:
        self._ev_counter += 1
        base = f"ag-{idx}" if idx is not None else f"ag-meta-{self._ev_counter}"
        return f"{base}{suffix}"

    def _emit(
        self,
        ts: str,
        *,
        event_id: str | None = None,
        trajectory: dict[str, Any] | None = None,
        step: dict[str, Any] | None = None,
        action: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        return make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=event_id or self._next_event_id(),
            timestamp=ts,
            seq=self._seq,
            trajectory=trajectory,
            step=step,
            action=action,
        )

    def _ensure_init(self, ts: str) -> list[dict[str, Any]]:
        if self._init_emitted:
            return []
        self._init_emitted = True
        ag: dict[str, Any] = {
            "name": self.agent_name,
            **({"model": {"name": self.model}} if self.model else {}),
        }
        return [self._emit(ts, event_id=f"{self.trajectory_id}:init", trajectory={"agent": ag})]

    def _emit_user(
        self,
        idx: int,
        entry: Mapping[str, Any],
        ts: str,
        content_text: str,
        events: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        self._saw_non_system_turn = True
        self._has_unretried_terminal_error = False
        self._last_agent_step_errored = False
        self._pending_actions.clear()
        clean_prompt, session_tag, summaries = ag_parser.parse_user_turn(content_text)
        next_agent = ag_events.resolve_user_agent_name(clean_prompt, session_tag, self.agent_name)
        if next_agent:
            self.agent_name = next_agent
            events.append(self._emit(ts, trajectory={"agent": {"name": self.agent_name}}))
        for s_idx, summary in enumerate(summaries):
            eid = self._next_event_id(idx, f"-cmp-{s_idx}")
            events.append(
                self._emit(ts, event_id=eid, step=ag_events.build_compaction_step(ts, summary))
            )
        user_step = ag_steps.build_user_step(entry, ts, clean_prompt, content_text, summaries)
        if user_step is not None:
            events.append(self._emit(ts, event_id=self._next_event_id(idx), step=user_step))
        return events

    def _emit_system(
        self,
        idx: int,
        entry: Mapping[str, Any],
        ts: str,
        step_type: str,
        content_text: str,
        events: list[dict[str, Any]],
        retried_system_error: bool,
    ) -> list[dict[str, Any]]:
        task_action: dict[str, Any] | None = None
        if step_type == "SYSTEM_MESSAGE":
            task_action = ag_tool_actions.build_task_finished_update(
                content_text,
                ts,
                self._task_action_ids,
                action_id=self._next_event_id(idx, "-task"),
            )
        parent_id = ag_events.detect_subagent_parent_id(
            idx, self._saw_non_system_turn, content_text, self.trajectory_id
        )
        if parent_id:
            traj_patch = {"parent_trajectory_id": parent_id, "parent_reason": "subagent"}
            events.append(
                self._emit(ts, event_id=self._next_event_id(idx, "-sub"), trajectory=traj_patch)
            )
        sys_step, unretried = ag_steps.build_system_step(
            ts, entry, step_type, content_text, retried_system_error=retried_system_error
        )
        if task_action is not None:
            sys_step.setdefault("content", []).append({"action_id": task_action["action_id"]})
            sys_step["actions"] = [task_action]
        if unretried:
            self._has_unretried_terminal_error = True
        events.append(self._emit(ts, event_id=self._next_event_id(idx), step=sys_step))
        return events

    def _flush_orphans(
        self,
        *,
        planner_idx: int | None,
        n_calls: int,
        preceding_only: bool = False,
    ) -> list[dict[str, Any]]:
        return ag_tool_actions.flush_orphan_outputs(
            trajectory_id=self.trajectory_id,
            orphan_outputs=self._orphan_outputs,
            pending_actions=self._pending_actions,
            task_action_ids=self._task_action_ids,
            planner_idx=planner_idx,
            n_calls=n_calls,
            emit_action=lambda o_idx, o_ts, act: self._emit(
                o_ts, event_id=self._next_event_id(o_idx), action=act
            ),
            preceding_only=preceding_only,
        )

    def _emit_planner(
        self,
        idx: int,
        entry: Mapping[str, Any],
        ts: str,
        events: list[dict[str, Any]],
        is_last_agent_turn: bool,
    ) -> list[dict[str, Any]]:
        self._saw_non_system_turn = True
        step_payload, pending, step_model = ag_steps.build_planner_turn(
            idx=idx,
            trajectory_id=self.trajectory_id,
            ts=ts,
            entry=entry,
            call_by_step_idx=self._call_by_step_idx,
            cwd=str(self._env_meta.get("cwd") or ""),
            credited_calls=self._credited_calls,
            is_last_agent_turn=is_last_agent_turn,
        )
        has_body = bool(
            step_payload.get("stop_reason") == "errored"
            or "content" in step_payload
            or "actions" in step_payload
        )
        if not has_body:
            if "metrics" not in step_payload:
                return events
        else:
            self._has_unretried_terminal_error = False
            self._last_agent_step_errored = step_payload.get("stop_reason") == "errored"

        raw_sidx = entry.get("step_index")
        p_idx = raw_sidx if isinstance(raw_sidx, int) and not isinstance(raw_sidx, bool) else None
        if self._orphan_outputs:
            events.extend(self._flush_orphans(planner_idx=p_idx, n_calls=0, preceding_only=True))

        if has_body:
            self._pending_actions.clear()
            self._pending_actions.extend(pending)
        if step_model:
            self._step_models.append(step_model)
            if not self.model:
                self.model = step_model
                ag = {"name": self.agent_name, "model": dict(step_payload["model"])}
                events.append(self._emit(ts, trajectory={"agent": ag}))
        events.append(self._emit(ts, event_id=self._next_event_id(idx), step=step_payload))
        if self._orphan_outputs:
            n_calls = len(step_payload.get("actions") or [])
            events.extend(self._flush_orphans(planner_idx=p_idx, n_calls=n_calls))
        return events

    def feed(
        self,
        idx: int,
        entry: Mapping[str, Any],
        *,
        retried_system_error: bool = False,
        is_last_agent_turn: bool = False,
    ) -> list[dict[str, Any]]:
        """Translates one Antigravity transcript entry into ATIF-E events."""
        ts = normalize_timestamp(entry.get("created_at"), fallback=utc_now_iso())
        self._last_ts = ts
        step_type = str(entry.get("type") or "").upper()
        source_raw = str(entry.get("source") or "").upper()
        content_text = str(entry.get("content") or "")
        thinking_text = str(entry.get("thinking") or "")
        tool_calls_raw = entry.get("tool_calls") or []

        ag_metadata.absorb_entry_metadata(
            entry, content_text, self._env_meta, self._agent_extra_meta
        )
        raw_agent = entry.get("agent_name") or entry.get("agent")
        if isinstance(raw_agent, Mapping):
            raw_agent = raw_agent.get("name") or raw_agent.get("id")
        if raw_agent and str(raw_agent).strip():
            self.agent_name = str(raw_agent).strip()
        explicit_model = ag_events.resolve_step_model(entry, None)
        if explicit_model:
            self.model = explicit_model
            if step_type not in ("PLANNER_RESPONSE", "MODEL_RESPONSE", "ASSISTANT"):
                self._explicit_non_planner_model = explicit_model
        if step_type == "EPHEMERAL_MESSAGE" or source_raw == "SYSTEM_SDK":
            return []

        events = self._ensure_init(ts)
        if step_type in ("USER_INPUT", "USER") or source_raw == "USER_EXPLICIT":
            return self._emit_user(idx, entry, ts, content_text, events)
        if step_type == "CHECKPOINT":
            _, metrics = ag_events.resolve_step_metrics(
                entry, self._call_by_step_idx, self._credited_calls
            )
            step_obj = ag_steps.build_checkpoint_step(ts, content_text, metrics)
            events.append(self._emit(ts, event_id=self._next_event_id(idx), step=step_obj))
            return events
        if (
            step_type in ("SYSTEM_MESSAGE", "CONVERSATION_HISTORY", "ERROR_MESSAGE")
            or source_raw == "SYSTEM"
        ):
            return self._emit_system(
                idx, entry, ts, step_type, content_text, events, retried_system_error
            )
        if ag_steps.is_tool_output_entry(
            step_type, tool_calls_raw, thinking_text, content_text, bool(self._pending_actions)
        ):
            parsed_out = ag_parser.parse_tool_output(content_text)
            matched = ag_events.match_pending_action(self._pending_actions, entry)
            if matched is not None:
                action = ag_tool_actions.build_tool_output_action(
                    idx=idx,
                    trajectory_id=self.trajectory_id,
                    entry=entry,
                    ts=ts,
                    content_text=content_text,
                    parsed_out=parsed_out,
                    matched=matched,
                    task_action_ids=self._task_action_ids,
                )
                events.append(self._emit(ts, event_id=self._next_event_id(idx), action=action))
            else:
                self._orphan_outputs.append((idx, ts, dict(entry), parsed_out, content_text))
            return events
        return self._emit_planner(idx, entry, ts, events, is_last_agent_turn)

    def finalize(self) -> list[dict[str, Any]]:
        """Emits closing trajectory metadata, multi-model summary, and status patch."""
        if not self._init_emitted:
            return []
        ts = self._last_ts or utc_now_iso()
        orphan_events = (
            self._flush_orphans(planner_idx=None, n_calls=0) if self._orphan_outputs else []
        )
        primary_model, max_ctx, model_summary = ag_metadata.summarize_generator_models(
            self._generator_calls, self._step_models
        )
        flags = (
            self._has_unretried_terminal_error,
            self._last_agent_step_errored,
            bool(self._pending_actions),
        )
        traj_patch, eff_model = ag_events.build_finalize_trajectory_patch(
            agent_name=self.agent_name,
            model=self.model,
            primary_model=primary_model,
            explicit_non_planner_model=self._explicit_non_planner_model,
            max_ctx=max_ctx,
            model_summary=model_summary,
            agent_extra_meta=self._agent_extra_meta,
            env_meta=self._env_meta,
            flags=flags,
        )
        if eff_model:
            self.model = eff_model
        return [
            *orphan_events,
            self._emit(ts, event_id=f"{self.trajectory_id}:finalize", trajectory=traj_patch),
        ]

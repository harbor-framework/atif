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

"""ATIF-E translator for OpenAI Codex CLI rollout and transcript logs."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps

import atif.adapters.codex.events as cx_events
import atif.adapters.codex.steps as cx_steps
from atif.adapters._common import consolidate_events, make_atif_event
from atif.adapters._common._helpers import EPOCH_ISO, safe_int

from .envelope import CodexTrunkTracker
from .json_stream import codex_approval
from .norm import extract_codex_message_parts, normalize_codex_records


class CodexTranslator:
    """Translator converting Codex CLI rollout records into ATIF-E `TrajectoryEvent`s.

    Attributes:
        session_id: ATIF session ID; `trajectory_id`: ATIF trajectory ID.
        has_response_item_messages: Whether `response_item` messages supersede legacy text.
        model: Active model name; `model_provider`: active provider slug; `cwd`: working directory.
        reasoning_effort: Reasoning effort; `cli_version`: CLI version; `forked_from_id`: parent.
        git_branch: Active Git branch name; `git_commit`: active Git commit hash.
        extras: Extra trajectory metadata (`repo_uri`, `system_instructions`, `tools`, `sandbox`).
    """

    def __init__(
        self,
        *,
        session_id: str,
        trajectory_id: str,
        has_response_item_messages: bool = False,
        model_provider: str = "openai",
    ) -> None:
        self.session_id, self.trajectory_id = session_id, trajectory_id
        self.has_response_item_messages = has_response_item_messages
        self.model = self.reasoning_effort = self.cwd = self.cli_version = ""
        self.model_provider = model_provider or "openai"
        self.git_branch = self.git_commit = self.forked_from_id = ""
        self.extras: dict[str, Any] = {}
        self._init_emitted = False
        self._seq = self._ev_counter = self._act_counter = 0
        self._last_ts = ""
        self._first_event_id: str | None = None
        self._last_event_id: str | None = None
        self._last_exec_event_id: str | None = None
        self._pending_branch: tuple[str, str | None] | None = None
        self._trunk = CodexTrunkTracker()
        self._user_turn_anchor_ids: list[str | None] = []
        self._action_canonical_types: dict[str, str] = {}
        self._unpaired_call_ids: deque[str] = deque()
        self._unpaired_web_search_ids: deque[str] = deque()
        self._pending_chat_calls: deque[tuple[str, str]] = deque()
        self._prev_total_token_usage: dict[str, int] | None = None
        self._prev_last_token_usage: dict[str, int] | None = None

    def _next_call_id(self) -> str:
        self._act_counter += 1
        return f"call-{self._act_counter}"

    def _pop_pending_branch(self) -> tuple[dict[str, Any], str | None]:
        pending = self._pending_branch
        self._pending_branch = None
        target = pending[1] if pending is not None else None
        self._trunk.rewind_to(target)
        branch: dict[str, Any] = {"reason": "rewind"}
        if target is not None:
            branch["after_event_id"] = target
        return branch, target

    def _record_ev(self, ts: str, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        self._ev_counter += 1
        self._seq += 1
        ev_id = f"cx-{self._ev_counter}"
        ev = make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=ev_id,
            timestamp=ts,
            seq=self._seq,
            **kwargs,
        )
        if self._first_event_id is None:
            self._first_event_id = ev_id
        self._last_event_id = ev_id
        return ev_id, ev

    def _flush_branch(self, ts: str | None = None) -> list[dict[str, Any]]:
        if self._pending_branch is None:
            return []
        branch_ts = self._pending_branch[0] or ts or self._last_ts or EPOCH_ISO
        branch_obj, target = self._pop_pending_branch()
        _, ev = self._record_ev(branch_ts, branch=branch_obj)
        self._last_exec_event_id = target
        return [ev]

    @staticmethod
    def _is_r9_step_patch(step: Mapping[str, Any] | None) -> bool:
        return (
            isinstance(step, Mapping)
            and step.get("source") == "agent"
            and set(step) <= {"source", "metrics", "stop_reason"}
        )

    def _emit(
        self,
        ts: str,
        *,
        trajectory: dict[str, Any] | None = None,
        step: dict[str, Any] | None = None,
        action: dict[str, Any] | None = None,
        is_user_start: bool = False,
        reset_dedup: bool = False,
    ) -> dict[str, Any]:
        branch_obj: dict[str, Any] | None = None
        anchor = self._last_exec_event_id
        if (
            step is not None
            and self._pending_branch is not None
            and not self._is_r9_step_patch(step)
        ):
            branch_obj, anchor = self._pop_pending_branch()
        if is_user_start:
            self._user_turn_anchor_ids.append(anchor)
        if reset_dedup:
            self._prev_last_token_usage = None
        ev_id, ev = self._record_ev(
            ts, branch=branch_obj, trajectory=trajectory, step=step, action=action
        )
        is_displaced = (
            action is not None and step is None and self._trunk.is_displaced_action_update(action)
        )
        if (step is not None or action is not None) and not is_displaced:
            self._last_exec_event_id = ev_id
            self._trunk.record(ev_id, step=step, action=action)
        return ev

    def _emit_action(
        self, ts: str, action: dict[str, Any], *, reset_dedup: bool = False
    ) -> list[dict[str, Any]]:
        return [
            *self._flush_branch(ts),
            self._emit(ts, action=action, reset_dedup=reset_dedup),
        ]

    def _build_traj_patch(self) -> dict[str, Any]:
        return cx_events.build_codex_trajectory_patch(
            cli_version=self.cli_version,
            model=self.model,
            model_provider=self.model_provider,
            reasoning_effort=self.reasoning_effort,
            cwd=self.cwd,
            git_branch=self.git_branch,
            git_commit=self.git_commit,
            forked_from_id=self.forked_from_id,
            extras=self.extras,
        )

    def _ensure_init(self, ts: str) -> list[dict[str, Any]]:
        if self._init_emitted:
            return []
        self._init_emitted = True
        return [self._emit(ts, trajectory=self._build_traj_patch())]

    def _handle_session_meta(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        cx_events.apply_codex_session_meta(self, data)
        self._init_emitted = True
        return [self._emit(ts, trajectory=self._build_traj_patch())]

    def _handle_turn_context(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        changed = cx_events.apply_codex_turn_context(self, data)
        if not self._init_emitted:
            return self._ensure_init(ts)
        return [self._emit(ts, trajectory=self._build_traj_patch())] if changed else []

    def _handle_response_item(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        out = self._ensure_init(ts)
        rtype = str(data.get("type") or "").lower()
        prov = self.model_provider
        next_id, ctypes, unpaired = (
            self._next_call_id,
            self._action_canonical_types,
            self._unpaired_call_ids,
        )
        if rtype == "message":
            built = cx_steps.build_response_message_step(ts, data, self.model, model_provider=prov)
            if built is not None:
                step, is_u = built
                out.append(self._emit(ts, step=step, is_user_start=is_u, reset_dedup=True))
        elif rtype == "agent_message":
            # Codex counts these as user turns in `thread_rolled_back`.
            step = cx_steps.build_agent_message_step(ts, data)
            out.append(self._emit(ts, step=step, is_user_start=True, reset_dedup=True))
        elif rtype == "reasoning":
            step = cx_steps.build_reasoning_step(ts, data, self.model, model_provider=prov)
            if step is not None:
                out.append(self._emit(ts, step=step, reset_dedup=True))
        elif rtype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
            act = cx_steps.build_tool_call_action(
                ts,
                rtype,
                data,
                self.cwd,
                next_id,
                ctypes,
                unpaired_call_ids=unpaired,
                unpaired_web_search_ids=self._unpaired_web_search_ids,
                known_call_ids=self._trunk.declared_actions,
            )
            out.extend(self._emit_action(ts, act, reset_dedup=True))
        elif rtype in ("function_call_output", "custom_tool_call_output"):
            upd = cx_steps.build_tool_output_action(
                ts,
                data,
                next_id,
                ctypes,
                unpaired_call_ids=unpaired,
                known_call_ids=self._trunk.declared_actions,
            )
            out.extend(self._emit_action(ts, upd))
        return out

    def _handle_event_msg(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        out = self._ensure_init(ts)
        etype = str(data.get("type") or "").lower()
        m, prov = self.model, self.model_provider
        if etype == "thread_rolled_back":
            n = max(1, safe_int(data.get("num_turns") or data.get("turns"), default=1))
            if self._user_turn_anchor_ids:
                idx = max(0, len(self._user_turn_anchor_ids) - n)
                self._pending_branch = (ts, self._user_turn_anchor_ids[idx])
                del self._user_turn_anchor_ids[idx:]
                self._prev_last_token_usage = None
        elif (
            etype in ("user_message", "agent_message", "agent_reasoning")
            and not self.has_response_item_messages
        ):
            built = cx_events.build_legacy_event_msg_step(
                ts, etype, data, model=m, model_provider=prov
            )
            if built is not None:
                step, is_u = built
                out.append(self._emit(ts, step=step, is_user_start=is_u, reset_dedup=True))
        elif etype == "token_count":
            step, self._prev_total_token_usage = cx_events.build_token_count_step(
                data,
                self._prev_total_token_usage,
                prev_last_usage=self._prev_last_token_usage,
            )
            if step is not None:
                self._prev_last_token_usage = dict(step["metrics"])
                out.append(self._emit(ts, step=step))
        elif "approval" in etype and data.get("decision") is not None:
            approval = codex_approval(data)
            cid = str(data.get("call_id") or data.get("id") or "").strip()
            if approval is not None and cid:
                act_upd: dict[str, Any] = {"action_id": cid, "approval": approval}
                if cid not in self._trunk.declared_actions:
                    act_upd["type"] = "tool"
                    act_upd["name"] = str(
                        data.get("tool_name") or data.get("name") or "tool_approval"
                    )
                out.extend(self._emit_action(ts, act_upd))
        else:
            step = cx_events.build_event_msg_step(ts, etype, data)
            if step is not None:
                out.append(self._emit(ts, step=step, reset_dedup=(etype == "error")))
        return out

    def _handle_compacted(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        out = self._ensure_init(ts)
        step = cx_events.build_compacted_step(ts, data, self._first_event_id, self._last_event_id)
        out.append(self._emit(ts, step=step, reset_dedup=True))
        return out

    def _handle_chat_msg(self, ts: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
        out = self._ensure_init(ts)
        role = str(data.get("role") or data.get("type") or "").lower()
        raw_content = data.get("content")
        parts = extract_codex_message_parts(raw_content, role)
        if not parts and isinstance(raw_content, str) and raw_content:
            parts = [{"text": raw_content}]
        if role in ("user", "system", "developer") and parts:
            src = "user" if role == "user" else "system"
            step = {"source": src, "content": parts, "start_time": ts, "end_time": ts}
            out.append(self._emit(ts, step=step, is_user_start=(role == "user"), reset_dedup=True))
        elif role in ("assistant", "model"):
            nx, ct, m, p = (
                self._next_call_id,
                self._action_canonical_types,
                self.model,
                self.model_provider,
            )
            step = cx_steps.build_chat_assistant_step(
                ts,
                parts,
                data,
                self.cwd,
                nx,
                ct,
                model=m,
                model_provider=p,
                pending_chat_calls=self._pending_chat_calls,
            )
            out.append(self._emit(ts, step=step, reset_dedup=True))
        elif role in ("tool", "function"):
            act = cx_steps.build_chat_tool_action(
                ts,
                raw_content,
                data,
                self._next_call_id,
                self._action_canonical_types,
                pending_chat_calls=self._pending_chat_calls,
                known_call_ids=self._trunk.declared_actions,
            )
            out.extend(self._emit_action(ts, act))
        return out

    def feed_record(
        self, timestamp: str, kind: str, data: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Translates a normalized Codex record into 0..K ATIF-E events."""
        if timestamp:
            self._last_ts = timestamp
            ts = timestamp
        else:
            ts = self._last_ts or EPOCH_ISO
        handlers = {
            "session_meta": self._handle_session_meta,
            "legacy_header": self._handle_session_meta,
            "turn_context": self._handle_turn_context,
            "compacted": self._handle_compacted,
            "response_item": self._handle_response_item,
            "event_msg": self._handle_event_msg,
            "chat_msg": self._handle_chat_msg,
        }
        handler = handlers.get(kind)
        return handler(ts, data) if handler is not None else []

    def finalize(self) -> list[dict[str, Any]]:
        """Flushes any trailing pending rollback branch at EOF."""
        return self._flush_branch()


def translate_codex_to_atif_events(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
) -> list[dict[str, Any]]:
    """Translates OpenAI Codex rollout or chat logs into ATIF-E `TrajectoryEvent` dicts."""
    records, _ = normalize_codex_records(raw_data)
    sid, tid, has_resp = cx_events.resolve_codex_ids(
        records,
        session_id=session_id,
        trajectory_id=trajectory_id,
        filename=filename,
        raw_data=raw_data,
    )
    tr = CodexTranslator(session_id=sid, trajectory_id=tid, has_response_item_messages=has_resp)
    events = [ev for ts, kind, data in records for ev in tr.feed_record(ts, kind, data)]
    events.extend(tr.finalize())
    return events


def translate_codex(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
    bundle: bool = True,
    self_contained: bool = False,
) -> AtifTrajectoriesDocument | TrajectoryWithSteps:
    """Translate Codex logs into an `AtifTrajectoriesDocument` or `TrajectoryWithSteps`."""
    events = translate_codex_to_atif_events(
        raw_data, session_id=session_id, trajectory_id=trajectory_id, filename=filename
    )
    return consolidate_events(events, bundle=bundle, self_contained=self_contained)

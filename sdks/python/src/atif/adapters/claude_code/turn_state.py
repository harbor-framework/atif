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

"""Active-turn lineage tracking to suppress spurious Claude Code rewind branches."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

Payload = tuple[str, dict[str, Any], str | None]


def _is_cancel_patch(body: Mapping[str, Any]) -> bool:
    return (
        body.get("source") == "agent"
        and body.get("stop_reason") == "cancelled"
        and set(body.keys()) <= {"source", "stop_reason"}
    )


def _classify_payloads(
    payloads: Sequence[Payload],
) -> tuple[bool, bool, bool, dict[str, Any] | None, str | None]:
    action_only = all(kind == "action" for kind, _, _ in payloads)
    has_action = any(kind == "action" for kind, _, _ in payloads)
    steps = [(body, rid) for kind, body, rid in payloads if kind == "step"]
    is_interrupt_only = bool(steps) and all(_is_cancel_patch(b) for b, _ in steps)
    first_body, first_resp = steps[0] if steps else (None, None)
    return action_only, has_action, is_interrupt_only, first_body, first_resp


@dataclasses.dataclass
class TurnBranchTracker:
    """Tracks the active assistant turn's UUIDs and action-result fan-in frontier."""

    last_uuid: str | None = None
    resp_id: str | None = None
    is_agent_open: bool = False
    uuids: set[str] = dataclasses.field(default_factory=set)
    action_uuids: set[str] = dataclasses.field(default_factory=set)

    def candidate_branch_parent(
        self,
        resolved_parent: str | None,
        native_uuid_to_event_id: Mapping[str, str],
    ) -> str | None:
        """Returns the prior event_id to branch after, or `None` when on the active frontier."""
        if (
            resolved_parent is not None
            and self.last_uuid is not None
            and resolved_parent != self.last_uuid
            and resolved_parent not in self.action_uuids
            and resolved_parent in native_uuid_to_event_id
        ):
            return native_uuid_to_event_id[resolved_parent]
        return None

    def _is_open_no_id_chunk(
        self,
        branch_parent: str | None,
        resolved_parent: str | None,
        first_body: dict[str, Any] | None,
        first_resp: str | None,
        *,
        allow_active_branch: bool,
    ) -> bool:
        return (
            first_resp is None
            and self.resp_id is None
            and self.is_agent_open
            and resolved_parent not in self.action_uuids
            and first_body is not None
            and first_body.get("source") == "agent"
            and not _is_cancel_patch(first_body)
            and (branch_parent is None or (allow_active_branch and resolved_parent in self.uuids))
        )

    def effective_branch_parent(
        self,
        branch_parent: str | None,
        resolved_parent: str | None,
        payloads: Sequence[Payload],
    ) -> str | None:
        """Suppresses synthetic branches for action results, active-turn chunks, and interrupts."""
        action_only, has_action, is_interrupt_only, first_body, first_resp = _classify_payloads(
            payloads
        )
        in_active = resolved_parent in self.uuids
        same_resp = bool(first_resp and first_resp == self.resp_id and in_active)
        open_no_id = self._is_open_no_id_chunk(
            branch_parent, resolved_parent, first_body, first_resp, allow_active_branch=True
        )
        if (
            action_only
            or (in_active and (has_action or is_interrupt_only))
            or same_resp
            or open_no_id
        ):
            return None
        return branch_parent

    def record(
        self,
        native_uuid: str,
        branch_parent: str | None,
        resolved_parent: str | None,
        payloads: Sequence[Payload],
    ) -> None:
        """Advances active-turn state after emitting `payloads` for `native_uuid`."""
        action_only, has_action, is_interrupt_only, first_body, first_resp = _classify_payloads(
            payloads
        )
        in_active = resolved_parent in self.uuids

        if action_only:
            if resolved_parent in (None, self.last_uuid) or in_active:
                self.uuids.add(native_uuid)
                self.action_uuids.add(native_uuid)
                self.last_uuid = native_uuid
            return

        if in_active and (has_action or is_interrupt_only):
            self.uuids.add(native_uuid)
            self.action_uuids.add(native_uuid)
            self.is_agent_open = False
            self.last_uuid = native_uuid
            return

        same_resp = bool(branch_parent is None and first_resp and first_resp == self.resp_id)
        open_no_id = self._is_open_no_id_chunk(
            branch_parent, resolved_parent, first_body, first_resp, allow_active_branch=False
        )
        if same_resp or open_no_id:
            self.uuids.add(native_uuid)
            if first_body is not None and first_body.get("stop_reason") is not None:
                self.is_agent_open = False
        else:
            self.resp_id = first_resp
            self.uuids = {native_uuid}
            self.action_uuids.clear()
            self.is_agent_open = bool(
                first_body is not None
                and first_body.get("source") == "agent"
                and first_body.get("stop_reason") is None
            )
        self.last_uuid = native_uuid

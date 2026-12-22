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

"""Translate one exported Hermes session into ATIF v2.0 events."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from functools import partial
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import parse_tool_args

_STEP_SOURCES = {"user": "user", "assistant": "agent"}


def translate_hermes_to_atif_events(session: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield a trajectory header, then the steps and actions of each message in order."""
    session_id = str(session["id"])
    make_event = partial(make_atif_event, session_id=session_id, trajectory_id=session_id)
    yield make_event(
        event_id="hermes-header",
        timestamp=normalize_timestamp(session.get("started_at")),
        trajectory={"agent": {"name": "hermes"}},
    )
    for row in session["messages"]:
        message_id = f"hermes-message-{row['id']}"
        timestamp = normalize_timestamp(row.get("timestamp"))
        text = row.get("content") or ""

        if row["role"] == "tool":
            yield make_event(
                event_id=message_id,
                timestamp=timestamp,
                action={
                    "action_id": row["tool_call_id"],
                    "output": [{"type": "text", "text": text}],
                },
            )
            continue

        source = _STEP_SOURCES.get(row["role"])
        calls = row.get("tool_calls") or []
        if source is None or not (text or calls):
            continue
        # Without a response_id, ATIF merges back-to-back agent messages into one step.
        response_id = message_id if source == "agent" else None
        yield make_event(
            event_id=message_id,
            timestamp=timestamp,
            response_id=response_id,
            step={"source": source, "content": [{"type": "text", "text": text}] if text else []},
        )
        for call in calls:
            yield make_event(
                event_id=f"{message_id}-{call['id']}",
                timestamp=timestamp,
                response_id=response_id,
                action={
                    "action_id": call["id"],
                    "type": "tool",
                    "name": call["function"]["name"],
                    "arguments": parse_tool_args(call["function"]["arguments"]),
                },
            )

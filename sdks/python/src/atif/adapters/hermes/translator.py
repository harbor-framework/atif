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
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp
from atif.adapters._common.events import make_atif_event

_STEP_SOURCES = {"user": "user", "assistant": "agent"}


def translate_hermes_to_atif_events(session: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield a trajectory header, then one step per user or assistant message with text."""
    session_id = str(session["id"])
    yield make_atif_event(
        session_id=session_id,
        trajectory_id=session_id,
        event_id="hermes-header",
        timestamp=normalize_timestamp(session.get("started_at")),
        trajectory={"agent": {"name": "hermes"}},
    )
    for row in session["messages"]:
        source = _STEP_SOURCES.get(row["role"])
        text = row.get("content")
        if source is None or not text:
            continue
        yield make_atif_event(
            session_id=session_id,
            trajectory_id=session_id,
            event_id=f"hermes-message-{row['id']}",
            timestamp=normalize_timestamp(row.get("timestamp")),
            step={"source": source, "content": [{"type": "text", "text": text}]},
        )

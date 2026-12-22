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

from atif.adapters._common._helpers import normalize_timestamp, safe_float, safe_int
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import parse_tool_args

_STEP_SOURCES = {"user": "user", "assistant": "agent"}
# Hermes stores 0 for an "unknown" cost, which would read as free, so it is left out.
_KNOWN_COST_STATUSES = {"estimated", "included"}


def _token_totals(session: Mapping[str, Any]) -> dict[str, int]:
    """Return ATIF token totals, or an empty dict when Hermes recorded no usage."""
    uncached_input = safe_int(session.get("input_tokens"))
    cache_read = safe_int(session.get("cache_read_tokens"))
    cache_write = safe_int(session.get("cache_write_tokens"))
    output = safe_int(session.get("output_tokens"))
    if not (uncached_input or cache_read or cache_write or output):
        return {}
    return {
        # Hermes keeps cached tokens out of input_tokens; ATIF's total includes them.
        "total_input_tokens": uncached_input + cache_read + cache_write,
        "total_cache_read_tokens": cache_read,
        "total_cache_write_tokens": cache_write,
        # Both formats already count reasoning as part of output.
        "total_output_tokens": output,
        "total_reasoning_tokens": safe_int(session.get("reasoning_tokens")),
    }


def _cost(session: Mapping[str, Any]) -> dict[str, Any]:
    """Return the session cost and its source, or an empty dict when it is not known."""
    status = session.get("cost_status")
    amount = session.get("estimated_cost_usd")
    if status not in _KNOWN_COST_STATUSES or amount is None:
        return {}
    return {"total_cost_usd": safe_float(amount), "cost_source": status}


def translate_hermes_to_atif_events(session: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield a trajectory header, then the steps and actions of each message in order."""
    session_id = str(session["id"])
    make_event = partial(make_atif_event, session_id=session_id, trajectory_id=session_id)
    trajectory: dict[str, Any] = {"agent": {"name": "hermes"}}
    if metrics := {**_token_totals(session), **_cost(session)}:
        trajectory["final_metrics"] = metrics
    yield make_event(
        event_id="hermes-header",
        timestamp=normalize_timestamp(session.get("started_at")),
        trajectory=trajectory,
    )
    archived_outputs = {
        row["tool_call_id"]
        for row in session["messages"]
        if row["role"] == "tool" and row.get("compacted")
    }
    for row in session["messages"]:
        message_id = f"hermes-message-{row['id']}"
        timestamp = normalize_timestamp(row.get("timestamp"))
        text = row.get("content") or ""

        if row["role"] == "tool":
            # Compaction archives the original output and leaves a trimmed active copy.
            if row.get("active") and row["tool_call_id"] in archived_outputs:
                continue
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
        reasoning = row.get("reasoning") or ""
        if source is None or not (text or calls or reasoning):
            continue
        content: list[dict[str, Any]] = []
        if reasoning:
            content.append({"type": "reasoning", "reasoning": {"text": reasoning}})
        if text:
            content.append({"type": "text", "text": text})
        # Without a response_id, ATIF merges back-to-back agent messages into one step.
        response_id = message_id if source == "agent" else None
        yield make_event(
            event_id=message_id,
            timestamp=timestamp,
            response_id=response_id,
            step={"source": source, "content": content},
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

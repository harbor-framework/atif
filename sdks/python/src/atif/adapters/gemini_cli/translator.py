"""ATIF v2.0 event translator for Google Gemini CLI logs."""

from functools import partial
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import fallback_id
from atif.adapters._common.events import make_atif_event
from atif.adapters.gemini_cli.conversation import (
    Conversation,
    parse_harness_logs,
    rebuild_conversation,
)
from atif.adapters.gemini_cli.steps import to_step, to_tool_outputs


def _find_parent(
    conversation: Conversation, mid: str, last_event_ids: dict[str, str]
) -> str | None:
    """Find the message this one continues after.

    A parent that wrote no events, like a tool result, isn't added to `last_event_ids` and is
    replaced by its own parent.
    """
    parent_id = conversation.messages[mid].parent_id
    while parent_id and parent_id not in last_event_ids:
        parent_id = conversation.messages[parent_id].parent_id
    return parent_id


def _to_branch(after_event_id: str | None) -> dict[str, str]:
    if after_event_id is None:
        return {"reason": "rewind"}
    return {"reason": "rewind", "after_event_id": after_event_id}


def _to_trajectory(conversation: Conversation, filename: str) -> dict[str, Any]:
    records = [message.record for message in conversation.messages.values()]
    models = [r["model"] for r in records if r["type"] == "gemini" and "model" in r]

    agent = {"name": "gemini-cli"}
    if models:
        agent["model"] = {"name": models[0]}

    trajectory = {"agent": agent}
    if title := conversation.metadata.get("summary"):
        trajectory["title"] = title

    # NOTE: A subagent's log doesn't name its main session, but the folder it is saved in does:
    # `chats/<main session ID>/<subagent ID>.jsonl`.
    folder = Path(filename).parent
    if conversation.metadata.get("kind") == "subagent" and folder.parent.name == "chats":
        trajectory["parent_trajectory_id"] = folder.name
        trajectory["parent_reason"] = "subagent"

    return trajectory


def translate_to_atif_events(
    conversation: Conversation, session_id: str, trajectory_id: str, filename: str
) -> list[dict[str, Any]]:
    make_event = partial(make_atif_event, session_id=session_id, trajectory_id=trajectory_id)

    start_time = conversation.metadata.get("startTime", "")
    trajectory = _to_trajectory(conversation, filename)
    events = [
        make_event(event_id=f"{trajectory_id}:init", timestamp=start_time, trajectory=trajectory)
    ]

    last_event_ids = {}
    previous_id = None

    for mid, message in conversation.messages.items():
        step = to_step(message)
        if not step:
            continue

        parent_id = _find_parent(conversation, mid, last_event_ids)
        is_rewind = parent_id != previous_id
        branch = _to_branch(last_event_ids.get(parent_id)) if is_rewind else None

        timestamp = message.record["timestamp"]
        events.append(make_event(event_id=mid, timestamp=timestamp, step=step, branch=branch))
        for output in to_tool_outputs(message):
            call_id, end_time = output["action_id"], output["end_time"]
            events.append(make_event(event_id=call_id, timestamp=end_time, action=output))

        last_event_ids[mid] = events[-1]["event"]["event_id"]
        previous_id = mid

    return events


def translate_gemini_cli_to_atif_events(
    raw_data: bytes,
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
) -> list[dict[str, Any]]:
    records = parse_harness_logs(raw_data)
    conversation = rebuild_conversation(records)
    session_id = (
        session_id or conversation.metadata.get("sessionId") or fallback_id("gemini-cli", raw_data)
    )
    trajectory_id = trajectory_id or session_id
    events = translate_to_atif_events(conversation, session_id, trajectory_id, filename)
    return events

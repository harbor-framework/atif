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

import json
from collections.abc import Iterable, Iterator, Mapping
from functools import partial
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp, safe_float, safe_int
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import data_uri_mime, parse_tool_args

_STEP_SOURCES = {"user": "user", "assistant": "agent"}
# Hermes stores 0 for an "unknown" cost, which would read as free, so it is left out.
_KNOWN_COST_STATUSES = {"estimated", "included"}
# Lines Hermes writes around a compaction summary when it stores it inside another message.
_PRIOR_TEXT_START = "[PRIOR CONTEXT — for reference only; not a new message]"
_PRIOR_TEXT_END = "[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]"
_SUMMARY_END = (
    "--- END OF CONTEXT SUMMARY — respond to the message below, not the summary above ---"
)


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


def _environment(session: Mapping[str, Any]) -> dict[str, Any]:
    """Return the session's working folder and git details, or an empty dict when none are saved.

    Hermes keeps one of each per session, the latest.
    """
    environment: dict[str, Any] = {}
    if cwd := session.get("cwd"):
        environment["cwd"] = cwd
    git = {"root_dir": session.get("git_repo_root"), "branch": session.get("git_branch")}
    if saved := {key: value for key, value in git.items() if value}:
        environment["vcs"] = {"system": "git", **saved}
    return environment


def _is_undone(row: Mapping[str, Any]) -> bool:
    """Tell rows the user rewound from rows that compaction archived.

    Older copies of a kept message have the same flags; ``_merge_copies`` removes those first.
    """
    return not row.get("active", True) and not row.get("compacted")


def _copy_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Return a key that only stored copies of the same message share.

    Hermes gives each message a ``message_uid`` and keeps it on every copy. Exports from before
    that field have no such ID, so there only a row with the same time and content is a copy.
    """
    if row["role"] == "tool":
        return ("tool", row["tool_call_id"])
    if uid := row.get("message_uid"):
        return ("uid", uid)
    if not (timestamp := row.get("timestamp")):
        return ("id", row["id"])
    # Content with images is a list, which cannot be part of a key as is.
    return (row["role"], timestamp, json.dumps([row.get("content"), row.get("tool_calls")]))


def _content_parts(content: Any) -> list[dict[str, Any]]:
    """Return a message's content as ATIF parts.

    Hermes stores plain text as a string, and text mixed with images as a list. Any other part,
    such as audio, is kept unchanged as data.
    """
    if not content:
        return []
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
        elif part.get("type") == "text":
            parts.append({"type": "text", "text": part.get("text") or ""})
        elif part.get("type") == "image_url":
            uri = part["image_url"]["url"]
            media_type = data_uri_mime(uri, default="image/png")
            parts.append({"type": "image", "source": {"media_type": media_type, "uri": uri}})
        else:
            parts.append({"type": "data", "data": part})
    return parts


def _has_media(row: Mapping[str, Any]) -> bool:
    return any(part["type"] != "text" for part in _content_parts(row.get("content")))


def _output_preference(row: Mapping[str, Any]) -> int:
    """Rank a stored copy by how likely it holds the full tool output, lowest first.

    Compaction can store a message again and trim the tool output in the newer copy. The
    original is in the replaced copy if there is one, then in the archived copy.
    """
    if _is_undone(row):  # among copies of a kept message, this is the replaced one
        return 0
    return 2 if row.get("active", True) else 1


def _merge_copies(messages: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    """Yield each message once, with its images and the output its tool first returned.

    Hermes usually saves an image as the text ``[screenshot]``, but compaction can store a copy
    that still has the image, so that copy's content is used.
    """
    rows = list(messages)
    kept = {_copy_key(row) for row in rows if not _is_undone(row)}
    outputs: dict[tuple[Any, ...], Any] = {}
    for row in sorted(rows, key=_output_preference):
        if row["role"] == "tool":
            outputs.setdefault(_copy_key(row), row.get("content"))
    with_media: dict[tuple[Any, ...], Any] = {}
    for row in rows:
        if _has_media(row) and not row.get("_compressed_summary"):
            with_media.setdefault(_copy_key(row), row["content"])
    seen: set[tuple[Any, ...]] = set()
    for row in rows:
        key = _copy_key(row)
        # Hermes can store a summary inside a copy of an earlier message, so it is never skipped.
        is_summary = bool(row.get("_compressed_summary"))
        if key in kept and (_is_undone(row) or (key in seen and not is_summary)):
            continue
        if not (_is_undone(row) or is_summary):
            seen.add(key)
        if row["role"] == "tool":
            row = {**row, "content": outputs[key]}
        if key in with_media and not is_summary:
            row = {**row, "content": with_media[key]}
        yield row


def _json_object(text: Any) -> dict[str, Any]:
    """Return the JSON object stored in ``text``, or an empty dict when there is none."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def subagent_starts(session: Mapping[str, Any]) -> dict[str, str]:
    """Map each subagent ID named in ``session`` to the ID of the call that started it.

    Later calls can message the same subagent again, so the first one is kept.
    """
    starts: dict[str, str] = {}
    for row in sorted(session["messages"], key=lambda r: r["id"]):
        if row["role"] == "tool" and row.get("tool_name") == "delegate_task":
            for subagent_id in _json_object(row.get("content")).get("subagent_ids") or []:
                starts.setdefault(subagent_id, row["tool_call_id"])
    return starts


def _parent_link(
    session: Mapping[str, Any], starts: Mapping[str, Mapping[str, str]]
) -> dict[str, str]:
    """Return the link to the session, and when known the call, that started this one."""
    parent = session.get("parent_session_id")
    if not parent:
        return {}
    link = {"parent_trajectory_id": parent}
    config = _json_object(session.get("model_config"))
    if config.get("_delegate_from") == parent:
        link["parent_reason"] = "subagent"
        # Older Hermes versions saved no subagent ID; the call is then left out, not guessed.
        if call_id := starts.get(parent, {}).get(config.get("_subagent_id", "")):
            link["parent_action_id"] = call_id
    return link


def _partition(
    parts: list[dict[str, Any]], marker: str
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """Split ``parts`` around the first ``marker`` in their text, as ``str.partition`` does."""
    for i, part in enumerate(parts):
        before, found, after = part.get("text", "").partition(marker)
        if found:
            return (
                [*parts[:i], {"type": "text", "text": before}],
                True,
                [{"type": "text", "text": after}, *parts[i + 1 :]],
            )
    return parts, False, []


def _without_blank_text(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Trim the text parts and drop those left empty."""
    trimmed = [{**p, "text": p["text"].strip()} if p["type"] == "text" else p for p in parts]
    return [part for part in trimmed if part["type"] != "text" or part["text"]]


def _split_summary(parts: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Return a compaction summary and the message stored in the same row, if any.

    Hermes puts the message either before the summary or after it.
    """
    before, found, rest = _partition(parts, _PRIOR_TEXT_END)
    if not found:
        before, rest = [], parts
    summary, _, after = _partition(rest, _SUMMARY_END)
    if before and before[0]["type"] == "text":
        text = before[0]["text"].removeprefix(_PRIOR_TEXT_START)
        before = [{"type": "text", "text": text}, *before[1:]]
    summary_text = "\n".join(part["text"] for part in summary if part["type"] == "text")
    # An image is never part of a summary, so one found there belongs to the message.
    media = [part for part in summary if part["type"] != "text"]
    own = _without_blank_text(before) or _without_blank_text(after)
    return summary_text.strip(), own + media


def _compaction_step(summary: str, start: str | None, end: str | None) -> dict[str, Any]:
    """Return the step where ``summary`` replaced the events from ``start`` to ``end``."""
    compaction = {"boundary": "replace", "summary": summary}
    if start and end:
        compaction |= {"event_id_start": start, "event_id_end": end}
    return {
        "source": "system",
        "content": [{"type": "text", "text": summary}],
        "compaction": compaction,
    }


def _rewind_to(event_id: str | None) -> dict[str, Any]:
    """Return a branch back to ``event_id``, or to the start when nothing came before."""
    return {"reason": "rewind", **({"after_event_id": event_id} if event_id else {})}


def translate_hermes_to_atif_events(
    session: Mapping[str, Any], *, starts: Mapping[str, Mapping[str, str]] | None = None
) -> Iterator[dict[str, Any]]:
    """Yield a trajectory header, then the steps and actions of each message in order.

    ``starts`` holds the ``subagent_starts`` of each session in the export, by session ID.
    """
    session_id = str(session["id"])
    make_event = partial(make_atif_event, session_id=session_id, trajectory_id=session_id)
    agent: dict[str, Any] = {"name": "hermes"}
    # Hermes keeps one model per session, the latest, so it is not repeated on each step.
    if model := session.get("model"):
        agent["model"] = {"name": model}
        if provider := session.get("billing_provider"):
            agent["model"]["provider"] = provider
    trajectory: dict[str, Any] = {"agent": agent, **_parent_link(session, starts or {})}
    if environment := _environment(session):
        trajectory["environments"] = [environment]
    if metrics := {**_token_totals(session), **_cost(session)}:
        trajectory["final_metrics"] = metrics
    yield make_event(
        event_id="hermes-header",
        timestamp=normalize_timestamp(session.get("started_at")),
        trajectory=trajectory,
    )
    last_counted: str | None = None
    # The first event the model could still see: the latest summary, or the first message.
    view_start: str | None = None
    after_undone = False
    called: set[str] = set()
    for row in _merge_copies(session["messages"]):
        message_id = f"hermes-message-{row['id']}"
        timestamp = normalize_timestamp(row.get("timestamp"))
        parts = _content_parts(row.get("content"))
        undone = _is_undone(row)
        # The rewind is its own event because ATIF ignores a branch on an action.
        if after_undone and not undone:
            yield make_event(
                event_id=f"hermes-rewind-{row['id']}",
                timestamp=timestamp,
                branch=_rewind_to(last_counted),
            )
            after_undone = False

        if row["role"] == "tool":
            action = {
                "action_id": row["tool_call_id"],
                "output": parts or [{"type": "text", "text": ""}],
            }
            # Hermes can lose the call but keep its output; the name is then only on this row.
            if row["tool_call_id"] not in called and row.get("tool_name"):
                action |= {"type": "tool", "name": row["tool_name"]}
            yield make_event(event_id=message_id, timestamp=timestamp, action=action)
            if undone:
                after_undone = True
            else:
                last_counted = message_id
                view_start = view_start or message_id
            continue

        if row.get("_compressed_summary"):
            summary, parts = _split_summary(parts)
            summary_id = f"{message_id}-summary"
            yield make_event(
                event_id=summary_id,
                timestamp=timestamp,
                step=_compaction_step(summary, view_start, last_counted),
            )
            if undone:
                after_undone = True
            else:
                last_counted = view_start = summary_id

        source = _STEP_SOURCES.get(row["role"])
        calls = row.get("tool_calls") or []
        reasoning = row.get("reasoning") or ""
        if source is None or not (parts or calls or reasoning):
            continue
        content: list[dict[str, Any]] = []
        if reasoning:
            content.append({"type": "reasoning", "reasoning": {"text": reasoning}})
        content += parts
        # Without a response_id, ATIF merges back-to-back agent messages into one step.
        response_id = message_id if source == "agent" else None
        yield make_event(
            event_id=message_id,
            timestamp=timestamp,
            response_id=response_id,
            step={"source": source, "content": content},
        )
        last_event = message_id
        for call in calls:
            called.add(call["id"])
            last_event = f"{message_id}-{call['id']}"
            name = call["function"]["name"]
            arguments = parse_tool_args(call["function"]["arguments"])
            action = {
                "action_id": call["id"],
                "type": "tool",
                "name": name,
                "arguments": arguments,
            }
            if canonical := canonicalize_action(name, arguments):
                action["canonical"] = canonical
            yield make_event(
                event_id=last_event,
                timestamp=timestamp,
                response_id=response_id,
                action=action,
            )
        if undone:
            after_undone = True
        else:
            last_counted = last_event
            view_start = view_start or message_id
    if after_undone:
        yield make_event(
            event_id="hermes-final-rewind",
            timestamp=normalize_timestamp(session["messages"][-1].get("timestamp")),
            branch=_rewind_to(last_counted),
        )

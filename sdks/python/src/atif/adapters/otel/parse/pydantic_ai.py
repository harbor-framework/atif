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

"""PydanticAI `pydantic_ai.all_messages_events` / `all_messages_events` message extraction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal

from .msg_norm import normalize_genai_message
from .salvage import attr_get, decode_payload

PYDANTIC_AI_MESSAGES_KEYS: tuple[str, ...] = (
    "pydantic_ai.all_messages_events",
    "all_messages_events",
)

_EVENT_ROLE_MAP: Mapping[str, str] = MappingProxyType(
    {
        "gen_ai.system.message": "system",
        "gen_ai.user.message": "user",
        "gen_ai.tool.message": "tool",
        "gen_ai.assistant.message": "assistant",
        "gen_ai.choice": "assistant",
    }
)


def _normalize_pydantic_item(
    item: Any,
    *,
    implicit_reasoning: bool,
) -> tuple[str | None, dict[str, Any]] | None:
    if not isinstance(item, Mapping):
        norm = normalize_genai_message(
            item, default_role="user", implicit_reasoning=implicit_reasoning
        )
        return (None, norm) if norm is not None else None

    ev_key = "event.name" if item.get("event.name") is not None else "name"
    raw_ev_name = item.get(ev_key)
    ev_name = str(raw_ev_name).strip().lower() if isinstance(raw_ev_name, str) else ""
    if ev_name in _EVENT_ROLE_MAP:
        default_role = _EVENT_ROLE_MAP[ev_name]
        raw_body = item.get("body") if item.get("body") is not None else item.get("attributes")
        if raw_body is None:
            payload = {k: v for k, v in item.items() if k != ev_key}
            if "role" not in payload and "message" not in payload:
                payload["role"] = default_role
        else:
            body: Any = raw_body
            if isinstance(raw_body, str):
                dec = decode_payload(raw_body)
                if dec is not None:
                    body = dec.value
            if isinstance(body, Mapping):
                payload = dict(body)
                if "role" not in payload and "message" not in payload:
                    payload["role"] = default_role
            else:
                payload = {"role": default_role, "content": body}
        norm = normalize_genai_message(
            payload, default_role=default_role, implicit_reasoning=implicit_reasoning
        )
        return (ev_name, norm) if norm is not None else None

    norm = normalize_genai_message(item, default_role="user", implicit_reasoning=implicit_reasoning)
    return (None, norm) if norm is not None else None


def _split_pydantic_messages(
    entries: Sequence[tuple[str | None, dict[str, Any]]],
    direction: Literal["input", "output"],
) -> list[dict[str, Any]]:
    has_choice = any(ev == "gen_ai.choice" for ev, _ in entries)
    if has_choice:
        if direction == "output":
            return [m for ev, m in entries if ev == "gen_ai.choice"]
        return [m for ev, m in entries if ev != "gen_ai.choice"]

    msgs = [m for _, m in entries]
    # Split trailing assistant turn from preceding input conversation history.
    split_idx = len(msgs)
    while split_idx > 0 and msgs[split_idx - 1]["role"] == "assistant":
        split_idx -= 1
    if direction == "output":
        return msgs[split_idx:]
    return msgs[:split_idx]


def extract_pydantic_ai_messages(
    maps: Sequence[Mapping[str, Any]],
    *,
    direction: Literal["input", "output"],
    implicit_reasoning: bool = True,
) -> tuple[list[dict[str, Any]], bool] | None:
    """Extracts input or output messages from PydanticAI `all_messages_events` attributes.

    Returns:
        `(messages, truncated)` for the requested `direction`, or `None` when
        no non-empty `all_messages_events` list yields matching messages.
    """
    for amap in maps:
        for key in PYDANTIC_AI_MESSAGES_KEYS:
            dec = decode_payload(attr_get(amap, key))
            if dec is None or not isinstance(dec.value, list):
                continue
            entries: list[tuple[str | None, dict[str, Any]]] = []
            for item in dec.value:
                parsed = _normalize_pydantic_item(item, implicit_reasoning=implicit_reasoning)
                if parsed is not None:
                    entries.append(parsed)
            if not entries:
                continue
            selected = _split_pydantic_messages(entries, direction)
            if selected:
                return selected, dec.truncated
    return None

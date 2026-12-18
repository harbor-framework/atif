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

"""Normalization of OTel/provider finish reasons to ATIF v2.0 `Step.stop_reason`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from .errors import is_error_finish_reason

_PRE_ERROR_STOP_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "aborted": "cancelled",
        "interrupted": "cancelled",
        "content_filter": "refused",
        "safety": "refused",
        "refusal": "refused",
        "refused": "refused",
        "recitation": "refused",
        "prohibited_content": "refused",
        "spii": "refused",
        "blocklist": "refused",
        "language": "refused",
        "image_safety": "refused",
        "image_prohibited_content": "refused",
        "image_recitation": "refused",
        "timeout": "timed_out",
        "timed_out": "timed_out",
        "deadline_exceeded": "timed_out",
    }
)
_POST_ERROR_STOP_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "tool_call": "tools",
        "tool_calls": "tools",
        "tool-calls": "tools",
        "tool_use": "tools",
        "function_call": "tools",
        "tools": "tools",
        "requires_action": "tools",
        "stop": "completed",
        "end_turn": "completed",
        "stop_sequence": "completed",
        "completed": "completed",
        "done": "completed",
        "length": "max_tokens",
        "max_tokens": "max_tokens",
        "max_output_tokens": "max_tokens",
        "model_length": "max_tokens",
        "context_limit": "context_limit",
        "context_length_exceeded": "context_limit",
        "model_context_window_exceeded": "context_limit",
    }
)
_STOP_REASON_SUBSTRINGS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("TOOL", "FUNCTION"), "tools"),
    (("MAX_TOKEN", "LENGTH"), "max_tokens"),
    (("SAFETY", "PROHIBITED", "REFUS", "SPII"), "refused"),
    (("CANCEL",), "cancelled"),
    (("TIMEOUT", "DEADLINE"), "timed_out"),
)


def map_otel_stop_reason(
    raw_reason: Any,
    *,
    errored: bool = False,
    has_actions: bool = False,
    error_category: str | None = None,
) -> str | None:
    """Normalizes provider finish reasons to Dec 5 ATIF v2.0 `Step.stop_reason`.

    Returns:
        The normalized stop reason string, or `None` when `raw_reason` is empty
        or `None`, `errored` is False, and `has_actions` is False.
    """
    s = str(raw_reason).strip().lower() if raw_reason is not None else ""
    cat = (error_category or "").strip().lower()
    pre = _PRE_ERROR_STOP_REASONS.get(s)
    if pre is not None:
        return pre
    if errored and cat == "cancelled":
        return "cancelled"
    if errored and cat == "timeout":
        return "timed_out"
    if errored or is_error_finish_reason(s):
        return "errored"
    if not s:
        return "tools" if has_actions else None
    mapped = _POST_ERROR_STOP_REASONS.get(s)
    if mapped is not None:
        return "tools" if (mapped == "completed" and has_actions) else mapped
    up = s.upper()
    for needles, label in _STOP_REASON_SUBSTRINGS:
        if any(n in up for n in needles):
            return label
    return s

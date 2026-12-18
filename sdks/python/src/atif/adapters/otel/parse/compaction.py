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

"""Context compaction (`compact_events`) span detection and `CompactionInfo` extraction."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common.normalize import parse_optional_bool

from .classify import is_compaction_span
from .errors import is_span_error
from .salvage import attr_get, attr_int, attr_str
from .span_model import OtelSpan

__all__ = ["extract_compaction_info", "is_compaction_declined", "is_compaction_span"]

_INT32_MAX = (1 << 31) - 1
_INT64_MAX = (1 << 63) - 1

_TRIGGER_KEYS: tuple[str, ...] = ("gen_ai.compaction.trigger", "atif.compaction.trigger")
_BOUNDARY_KEYS: tuple[str, ...] = ("gen_ai.compaction.boundary", "atif.compaction.boundary")
_EVENT_START_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.event_id_start",
    "atif.compaction.event_id_start",
)
_EVENT_END_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.event_id_end",
    "atif.compaction.event_id_end",
)
_STEP_START_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.step_id_start",
    "atif.compaction.step_id_start",
)
_STEP_END_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.step_id_end",
    "atif.compaction.step_id_end",
)
_TOKENS_BEFORE_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.tokens_before",
    "atif.compaction.tokens_before",
)
_TOKENS_AFTER_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.tokens_after",
    "atif.compaction.tokens_after",
)
_SUMMARY_KEYS: tuple[str, ...] = ("gen_ai.compaction.summary", "atif.compaction.summary")
_DECLINED_KEYS: tuple[str, ...] = ("gen_ai.compaction.declined", "atif.compaction.declined")
_TRAJ_ID_KEYS: tuple[str, ...] = (
    "gen_ai.compaction.trajectory_id",
    "atif.compaction.trajectory_id",
)


def is_compaction_declined(attrs: Mapping[str, Any]) -> bool:
    """Returns True when compaction attributes explicitly mark the compaction as declined."""
    for key in _DECLINED_KEYS:
        val = attr_get(attrs, key)
        if val is not None and parse_optional_bool(val) is True:
            return True
    return False


def _trigger_from_name(name: str) -> str | None:
    stripped = name.strip()
    if stripped.lower().startswith("compact_events "):
        tail = stripped[len("compact_events ") :].strip()
        if tail:
            return tail
    return None


def extract_compaction_info(
    sp: OtelSpan,
    *,
    trajectory_id: str,
    child_summary: str | None = None,
    log_summary: str | None = None,
) -> dict[str, Any] | None:
    """Extracts a schema-valid ATIF v2.0 `CompactionInfo` dict from a `compact_events` span.

    Returns:
        The extracted `CompactionInfo` dict, or `None` when the span errored,
        was declined, or contains no compaction metadata fields.
    """
    attrs = sp.attrs
    if is_span_error(sp.status_code, attrs) or is_compaction_declined(attrs):
        return None

    out: dict[str, Any] = {}
    trigger = attr_str(attrs, _TRIGGER_KEYS) or _trigger_from_name(sp.name)
    if trigger:
        out["trigger"] = trigger
    boundary = attr_str(attrs, _BOUNDARY_KEYS)
    if boundary:
        out["boundary"] = boundary

    ev_start = attr_str(attrs, _EVENT_START_KEYS)
    step_start = attr_int(attrs, _STEP_START_KEYS)
    if step_start is not None:
        if 1 <= step_start <= _INT32_MAX:
            out["step_id_start"] = step_start
    elif ev_start is None:
        ev_start = attr_str(attrs, _STEP_START_KEYS)
    if ev_start:
        out["event_id_start"] = ev_start

    ev_end = attr_str(attrs, _EVENT_END_KEYS)
    step_end = attr_int(attrs, _STEP_END_KEYS)
    if step_end is not None:
        if 1 <= step_end <= _INT32_MAX:
            out["step_id_end"] = step_end
    elif ev_end is None:
        ev_end = attr_str(attrs, _STEP_END_KEYS)
    if ev_end:
        out["event_id_end"] = ev_end

    tok_before = attr_int(attrs, _TOKENS_BEFORE_KEYS)
    if tok_before is not None and 0 <= tok_before <= _INT64_MAX:
        out["tokens_before"] = tok_before
    tok_after = attr_int(attrs, _TOKENS_AFTER_KEYS)
    if tok_after is not None and 0 <= tok_after <= _INT64_MAX:
        out["tokens_after"] = tok_after

    summary = (
        attr_str(attrs, _SUMMARY_KEYS)
        or (child_summary.strip() if child_summary and child_summary.strip() else None)
        or (log_summary.strip() if log_summary and log_summary.strip() else None)
    )
    if summary:
        out["summary"] = summary

    comp_tid = attr_str(attrs, _TRAJ_ID_KEYS)
    if comp_tid and comp_tid != trajectory_id:
        out["compaction_trajectory_id"] = comp_tid

    return out or None

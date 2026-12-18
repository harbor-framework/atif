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

"""Session ID and working directory resolution from OTel semantic conventions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present

from ..wire.limits import MAX_SESSION_ID_CHARS
from .span_model import OtelSpan

SESSION_ID_ATTR_KEYS: tuple[str, ...] = (
    "gen_ai.conversation.id",
    "gen_ai.session.id",
    "session.id",
    "session_id",
    "atif.session_id",
    "conversation.id",
    "conversation_id",
    "gcp.vertex.agent.session_id",
    "langgraph.thread_id",
    "langfuse.session.id",
    "openinference.session.id",
    "traceloop.association.properties.session_id",
    "ai.telemetry.metadata.sessionId",
    "atif.trajectory.id",
)

_SENTINEL_SESSION_VALUES = frozenset(
    {
        "",
        "<not specified>",
        "default",
        "unknown",
        "none",
        "null",
        "undefined",
        "0",
    }
)


def clean_session_id(raw: Any) -> str | None:
    """Normalizes a candidate session/conversation ID, filtering sentinels and resource paths."""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s or s.lower() in _SENTINEL_SESSION_VALUES:
        return None
    if "/sessions/" in s and s.startswith("projects/"):
        tail = s.rsplit("/sessions/", 1)[-1].strip("/")
        if tail:
            if tail.lower() in _SENTINEL_SESSION_VALUES:
                return None
            s = tail
    # Over-long values are not session ids; they would be copied onto every row.
    return s if len(s) <= MAX_SESSION_ID_CHARS else None


def extract_explicit_session_id(*attr_maps: Mapping[str, Any] | None) -> str | None:
    """Extracts the first non-sentinel session/conversation ID across attribute maps."""
    for amap in attr_maps:
        if not isinstance(amap, Mapping):
            continue
        for key in SESSION_ID_ATTR_KEYS:
            cleaned = clean_session_id(amap.get(key)) or clean_session_id(
                amap.get(f"gcp.label.{key}")
            )
            if cleaned:
                return cleaned
    return None


def resolve_session_id(spans: list[OtelSpan], trace_id: str) -> str:
    """Resolves the ATIF session_id for a trace, preferring root spans then all spans."""
    roots = [sp for sp in spans if not sp.parent_span_id]
    for pool in (roots, spans):
        for sp in pool:
            found = extract_explicit_session_id(sp.attrs, sp.scope_attrs, sp.resource_attrs)
            if found:
                return found
    return trace_id or "otel-session"


def resolve_cwd(attrs: Mapping[str, Any], res_attrs: Mapping[str, Any]) -> str:
    """Resolves working directory from span or resource attributes."""
    val = first_present(
        attrs,
        "process.working_directory",
        "cwd",
        "workspace.path",
        "gen_ai.workspace.path",
    ) or first_present(res_attrs, "process.working_directory", "cwd")
    return str(val or "")

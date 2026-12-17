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

"""Trusted-span HITL and policy approval extraction (`Action.approval`)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from atif._json_utils import ts_key
from atif.adapters._common._helpers import normalize_timestamp

from .salvage import attr_get, attr_str
from .span_model import OtelSpan

_DECISION_KEYS: tuple[str, ...] = (
    "gen_ai.tool.approval.decision",
    "gen_ai.approval.decision",
    "atif.action.approval.decision",
    "atif.approval.decision",
    "gcp.hitl.decision",
)
_AUTHORITY_KEYS: tuple[str, ...] = (
    "gen_ai.tool.approval.authority",
    "gen_ai.approval.authority",
    "atif.action.approval.authority",
    "atif.approval.authority",
    "gcp.hitl.decision_source",
)
_REASON_KEYS: tuple[str, ...] = (
    "gen_ai.tool.approval.reason",
    "gen_ai.approval.reason",
    "atif.action.approval.reason",
    "atif.approval.reason",
    "gcp.hitl.trigger_reason",
)
_REVIEWER_KEYS: tuple[str, ...] = (
    "gen_ai.tool.approval.reviewer",
    "gen_ai.approval.reviewer",
    "atif.action.approval.reviewer",
    "atif.approval.reviewer",
    "gcp.hitl.reviewer",
)
_TIME_KEYS: tuple[str, ...] = (
    "gen_ai.tool.approval.decision_time",
    "gen_ai.approval.decision_time",
    "atif.action.approval.decision_time",
    "atif.approval.decision_time",
    "gcp.hitl.decision_time",
)

_REJECT_RE = re.compile(r"(?:^|_)(?:reject(?:ed)?|deni(?:ed|al)?|deny)(?:_|$)")
_TIMEOUT_RE = re.compile(r"(?:^|_)(?:timeout|timed_out)(?:_|$)")
_APPROVE_RE = re.compile(
    r"^(?:(?:approval_decision|approval|decision)_)?(?:approv(?:e|ed)|allow(?:ed)?|accept(?:ed)?)$"
)

_AUTHORITY_MAP: Mapping[str, str] = MappingProxyType(
    {
        "user": "user",
        "human": "user",
        "human_interactive": "user",
        "agent": "agent",
        "policy": "policy",
        "system": "policy",
        "auto": "policy",
    }
)

_MAX_REASON_CHARS = 1024


def normalize_approval_decision(raw: str | None) -> str | None:
    """Normalizes a raw approval decision string to `'approved' | 'rejected' | 'timeout'`.

    Returns:
        The normalized decision string, or `None` if `raw` is `None`, empty, or
        not a recognized approval decision.
    """
    if not raw:
        return None
    low = raw.strip().lower().replace("-", "_").replace(" ", "_")
    if not low:
        return None
    if _REJECT_RE.search(low):
        return "rejected"
    if _TIMEOUT_RE.search(low):
        return "timeout"
    if _APPROVE_RE.fullmatch(low):
        return "approved"
    return None


def normalize_approval_authority(raw: str | None) -> str | None:
    """Normalizes a raw approval authority string to `'user' | 'agent' | 'policy'`.

    Returns:
        The normalized authority string, or `None` if `raw` is `None`, empty, or
        not a recognized authority value.
    """
    if not raw:
        return None
    low = raw.strip().lower().replace("-", "_").replace(" ", "_")
    return _AUTHORITY_MAP.get(low)


def extract_span_approval(sp: OtelSpan) -> dict[str, Any] | None:
    """Extracts a schema-valid ATIF v2.0 `ApprovalInfo` strictly from trusted span attributes.

    Never reads untrusted tool arguments or tool outputs. Returns None unless both `decision`
    and `authority` normalize to valid ATIF v2.0 values.
    """
    attrs = sp.attrs
    decision = normalize_approval_decision(attr_str(attrs, _DECISION_KEYS))
    authority = normalize_approval_authority(attr_str(attrs, _AUTHORITY_KEYS))
    if decision is None or authority is None:
        return None
    out: dict[str, Any] = {"decision": decision, "authority": authority}
    reason = attr_str(attrs, _REASON_KEYS)
    if reason:
        out["reason"] = reason[:_MAX_REASON_CHARS]
    reviewer = attr_str(attrs, _REVIEWER_KEYS)
    if reviewer:
        out["reviewer"] = reviewer
    decision_time = ""
    for key in _TIME_KEYS:
        raw_time = attr_get(attrs, key)
        if raw_time is None or raw_time == "":
            continue
        norm_ts = normalize_timestamp(raw_time)
        if not norm_ts:
            continue
        try:
            ts_key(norm_ts)
        except ValueError:
            continue
        decision_time = norm_ts
        break
    if decision_time:
        out["decision_time"] = decision_time
    elif sp.has_end_time and sp.end_ts:
        out["decision_time"] = sp.end_ts
    return out

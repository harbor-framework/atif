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

"""mini-swe-agent trajectory document loading, detection, and field normalization helpers."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp, safe_optional_int
from atif.adapters._common.normalize import data_uri_mime, normalize_token_metrics

AGENT_NAME = "mini-swe-agent"
EXTENSION_NAMESPACE = "com.mini-swe-agent"
NOT_EXECUTED_INFO = "action was not executed"

_FORMAT_PREFIX = "mini-swe-agent"
# mini-swe-agent 2.0 changed the document to format 1.1. Format 1 (mini-swe-agent 1.x) keeps
# each command inside the assistant text and has none of the keys that this adapter reads.
_SUPPORTED_FORMAT_RE = re.compile(r"^mini-swe-agent-1\.(\d+)$")
_SESSION_SUFFIXES: tuple[str, ...] = (".traj.json", ".trajectory.json", ".json", ".jsonl")
# File names that mini-swe-agent or Harbor give to every run; they do not identify a session.
_GENERIC_STEMS = frozenset(
    {"mini-swe-agent", "last_mini_run", "last_swebench_single_run", "trajectory", "traj"}
)
_SESSION_ID_MESSAGES = 3
_ATIF_RECORD_TYPES = frozenset({"meta", "event", "session", "trajectory", "step"})
_TOP_KEY_RE = re.compile(r'^\{\s*"(?:info|messages|trajectory_format)"\s*:')
_FORMAT_MARKER_RE = re.compile(
    r'"trajectory_format"\s*:\s*"mini-swe-agent|"mini_version"\s*:\s*"[^"]'
)
_TEXT_PART_TYPES = frozenset(
    {"text", "input_text", "output_text", "summary_text", "reasoning_text"}
)

_STOP_REASONS: dict[str, str] = {
    "stop": "completed",
    "end_turn": "completed",
    "completed": "completed",
    "tool_calls": "tools",
    "function_call": "tools",
    "tool_use": "tools",
    "length": "max_tokens",
    "max_tokens": "max_tokens",
    "max_output_tokens": "max_tokens",
    "content_filter": "refused",
    "refusal": "refused",
    "failed": "errored",
    "cancelled": "cancelled",
}
_EXIT_STATUSES: dict[str, str] = {
    "Submitted": "completed",
    "ContextWindowExceededError": "context_limit",
}
_LIMITS_EXCEEDED = "LimitsExceeded"


def decode_raw_text(raw: str | bytes) -> str:
    """Decode bytes/str input and strip any leading UTF-8 BOM."""
    text = (
        raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    )
    return text.lstrip("\ufeff")


def is_trajectory_document(obj: Any) -> bool:
    """Return True when ``obj`` is a parsed mini-swe-agent trajectory document."""
    if not isinstance(obj, Mapping) or not isinstance(obj.get("messages"), list):
        return False
    return str(obj.get("trajectory_format") or "").startswith(_FORMAT_PREFIX)


def is_supported_format(trajectory_format: Any) -> bool:
    """Return True for trajectory format 1.1 and the later 1.x formats."""
    match = _SUPPORTED_FORMAT_RE.match(str(trajectory_format or ""))
    return match is not None and int(match.group(1)) >= 1


def load_trajectory_document(text: str) -> dict[str, Any] | None:
    """Parse the one JSON document that mini-swe-agent saves per run, or return ``None``."""
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        return None
    return obj if is_trajectory_document(obj) else None


def looks_like_mini_swe_agent(raw: str | bytes) -> bool:
    """Return True if ``raw`` is, or is the start of, a mini-swe-agent trajectory document."""
    stripped = decode_raw_text(raw).strip()
    if not stripped.startswith("{"):
        return False
    try:
        obj = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        obj = None
    if obj is not None:
        return is_trajectory_document(obj)
    # The sample is not one JSON document: it is either line-delimited records of another
    # format, or a prefix of a document that is larger than the detection window.
    first_line = stripped.split("\n", 1)[0].strip()
    try:
        first = json.loads(first_line)
    except (json.JSONDecodeError, RecursionError):
        first = None
    if isinstance(first, Mapping):
        if first.get("type") in _ATIF_RECORD_TYPES:
            return False
        return is_trajectory_document(first)
    return bool(_TOP_KEY_RE.match(stripped)) and bool(_FORMAT_MARKER_RE.search(stripped))


def derive_session_id(
    *, explicit_id: str = "", filename: str = "", document: Mapping[str, Any] | None = None
) -> str:
    """Resolve a deterministic session ID from the caller's hint, the file name, or the content.

    The saved document holds no session identifier. A file name that names the run is used
    as is. Names shared by every run (``last_mini_run.traj.json``, Harbor's
    ``mini-swe-agent.trajectory.json``) fall back to a hash of the first messages of the run:
    the system prompt, the task and the first model turn, which carries a time and a
    response ID. mini-swe-agent saves after every step, and this ID stays the same while the
    log grows.
    """
    if explicit_id.strip():
        return explicit_id.strip()
    if stem := session_stem(filename):
        return stem
    messages = mapping(document).get("messages")
    head = messages[:_SESSION_ID_MESSAGES] if isinstance(messages, list) else []
    text = json.dumps(head, sort_keys=True, default=str)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{AGENT_NAME}-{digest}"


def session_stem(filename: str) -> str | None:
    """Return the part of ``filename`` that names one run, or ``None`` for a shared name."""
    name = PurePosixPath(filename.replace("\\", "/")).name
    for suffix in _SESSION_SUFFIXES:
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    stem = name.strip()
    return stem if stem and stem.lower() not in _GENERIC_STEMS else None


def mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, otherwise an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def non_empty_str(value: Any) -> str | None:
    """Return ``value`` when it is a non-blank string, otherwise ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def message_timestamp(message: Mapping[str, Any]) -> str:
    """Return the RFC 3339 time mini-swe-agent recorded for ``message``, or ``""``."""
    raw = mapping(message.get("extra")).get("timestamp")
    if raw is None or isinstance(raw, bool):
        return ""
    return normalize_timestamp(raw, fallback="")


def _media_part(url: Any) -> dict[str, Any] | None:
    if not isinstance(url, str) or not url.strip():
        return None
    return {"source": {"media_type": data_uri_mime(url, default="image/png"), "uri": url}}


def content_parts(content: Any) -> list[dict[str, Any]]:
    """Convert a message ``content`` (string or OpenAI-style part list) into ATIF content parts.

    Text stays text and images stay structured media parts. Tool-call blocks are skipped
    because they are read from ``tool_calls``, ``output`` and ``extra.actions`` instead.
    """
    if isinstance(content, str):
        return [{"text": content}] if content.strip() else []
    if not isinstance(content, list):
        return []
    parts: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, str):
            if block.strip():
                parts.append({"text": block})
            continue
        if not isinstance(block, Mapping):
            continue
        btype = str(block.get("type") or "").lower()
        if btype in _TEXT_PART_TYPES or (not btype and "text" in block):
            if text := non_empty_str(block.get("text")):
                parts.append({"text": text})
        elif btype == "image_url":
            image = block.get("image_url")
            url = image.get("url") if isinstance(image, Mapping) else image
            if part := _media_part(url):
                parts.append(part)
        elif btype == "input_image":
            if part := _media_part(block.get("image_url")):
                parts.append(part)
        elif btype in ("thinking", "reasoning", "redacted_thinking"):
            # A redacted block holds no text; its opaque ``data`` is kept as the signature.
            reasoning = reasoning_part(
                block.get("thinking") or block.get("text"),
                block.get("signature") or block.get("data"),
            )
            if reasoning is not None:
                parts.append(reasoning)
        elif btype == "refusal" and (text := non_empty_str(block.get("refusal"))):
            parts.append({"text": text})
    return parts


def reasoning_part(text: Any, signature: Any = None) -> dict[str, Any] | None:
    """Build an ATIF reasoning part, or ``None`` when there is neither text nor signature."""
    reasoning: dict[str, Any] = {}
    if clean_text := non_empty_str(text):
        reasoning["text"] = clean_text
    if clean_sig := non_empty_str(signature):
        reasoning["signature"] = clean_sig
    return {"type": "reasoning", "reasoning": reasoning} if reasoning else None


def parts_text(parts: list[dict[str, Any]]) -> str:
    """Join the text of ``parts`` (text parts only)."""
    return "\n".join(p["text"] for p in parts if isinstance(p.get("text"), str))


def usage_metrics(usage: Any) -> dict[str, Any]:
    """Normalize a Chat Completions or Responses API ``usage`` object to ATIF step metrics.

    Both report ``input`` and ``output`` counts that already include cached and reasoning
    tokens. A provider that reports a cached count above the input count is clamped by
    :func:`normalize_token_metrics` so the inclusive-accounting rule holds.
    """
    if not isinstance(usage, Mapping):
        return {}
    in_details = mapping(usage.get("prompt_tokens_details") or usage.get("input_tokens_details"))
    out_details = mapping(
        usage.get("completion_tokens_details") or usage.get("output_tokens_details")
    )

    def _first(*values: Any) -> int | None:
        for value in values:
            parsed = safe_optional_int(value)
            if parsed is not None:
                return parsed
        return None

    return dict(
        normalize_token_metrics(
            _first(usage.get("prompt_tokens"), usage.get("input_tokens")),
            _first(usage.get("completion_tokens"), usage.get("output_tokens")),
            cache_read=_first(
                in_details.get("cached_tokens"), usage.get("cache_read_input_tokens")
            ),
            cache_write=_first(
                in_details.get("cache_write_tokens"),
                in_details.get("cache_creation_tokens"),
                usage.get("cache_creation_input_tokens"),
            ),
            reasoning=_first(out_details.get("reasoning_tokens")),
        )
    )


def map_stop_reason(raw: Any) -> str | None:
    """Map a provider ``finish_reason`` or Responses ``status`` to an ATIF stop reason."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    return _STOP_REASONS.get(raw.strip().lower())


def response_stop_reason(response: Mapping[str, Any]) -> str | None:
    """Return the ATIF stop reason of a Chat Completions or Responses API response object."""
    if response.get("object") == "response" or "output" in response:
        if response.get("status") == "incomplete":
            reason = mapping(response.get("incomplete_details")).get("reason")
            return map_stop_reason(reason) or "errored"
        return map_stop_reason(response.get("status"))
    choices = response.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    return map_stop_reason(mapping(first).get("finish_reason"))


def map_exit_status(exit_status: str, *, step_limit: Any = None, api_calls: Any = None) -> str:
    """Map mini-swe-agent's ``exit_status`` to an ATIF trajectory status.

    ``LimitsExceeded`` covers the step limit and the cost limit. It is ``max_steps`` only
    when the run reached its configured step limit; a cost or time limit is ``failed``.
    """
    if exit_status == _LIMITS_EXCEEDED:
        limit, calls = safe_optional_int(step_limit), safe_optional_int(api_calls)
        if limit is not None and calls is not None and 0 < limit <= calls:
            return "max_steps"
    return _EXIT_STATUSES.get(exit_status, "failed")

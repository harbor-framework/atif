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

"""Format detection, record normalization, and envelope re-exports for Codex logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import normalize_timestamp, parse_json_or_jsonl

from .envelope import (
    extract_codex_message_parts as extract_codex_message_parts,
)
from .envelope import (
    extract_tool_call_spec as extract_tool_call_spec,
)
from .envelope import (
    parse_codex_output_envelope as parse_codex_output_envelope,
)
from .envelope import (
    parse_codex_token_usage as parse_codex_token_usage,
)
from .json_stream import looks_like_codex_exec_json, normalize_codex_exec_json_lines

CODEX_ROLLOUT_TYPES = frozenset(
    {
        "session_meta",
        "response_item",
        "event_msg",
        "turn_context",
        "compacted",
    }
)
CODEX_SYNTHETIC_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "<user_shell_command>",
    "# AGENTS.md instructions",
)
_LEGACY_ITEM_TYPES = frozenset(
    {
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "reasoning",
        "local_shell_call",
        "web_search_call",
    }
)
_EXCLUDED_CODEX_KEYS = frozenset(
    {
        "resourceSpans",
        "resource_spans",
        "resourceLogs",
        "resource_logs",
        "schema_version",
        "trajectory_format",  # mini-swe-agent trajectory documents
    }
)
_NON_CODEX_MODEL_MARKERS = ("claude", "anthropic", "gemini")


def _is_excluded_codex_obj(obj: Mapping[str, Any]) -> bool:
    if any(k in obj for k in _EXCLUDED_CODEX_KEYS) or isinstance(obj.get("steps"), list):
        return True
    meta = obj.get("meta")
    if isinstance(meta, Mapping) and (
        isinstance(meta.get("schema_version"), str)
        or isinstance(obj.get("trajectories"), list)
        or isinstance(obj.get("events"), list)
    ):
        return True
    if obj.get("sessionId") and isinstance(obj.get("type"), str):
        return True
    step_idx = obj.get("step_index")
    return isinstance(step_idx, int) and not isinstance(step_idx, bool)


def _looks_like_codex_doc(parsed: Mapping[str, Any]) -> bool:
    return isinstance(parsed.get("items"), list) and isinstance(parsed.get("session"), Mapping)


def _looks_like_codex_lines(lines: Sequence[Mapping[str, Any]]) -> bool:
    if not lines:
        return False
    sample = lines[:64]
    if any(
        obj.get("type") in CODEX_ROLLOUT_TYPES and isinstance(obj.get("payload"), Mapping)
        for obj in sample
    ):
        return True
    if looks_like_codex_exec_json(sample):
        return True
    if any(_is_excluded_codex_obj(obj) for obj in sample):
        return False
    first = lines[0]
    if (
        "type" not in first
        and "record_type" not in first
        and "timestamp" in first
        and ("instructions" in first or "git" in first)
        and not any(k in first for k in ("messages", "steps", "turns", "role", "schema_version"))
    ):
        return True
    return any(
        obj.get("record_type") == "state"
        or obj.get("type") in _LEGACY_ITEM_TYPES
        or (
            obj.get("type") == "message"
            and "isSidechain" not in obj
            and obj.get("role") in ("user", "assistant", "system", "developer")
            and isinstance(obj.get("content"), list)
            and any(
                isinstance(p, Mapping) and p.get("type") in ("input_text", "output_text")
                for p in obj["content"]
            )
        )
        for obj in sample
    )


def _looks_like_codex_single_doc(doc: Mapping[str, Any]) -> bool:
    if (
        _looks_like_codex_doc(doc)
        or (doc.get("type") in CODEX_ROLLOUT_TYPES and isinstance(doc.get("payload"), Mapping))
        or looks_like_codex_exec_json([doc])
    ):
        return True
    if _is_excluded_codex_obj(doc):
        return False
    raw_msgs = doc.get("messages") or doc.get("turns") or []
    if not (isinstance(raw_msgs, list) and raw_msgs):
        return False
    model_str = str(doc.get("model") or "").strip().lower()
    if any(marker in model_str for marker in _NON_CODEX_MODEL_MARKERS):
        return False
    has_oai_tool = any(
        isinstance(m, Mapping)
        and (
            bool(m.get("tool_calls"))
            or bool(m.get("function_call"))
            or m.get("role") in ("tool", "function")
        )
        for m in raw_msgs
    )
    if has_oai_tool:
        return True
    return bool(model_str) and any(
        isinstance(m, Mapping) and m.get("role") in ("user", "assistant") and "message" not in m
        for m in raw_msgs
    )


def looks_like_codex(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> bool:
    """Returns True if `raw_data` matches Codex CLI rollout or OpenAI chat format."""
    doc, lines, _ = parse_json_or_jsonl(raw_data)
    if doc is not None:
        return _looks_like_codex_single_doc(doc)
    return _looks_like_codex_lines(lines)


def _normalize_codex_doc_object(
    doc: Mapping[str, Any],
) -> tuple[list[tuple[str, str, dict[str, Any]]], bool] | None:
    if _looks_like_codex_doc(doc):
        s_dict = dict(doc.get("session") or {})
        records: list[tuple[str, str, dict[str, Any]]] = [
            (normalize_timestamp(s_dict.get("timestamp")), "session_meta", s_dict)
        ]
        for item in doc.get("items") or []:
            if isinstance(item, Mapping):
                ts = normalize_timestamp(item.get("timestamp") or item.get("created_at"))
                records.append((ts, "response_item", dict(item)))
        return records, False
    if doc.get("type") in CODEX_ROLLOUT_TYPES or not isinstance(
        doc.get("messages") or doc.get("turns"), list
    ):
        return None
    chat_records: list[tuple[str, str, dict[str, Any]]] = []
    meta_keys = ("id", "sessionId", "session_id", "model", "model_provider", "provider")
    if any(doc.get(k) for k in meta_keys):
        meta_payload: dict[str, Any] = {
            "id": doc.get("id") or doc.get("sessionId") or doc.get("session_id") or "",
            "model": doc.get("model") or "",
        }
        prov = doc.get("model_provider") or doc.get("provider")
        if prov:
            meta_payload["model_provider"] = prov
        ts = normalize_timestamp(doc.get("timestamp") or doc.get("created_at"))
        chat_records.append((ts, "session_meta", meta_payload))
    for msg in doc.get("messages") or doc.get("turns") or []:
        if isinstance(msg, Mapping):
            ts = normalize_timestamp(msg.get("created_at") or msg.get("timestamp"))
            chat_records.append((ts, "chat_msg", dict(msg)))
    return chat_records, True


def normalize_codex_records(
    raw_data: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> tuple[list[tuple[str, str, dict[str, Any]]], bool]:
    """Normalizes Codex rollout or chat inputs into `(timestamp, kind, payload)` tuples."""
    doc, lines, _ = parse_json_or_jsonl(raw_data)
    if doc is not None:
        normalized_doc = _normalize_codex_doc_object(doc)
        if normalized_doc is not None:
            return normalized_doc
        lines = [doc]
    if not lines:
        return [], False

    is_modern = any(
        obj.get("type") in CODEX_ROLLOUT_TYPES and isinstance(obj.get("payload"), Mapping)
        for obj in lines
    )
    if not is_modern and looks_like_codex_exec_json(lines):
        return normalize_codex_exec_json_lines(lines), False
    out: list[tuple[str, str, dict[str, Any]]] = []
    if is_modern:
        for ln in lines:
            ts = normalize_timestamp(ln.get("timestamp") or ln.get("created_at"))
            if "type" not in ln and (
                ln.get("role") in ("user", "assistant", "tool", "function") or ln.get("tool_calls")
            ):
                out.append((ts, "chat_msg", dict(ln)))
                continue
            p = ln.get("payload")
            payload = dict(p) if isinstance(p, Mapping) else dict(ln)
            out.append((ts, str(ln.get("type") or "response_item"), payload))
        return out, False

    if any(
        obj.get("role") in ("user", "assistant", "tool", "function") or obj.get("tool_calls")
        for obj in lines
    ) and not any("type" in obj for obj in lines):
        return [
            (normalize_timestamp(ln.get("created_at") or ln.get("timestamp")), "chat_msg", dict(ln))
            for ln in lines
        ], True

    for ln in lines:
        ts = normalize_timestamp(ln.get("timestamp") or ln.get("created_at"))
        if "type" not in ln and "record_type" not in ln:
            out.append((ts, "legacy_header", dict(ln)))
        elif ln.get("record_type") != "state":
            out.append((ts, "response_item", dict(ln)))
    return out, False

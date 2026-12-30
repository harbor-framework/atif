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

"""Detection and field normalization for OpenCode exports and run logs."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import format_iso, parse_iso_time, safe_optional_int
from atif.adapters._common.normalize import normalize_token_metrics, parse_non_negative_float

MEDIA_REF_RE = re.compile(r"^media:([0-9a-f]{64})$")

_STOP_REASONS = {
    "stop": "completed",
    "tool-calls": "tools",
    "length": "max_tokens",
    "content-filter": "refused",
    "error": "errored",
}
_ERROR_STOP_REASONS = {
    "MessageAbortedError": "cancelled",
    "aborted": "cancelled",
    "compaction.interrupted": "cancelled",
    "ContextOverflowError": "context_limit",
    "MessageOutputLengthError": "max_tokens",
    "output-limit": "max_tokens",
    "ContentFilterError": "refused",
    "provider.content-filter": "refused",
    "provider.timeout": "timed_out",
}
# V2 stores context overflow as ``provider.invalid-request``; these mirror
# the common patterns in OpenCode's ``ai/src/provider-error.ts``.
_OVERFLOW_RE = re.compile(
    r"prompt is too long|too long for (?:the )?(?:requested|selected) model|"
    r"context[_ ](?:window|length|limit|size)|maximum (?:prompt|context|allowed input) length|"
    r"exceeds maximum input length|too many tokens|token limit exceeded|"
    r"prompt too long|prompt exceeds max length",
    re.IGNORECASE,
)
_OVERFLOW_CODES = frozenset({"provider.invalid-request", "APIError", "UnknownError", "unknown"})

_POLICY_DENIAL_RE = re.compile(
    r"^(?:Permission denied: [\w.:-]+$"
    r"|The user has specified a rule which prevents you from using this specific tool call"
    r"|Blocked by (?:configuration|.+'s) policy$"
    r"|Permission \S+ needs approval, and nobody is present to give it$"
    r"|This non-interactive run cannot ask the user for permission"
    r"|This is a /btw side thread)"
)
_USER_DENIAL_PREFIXES = (
    "The user rejected permission to use this specific tool call",
    "The user declined this tool call",
    "The user declined the request",
)
_REJECTION_CODES = frozenset({"", "permission.rejected", "tool.execution", "aborted"})

_SIGNATURE_KEYS = ("signature", "redactedData", "thoughtSignature", "reasoningEncryptedContent")
_OUTCOMES = {"succeeded": "completed", "failed": "failed", "interrupted": "cancelled"}


def as_mapping(val: Any) -> Mapping[str, Any]:
    """Return ``val`` if it is a mapping, else an empty dict."""
    return val if isinstance(val, Mapping) else {}


def as_seq(val: Any) -> Sequence[Any]:
    """Return ``val`` if it is a list or tuple, else an empty tuple."""
    return val if isinstance(val, (list, tuple)) else ()


def as_str(val: Any) -> str:
    """Return a stripped string for str values, else ``""``."""
    return val.strip() if isinstance(val, str) else ""


def as_maps(val: Any) -> list[Mapping[str, Any]]:
    """Return the mapping items of a list or tuple."""
    return [item for item in as_seq(val) if isinstance(item, Mapping)]


def nn_int(val: Any) -> int | None:
    """Parse ``val`` as an optional non-negative integer."""
    parsed = safe_optional_int(val) if not isinstance(val, str) else None
    return max(0, parsed) if parsed is not None else None


def iso_time(value: Any) -> str:
    """Normalize an OpenCode epoch-millisecond timestamp into RFC 3339 UTC."""
    if value == 0:
        return ""
    parsed = parse_iso_time(value)
    return format_iso(parsed) if parsed is not None else ""


def later_time(first: str, second: str) -> str:
    """Return the later of two RFC 3339 timestamps, ignoring empty or invalid values."""
    if not first or not second:
        return first or second
    a, b = parse_iso_time(first), parse_iso_time(second)
    return first if a is not None and (b is None or b < a) else second


def duration_ms(start: Any, end: Any) -> float | None:
    """Return the milliseconds between two timestamps when both are known and ordered."""
    if not start or not end:
        return None
    a, b = parse_iso_time(start), parse_iso_time(end)
    if a is None or b is None or b < a:
        return None
    return (b - a).total_seconds() * 1000.0


def append_text(parts: list[dict[str, Any]], text: str) -> None:
    """Append a text part, separating it from a preceding text part with a newline."""
    if not text:
        return
    if parts and parts[-1].get("type") == "text":
        prev = parts[-1]["text"]
        sep = "" if prev[-1:].isspace() or text[0].isspace() else "\n"
        parts[-1]["text"] = f"{prev}{sep}{text}"
    else:
        parts.append({"type": "text", "text": text})


def append_reasoning(parts: list[dict[str, Any]], part: Mapping[str, Any]) -> None:
    """Append a reasoning part, keeping unsigned neighbours separated by a newline."""
    text = part.get("text") if isinstance(part.get("text"), str) else ""
    sig = next(
        (
            s
            for key in ("native", "state", "metadata")
            for data in (as_mapping(part.get(key)),)
            for cand in (data, *data.values())
            for sig_key in _SIGNATURE_KEYS
            if (s := as_str(as_mapping(cand).get(sig_key)))
        ),
        "",
    )
    if not text and not sig:
        return
    prev = as_mapping(parts[-1].get("reasoning")) if parts else {}
    if prev and not sig and "signature" not in prev:
        parts[-1]["reasoning"] = {"text": f"{prev['text']}\n{text}"}
        return
    body = {k: v for k, v in (("text", text), ("signature", sig)) if v}
    parts.append({"type": "reasoning", "reasoning": body})


def exit_code(meta: Mapping[str, Any]) -> int | None:
    """Return the integer process exit code recorded in tool metadata."""
    raw = meta.get("exit")
    return safe_optional_int(raw) if isinstance(raw, (int, float)) else None


_V1_SHELL_TAG = re.compile(
    r"<(?:shell|bash)_metadata>\n(?:(?:shell|bash) tool terminated command|"
    r"User aborted the command)"
)


def metadata_failure(meta: Mapping[str, Any], output: str = "") -> str:
    """Describe a failure OpenCode records on a ``completed`` shell or execute call."""
    if meta.get("exit", 0) is None and (tag := _V1_SHELL_TAG.search(output)):
        # V1 reports timeouts and aborts only in a trailer on the output.
        return "Command timed out" if "terminated" in tag.group(0) else "Command aborted"
    if meta.get("timeout") is True:
        return "Command timed out"
    if meta.get("killed"):
        return "Command was killed"
    if sig := as_str(meta.get("signal")):
        return f"Command terminated by {sig}"
    if (code := exit_code(meta)) is not None and code != 0:
        return f"Command exited with code {code}"
    if meta.get("error") is True:
        return "Execution failed"
    return ""


def is_legacy_inclusive_output(version: str) -> bool | None:
    """Whether this OpenCode version counted reasoning tokens inside ``output``."""
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return None
    return tuple(int(x) for x in match.groups()) < (1, 3, 16)


def extract_opencode_metrics(
    tokens: Mapping[str, Any] | None,
    *,
    cost: Any = None,
    duration: float | None = None,
    ttft: float | None = None,
    retry_count: int | None = None,
    legacy_inclusive_output: bool | None = None,
) -> dict[str, Any] | None:
    """Convert OpenCode token buckets into inclusive ATIF ``StepMetrics``.

    Current OpenCode stores disjoint ``input``, ``output``, ``reasoning`` and cache buckets, so
    cache is added to input and reasoning to output. OpenCode before 1.3.16 left reasoning
    inside ``output``. ``legacy_inclusive_output`` selects that behavior; when unknown, a V1
    ``total`` equal to input + output + cache identifies it. Any other ``total`` is treated as
    the current disjoint layout.
    """
    metrics: dict[str, Any] = {}
    tok = as_mapping(tokens)
    cache = as_mapping(tok.get("cache"))
    inp, out, reas = (
        nn_int(tok.get("input")),
        nn_int(tok.get("output")),
        nn_int(tok.get("reasoning")),
    )
    cr, cw = nn_int(cache.get("read")), nn_int(cache.get("write"))
    if any(v is not None for v in (inp, out, reas, cr, cw)):
        inclusive = legacy_inclusive_output
        if inclusive is None:
            total = nn_int(tok.get("total"))
            inclusive = total is not None and total == (inp or 0) + (out or 0) + (cr or 0) + (
                cw or 0
            )
        metrics.update(
            normalize_token_metrics(
                inp,
                out,
                cache_read=cr or None,
                cache_write=cw or None,
                reasoning=reas or None,
                additive_cache=True,
                additive_reasoning=not inclusive,
            )
        )
    if (parsed_cost := parse_non_negative_float(cost)) is not None:
        metrics["cost_usd"], metrics["cost_source"] = parsed_cost, "reported"
    if duration is not None:
        metrics["duration_ms"] = round(duration, 3)
    if ttft is not None:
        metrics["time_to_first_token_ms"] = round(ttft, 3)
    if retry_count:
        metrics["retry_count"] = retry_count
    return metrics or None


def normalize_error_info(raw_error: Any) -> dict[str, Any] | None:
    """Convert a V2 ``SessionError``, a V1 named error, or a string into ``ErrorInfo``."""
    if isinstance(raw_error, Mapping):
        code = as_str(raw_error.get("type")) or as_str(raw_error.get("name"))
        msg = as_str(raw_error.get("message")) or as_str(
            as_mapping(raw_error.get("data")).get("message")
        )
        out = {k: v for k, v in (("code", code), ("message", msg or code)) if v}
        return out or None
    return {"message": text} if (text := as_str(raw_error)) else None


def error_stop_reason(info: Mapping[str, Any] | None) -> str:
    """Map an ``ErrorInfo`` produced by :func:`normalize_error_info` to a ``StopReason``."""
    data = as_mapping(info)
    code = str(data.get("code") or "")
    if code in _ERROR_STOP_REASONS:
        return _ERROR_STOP_REASONS[code]
    if code in _OVERFLOW_CODES and _OVERFLOW_RE.search(str(data.get("message") or "")):
        return "context_limit"
    return "errored"


def normalize_stop_reason(
    finish: Any, error: Mapping[str, Any] | None = None, *, has_tools: bool = False
) -> str | None:
    """Map an OpenCode finish reason and optional error to an ATIF ``StopReason``."""
    mapped = _STOP_REASONS.get(as_str(finish))
    if error is not None:
        return mapped if mapped == "refused" else error_stop_reason(error)
    return mapped or ("tools" if has_tools else None)


def outcome_status(outcome: Any) -> str | None:
    """Map a V2 session outcome to an ATIF trajectory status."""
    return _OUTCOMES.get(as_str(outcome))


def status_for_error(info: Mapping[str, Any] | None) -> str:
    """Map an ``ErrorInfo`` to a terminal ATIF trajectory status."""
    reason = error_stop_reason(info)
    return reason if reason in ("cancelled", "context_limit") else "failed"


def tool_approval(info: Mapping[str, Any], decision_time: str = "") -> dict[str, Any] | None:
    """Build ``ApprovalInfo`` when a tool error is an OpenCode permission rejection."""
    code, msg = str(info.get("code") or ""), str(info.get("message") or "")
    if code not in _REJECTION_CODES:
        return None
    # A tool failure may prefix the original message with a note.
    tail = msg.rsplit("\n\n", 1)[-1] if code == "permission.rejected" else msg
    if _POLICY_DENIAL_RE.match(tail):
        authority = "policy"
    elif code == "permission.rejected" or tail.startswith(_USER_DENIAL_PREFIXES):
        authority = "user"
    else:
        return None
    approval: dict[str, Any] = {"decision": "rejected", "authority": authority, "reason": msg}
    if decision_time:
        approval["decision_time"] = decision_time
    return approval


def file_part(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert a V1 ``FilePart``, V2 prompt attachment, or V2 tool file into ATIF."""
    mime = as_str(item.get("mime")) or "application/octet-stream"
    src: dict[str, Any] = {"media_type": mime}
    data = as_str(item.get("data"))
    uri = as_str(item.get("url")) or as_str(item.get("uri"))
    if data:
        src["uri"] = f"data:{mime};base64,{data}"
    elif ref := MEDIA_REF_RE.match(uri):
        src["digest"] = f"urn:sha256:{ref.group(1)}"
    elif uri:
        src["uri"] = uri
    else:
        return None
    if name := as_str(item.get("filename")) or as_str(item.get("name")):
        src["filename"] = name
    head = mime.lower().split("/", 1)[0]
    return {"type": head if head in ("image", "audio", "video") else "document", "source": src}


def tool_output(state: Mapping[str, Any], *, enveloped: bool = False) -> list[dict[str, Any]]:
    """Extract ``Action.output`` content parts from a V1, V2, or run-json tool state.

    V2 ``run --format json`` wraps the structured result in ``state.metadata.content``.
    """
    outer = as_mapping(state.get("metadata"))
    content = as_seq(outer.get("content") if enveloped else state.get("content"))
    parts: list[dict[str, Any]] = []
    for item in content:
        entry = as_mapping(item)
        if entry.get("type") == "text" and isinstance(entry.get("text"), str):
            append_text(parts, entry["text"])
        elif entry.get("type") == "file" and (conv := file_part(entry)):
            parts.append(conv)
    if not content:
        out = state.get("output")
        if not out and not enveloped and state.get("status") == "error":
            out = outer.get("output")
        if isinstance(out, str):
            append_text(parts, out)
    for att in as_seq(state.get("attachments")):
        if conv := file_part(as_mapping(att)):
            parts.append(conv)
    return parts


def model_tuple(raw: Any) -> tuple[str, str, str]:
    """Return ``(model_id, provider_id, variant)`` from a V1 or V2 model reference."""
    model = as_mapping(raw)
    variant = as_str(model.get("variant"))
    return (
        as_str(model.get("id")) or as_str(model.get("modelID")),
        as_str(model.get("providerID")),
        "" if variant == "default" else variant,
    )


def model_meta(model: tuple[str, str, str]) -> dict[str, Any]:
    """Build ``ModelMetadata`` for a model tuple."""
    mid, pid, variant = model
    meta: dict[str, Any] = {"name": mid}
    if pid:
        meta["provider"] = pid
    if variant:
        meta["parameters"] = {"variant": variant}
    return meta


def build_environment(cwd: str, vcs: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Build an ``EnvironmentDefinition`` from a working directory and VCS info."""
    env: dict[str, Any] = {"cwd": cwd} if cwd else {}
    if vcs and (system := as_str(vcs.get("system")).lower()):
        vcs_info = {"system": system}
        if root := as_str(vcs.get("root_dir")):
            vcs_info["root_dir"] = root
        env["vcs"] = vcs_info
    return env or None


# Detection. Claude Code, Codex, and Cursor keep ``looks_like_*`` in ``norm.py``.
RUN_JSON_PART_TYPES = {
    "step_start": "step-start",
    "step_finish": "step-finish",
    "tool_use": "tool",
    "text": "text",
    "reasoning": "reasoning",
}
RUN_JSON_EVENT_TYPES = frozenset({*RUN_JSON_PART_TYPES, "error", "retry", "background_wait"})
_EXPORT_START_RE = re.compile(r'^(?:\[\s*)?\{\s*"info"\s*:\s*(?=\{)')
_JSON_LITERALS = ("true", "false", "null")
_JSON_NUMBER_PREFIX = re.compile(r"-?(?:0|[1-9]\d*)?(?:\.\d*)?(?:[eE][+-]?\d*)?")
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")


# One decoder for every OpenCode input; non-finite numbers become null.
_DECODER = json.JSONDecoder(
    parse_float=lambda s: v if math.isfinite(v := float(s)) else None,
    parse_constant=lambda _: None,
)


def load_json(text: str) -> Any:
    """Decode JSON text, returning ``None`` when it is malformed."""
    try:
        return _DECODER.decode(text)
    except (ValueError, RecursionError):
        return None


def load_json_dict(text: str) -> dict[str, Any] | None:
    """Decode JSON text into an object, or ``None`` when it is not a dict."""
    return val if isinstance(val := load_json(text), dict) else None


def json_object(raw: Any) -> dict[str, Any]:
    """Decode a JSON object string, returning ``{}`` when it is missing or invalid."""
    return (load_json_dict(raw) or {}) if isinstance(raw, str) else {}


def vcs_from_project(project: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return ``{system, root_dir}`` from an OpenCode project record."""
    if project and (system := as_str(project.get("vcs"))):
        return {"system": system, "root_dir": as_str(project.get("worktree"))}
    return None


def root_session_id(session_id: str, parent_of: Callable[[str], str]) -> str:
    """Walk ``parent_of`` to the root session, stopping on a cycle."""
    seen = {session_id}
    current = session_id
    while parent := parent_of(current):
        if parent in seen:
            return current
        seen.add(parent)
        current = parent
    return current


def decode_opencode_text(raw: str | bytes | bytearray) -> str:
    """Decode bytes and strip a leading BOM and surrounding whitespace."""
    text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
    return text.strip().lstrip("\ufeff").strip()


def is_opencode_export(obj: Any) -> bool:
    """Return ``True`` for an OpenCode ``{info, messages}`` session export."""
    if not isinstance(obj, Mapping) or "schema_version" in obj:
        return False
    info, messages = obj.get("info"), obj.get("messages")
    if not isinstance(info, Mapping) or not isinstance(messages, list):
        return False
    time_obj = info.get("time")
    has_time = isinstance(time_obj, Mapping) and parse_iso_time(time_obj.get("created"))
    if str(info.get("id") or "").startswith("ses_") and (
        not messages
        or (has_time and any(k in info for k in ("projectID", "directory", "location")))
    ):
        return True
    for msg in messages[:8]:
        if not isinstance(msg, Mapping):
            continue
        v1, v2_time = msg.get("info"), msg.get("time")
        if isinstance(v1, Mapping) and isinstance(msg.get("parts"), list):
            if v1.get("role") in ("user", "assistant") and (
                "sessionID" in v1 or str(v1.get("id") or "").startswith("msg_")
            ):
                return True
        elif (
            isinstance(msg.get("type"), str)
            and isinstance(v2_time, Mapping)
            and "created" in v2_time
            and str(msg.get("id") or "").startswith("msg_")
        ):
            return True
    return False


def is_opencode_session_info(obj: Any) -> bool:
    """Return ``True`` for a pre-1.2 ``storage/session`` JSON object."""
    if not isinstance(obj, Mapping) or "schema_version" in obj or "messages" in obj:
        return False
    time_obj = obj.get("time")
    return (
        str(obj.get("id") or "").startswith("ses_")
        and bool(as_str(obj.get("projectID")))
        and isinstance(obj.get("directory"), str)
        and isinstance(obj.get("version"), str)
        and isinstance(time_obj, Mapping)
        and parse_iso_time(time_obj.get("created")) is not None
    )


def is_run_json(obj: Any) -> bool:
    """Return ``True`` for a known ``run --format json`` event."""
    if not isinstance(obj, Mapping):
        return False
    etype, sid, ts = obj.get("type"), obj.get("sessionID"), obj.get("timestamp")
    if not isinstance(etype, str) or etype not in RUN_JSON_EVENT_TYPES:
        return False
    if not isinstance(sid, str) or not sid.strip():
        return False
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
        return False
    if etype in RUN_JSON_PART_TYPES:
        part = obj.get("part")
        return (
            isinstance(part, Mapping)
            and part.get("type") == RUN_JSON_PART_TYPES[etype]
            and ("messageID" in part or "sessionID" in part)
        )
    if etype == "error":
        return isinstance(obj.get("error"), Mapping)
    if etype == "retry":
        return "messageID" in obj and "attempt" in obj
    return isinstance(obj.get("jobs"), list)


def is_future_run_json(obj: Mapping[str, Any]) -> bool:
    """Return ``True`` for a later ``ses_`` run event this adapter does not yet map."""
    etype, sid = obj.get("type"), obj.get("sessionID")
    return (
        isinstance(etype, str)
        and bool(etype)
        and isinstance(sid, str)
        and sid.startswith("ses_")
        and "timestamp" in obj
    )


def _is_truncated_export(text: str) -> bool:
    """Detect an export cut off by detection sampling by decoding only its ``info``."""
    if not (match := _EXPORT_START_RE.match(text)):
        return False
    try:
        first, first_end = _DECODER.raw_decode(text)
    except (ValueError, RecursionError):
        first, first_end = None, 0
    if first is not None and text[first_end:].strip():
        return False
    try:
        info, end = _DECODER.raw_decode(text, match.end())
    except (ValueError, RecursionError):
        return False
    return re.match(r'\s*,\s*"messages"\s*:\s*\[', text[end : end + 64]) is not None and (
        is_opencode_export({"info": info, "messages": []}) and isinstance(info.get("time"), Mapping)
    )


def _cut_json_line(line: str) -> bool:
    """Return ``True`` if ``line`` is a JSON value cut off before it closed."""
    text = line.strip()
    if not text.startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        rest = text[exc.pos :]
        return (
            exc.msg.startswith("Unterminated")
            or not rest
            or any(lit.startswith(rest) for lit in _JSON_LITERALS)
            or bool(_JSON_NUMBER_PREFIX.fullmatch(rest) and not _JSON_NUMBER.fullmatch(rest))
        )
    except (ValueError, RecursionError):
        return False
    return False


def _looks_like_opencode_jsonl(
    lines: Sequence[str], first_obj: dict[str, Any], *, complete_last: bool
) -> bool:
    matched = False
    last = len(lines) - 1
    for idx, line in enumerate(lines):
        stripped = line.strip()
        obj = first_obj if idx == 0 else load_json(stripped)
        if obj is None:
            return matched and idx == last and not complete_last and _cut_json_line(stripped)
        if not isinstance(obj, dict):
            return False
        if is_opencode_export(obj) or is_run_json(obj) or is_opencode_session_info(obj):
            matched = True
        elif not is_future_run_json(obj):
            return False
    return matched


def looks_like_opencode(raw: str | bytes | bytearray, *, filename: str | None = None) -> bool:
    """Return ``True`` if ``raw`` is an OpenCode export, run log, or session JSON."""
    if filename and filename.replace("\\", "/").rsplit("/", 1)[-1].lower().endswith(
        (".db", ".sqlite", ".sqlite3", ".atif.jsonl", ".atif-e.jsonl")
    ):
        return False
    text = decode_opencode_text(raw)
    if not text.startswith(("{", "[")):
        return False
    lines = [ln for ln in text.split("\n") if ln.strip()]
    first_obj = load_json(lines[0].strip()) if len(lines) > 1 else None
    if isinstance(first_obj, dict):
        return _looks_like_opencode_jsonl(
            lines,
            first_obj,
            complete_last=(
                raw.endswith(("\n", "\r")) if isinstance(raw, str) else raw.endswith((b"\n", b"\r"))
            ),
        )
    whole = load_json(text) if text.endswith(("}", "]")) else None
    if isinstance(whole, dict):
        return is_opencode_export(whole) or is_run_json(whole) or is_opencode_session_info(whole)
    if isinstance(whole, list):
        return bool(whole) and all(is_opencode_export(x) for x in whole)
    return _is_truncated_export(text)

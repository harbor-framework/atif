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

"""Minimal stdlib helpers shared by pure-Python harness adapters."""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, cast

UUID_FULL_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
UUID_SEARCH_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

_EPOCH_UTC = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
EPOCH_ISO = "1970-01-01T00:00:00Z"
_INT64_MAX = (1 << 63) - 1
_UINT64_MAX = (1 << 64) - 1
_NS_THRESHOLD = 100_000_000_000_000_000
_US_THRESHOLD = 100_000_000_000_000
_MS_THRESHOLD = 100_000_000_000
_MAX_EPOCH_DIGITS = 20
_FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")

_SCRATCH_ABS_PREFIX_RE = re.compile(r"^/(?:var/|private/)?tmp(?:/|$)")
_WORKSPACE_ROOT_RE = re.compile(
    r"(^/workspace(/|$)|^/app(/|$)|^/src(/|$)|"
    r"^/project(/|$)|^/repo(/|$)|^/opt/app(/|$)|"
    r"/work/|/repos/|/projects/|/workspace/)"
)
_SCOPE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|/)(\.memory|agent_memory|long_term_memory|memory)(/|$)"), "memory"),
    (re.compile(r"(^|/)(\.session|\.claude|\.codex|session|sessions)(/|$)"), "session"),
    (_SCRATCH_ABS_PREFIX_RE, "scratch"),
    (re.compile(r"/(scratch|tmp|temp)(/|$)"), "scratch"),
    (re.compile(r"/(artifacts|deliverables|outputs)(/|$)"), "artifact"),
)
_APPLY_PATCH_HEADER_RE = re.compile(r"^\*\*\*\s+(Add|Update|Delete)\s+File:\s+(.+)$")
_APPLY_PATCH_MOVE_RE = re.compile(r"^\*\*\*\s+Move to:\s+(.+)$")

CANONICAL_SEMANTIC_KEYS: tuple[str, ...] = (
    "multi",
    "subagent",
    "message_send",
    "message_read",
    "elicitation",
    "timer",
    "synthetic_context",
    "task_status",
    "task_list",
    "task_stop",
    "shell_command",
    "shell_send_input",
    "script_exec",
    "file_read",
    "file_write",
    "file_search",
    "file_list",
    "file_move",
    "file_delete",
    "search",
    "web_fetch",
    "skill_activate",
    "skill_reference",
    "skill_script",
    "generate_media",
    "extension",
    "resource_discovery",
)


def extract_last_uuid(text: str) -> str | None:
    """Extract the last UUID substring from ``text``, if any."""
    if not text:
        return None
    matches = UUID_SEARCH_RE.findall(text)
    return matches[-1] if matches else None


def sha256_urn_for_bytes(data: bytes) -> str:
    """Compute the canonical ``urn:sha256:<64-hex>`` digest URN for ``data``."""
    return f"urn:sha256:{hashlib.sha256(data).hexdigest()}"


def fallback_id(prefix: str, raw: Any) -> str:
    """Compute a deterministic fallback ID from the leading bytes of ``raw``."""
    clean_pfx = prefix.rstrip("-") or "traj"
    if isinstance(raw, bytes):
        raw_bytes = raw[:4096]
    elif isinstance(raw, str):
        raw_bytes = raw.encode("utf-8", errors="replace")[:4096]
    elif isinstance(raw, (dict, list)):
        raw_bytes = json.dumps(raw, sort_keys=True, default=str).encode("utf-8")[:4096]
    else:
        raw_bytes = str(raw).encode("utf-8", errors="replace")[:4096]
    digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
    return f"{clean_pfx}-{digest}"


def parse_json_safe(val: Any) -> Any:
    """Parse a JSON string when possible, otherwise return ``val`` unchanged."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if not s:
        return val
    try:
        return json.loads(s)
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
        return val


def safe_optional_int(val: Any) -> int | None:
    """Coerce ``val`` to int or return None when absent/invalid (rejects ``bool``)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        try:
            return int(val)
        except (ValueError, OverflowError):
            return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            try:
                f = float(s)
                return int(f) if math.isfinite(f) else None
            except (ValueError, OverflowError):
                return None
    return None


def safe_int(val: Any, default: int = 0) -> int:
    """Coerce ``val`` to int, returning ``default`` on invalid or boolean values."""
    parsed = safe_optional_int(val)
    return default if parsed is None else parsed


def safe_float(val: Any, default: float = 0.0) -> float:
    """Safely coerce ``val`` to a finite float, returning ``default`` on failure."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return default
        return f if math.isfinite(f) else default
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return default
        try:
            f = float(s)
            return f if math.isfinite(f) else default
        except (ValueError, OverflowError):
            return default
    return default


def first_present(mapping: Any, *keys: str) -> Any:
    """Return the first non-None value across ``keys`` in ``mapping``."""
    if not isinstance(mapping, Mapping):
        return None
    map_typed = cast(Mapping[str, Any], mapping)
    for key in keys:
        val = map_typed.get(key)
        if val is not None:
            return val
    return None


def parse_json_or_jsonl(
    raw: str | bytes | Mapping[str, Any] | Sequence[Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str]:
    """Parse raw text, bytes, dict, or list into ``(doc, lines, content_hash)``."""
    raw_any: Any = raw
    if isinstance(raw_any, Mapping):
        doc = dict(cast(Mapping[str, Any], raw_any))
        raw_b = json.dumps(doc, sort_keys=True, default=str).encode("utf-8")
        return doc, [], hashlib.sha256(raw_b).hexdigest()[:12]
    if isinstance(raw_any, Sequence) and not isinstance(raw_any, (str, bytes, bytearray)):
        seq_items = cast(Sequence[Any], raw_any)
        lines = [dict(cast(Mapping[str, Any], x)) for x in seq_items if isinstance(x, Mapping)]
        raw_b = json.dumps(lines[:5], sort_keys=True, default=str).encode("utf-8")
        return None, lines, hashlib.sha256(raw_b).hexdigest()[:12]
    if isinstance(raw_any, (bytes, bytearray)):
        raw_b = bytes(raw_any)
        c_hash = hashlib.sha256(raw_b[:4096]).hexdigest()[:12]
        text = raw_b.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    elif isinstance(raw_any, str):
        c_hash = hashlib.sha256(raw_any.encode("utf-8", errors="replace")[:4096]).hexdigest()[:12]
        text = raw_any.lstrip("\ufeff").strip()
    else:
        return None, [], ""

    if not text:
        return None, [], c_hash
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return dict(cast(Mapping[str, Any], parsed)), [], c_hash
        except (json.JSONDecodeError, RecursionError):
            pass
    if text.startswith("[") and text.endswith("]"):
        try:
            parsed_arr = json.loads(text)
            if isinstance(parsed_arr, list):
                arr_items = cast(list[Any], parsed_arr)
                return (
                    None,
                    [dict(cast(Mapping[str, Any], x)) for x in arr_items if isinstance(x, Mapping)],
                    c_hash,
                )
        except (json.JSONDecodeError, RecursionError):
            pass

    parsed_lines: list[dict[str, Any]] = []
    # Split on ``\n`` only. ``str.splitlines()`` also breaks on U+2028 inside JSON strings.
    for ln in text.split("\n"):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                parsed_lines.append(dict(cast(Mapping[str, Any], obj)))
        except (json.JSONDecodeError, RecursionError):
            continue
    return None, parsed_lines, c_hash


def _ns_to_utc_datetime(ns: int) -> dt.datetime | None:
    if ns < 0 or ns > _UINT64_MAX:
        return None
    clamped = min(ns, _INT64_MAX)
    sec, rem = divmod(clamped, 1_000_000_000)
    return _EPOCH_UTC + dt.timedelta(seconds=sec, microseconds=rem // 1_000)


def _from_epoch_seconds(sec: float) -> dt.datetime | None:
    try:
        return dt.datetime.fromtimestamp(sec, tz=dt.UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_epoch_scalar(val: float) -> dt.datetime | None:
    if isinstance(val, int) and not isinstance(val, bool):
        if val < 0 or val > _UINT64_MAX:
            return None
        if val >= _NS_THRESHOLD:
            return _ns_to_utc_datetime(val)
        if val >= _US_THRESHOLD:
            sec, us = divmod(val, 1_000_000)
            return _EPOCH_UTC + dt.timedelta(seconds=sec, microseconds=us)
        if val >= _MS_THRESHOLD:
            sec, ms = divmod(val, 1_000)
            return _EPOCH_UTC + dt.timedelta(seconds=sec, microseconds=ms * 1_000)
        return _from_epoch_seconds(val)
    if not math.isfinite(val) or val < 0:
        return None
    if val >= float(_NS_THRESHOLD):
        return _ns_to_utc_datetime(int(val)) if val <= float(_UINT64_MAX) else None
    if val >= float(_US_THRESHOLD):
        sec, us = divmod(int(val), 1_000_000)
        return _EPOCH_UTC + dt.timedelta(seconds=sec, microseconds=us)
    sec_f = val / 1_000.0 if val >= float(_MS_THRESHOLD) else val
    return _from_epoch_seconds(sec_f)


def _normalize_iso_input(raw: str) -> str:
    norm = raw.strip()
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    return _FRAC_SECONDS_RE.sub(r"\1", norm, count=1)


def parse_iso_time(val: Any) -> dt.datetime | None:
    """Parse an ISO-8601 string, epoch scalar, or datetime into a UTC datetime."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, dt.datetime):
        return val.astimezone(dt.UTC) if val.tzinfo is not None else val.replace(tzinfo=dt.UTC)
    if isinstance(val, (int, float)):
        return _parse_epoch_scalar(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.isascii() and s.isdigit():
            return _parse_epoch_scalar(int(s)) if len(s) <= _MAX_EPOCH_DIGITS else None
        try:
            parsed = dt.datetime.fromisoformat(_normalize_iso_input(s))
        except ValueError:
            return None
        return (
            parsed.astimezone(dt.UTC)
            if parsed.tzinfo is not None
            else parsed.replace(tzinfo=dt.UTC)
        )
    return None


def format_iso(val: dt.datetime | None) -> str:
    """Format a UTC datetime as RFC 3339 ``Z`` notation."""
    if val is None:
        return ""
    utc_dt = val.astimezone(dt.UTC) if val.tzinfo is not None else val.replace(tzinfo=dt.UTC)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if utc_dt.microsecond % 1000 == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_now_iso() -> str:
    """Return the current UTC timestamp in RFC 3339 ``Z`` notation."""
    return format_iso(dt.datetime.now(dt.UTC))


def utc_now_rfc3339() -> str:
    """Return the current UTC timestamp formatted in RFC 3339 ``Z`` notation."""
    return utc_now_iso()


def ns_to_rfc3339(ns: int, fallback_raw: Any = None, *, fallback: str = EPOCH_ISO) -> str:
    """Convert Unix epoch nanoseconds (or ``fallback_raw``) into an RFC 3339 UTC string.

    Falls back deterministically to ``fallback`` (default :data:`EPOCH_ISO`) instead of
    wall-clock time when neither ``ns`` nor ``fallback_raw`` carries a valid timestamp.
    """
    if not isinstance(ns, bool) and ns > 0:
        parsed = _ns_to_utc_datetime(int(ns))
        if parsed is not None:
            return format_iso(parsed)
    if isinstance(fallback_raw, str) and fallback_raw.strip():
        return normalize_timestamp(fallback_raw, fallback=fallback)
    return fallback


def normalize_timestamp(val: Any, fallback: str = "") -> str:
    """Normalize an arbitrary timestamp value into an RFC 3339 UTC string."""
    parsed = parse_iso_time(val)
    return format_iso(parsed) if parsed is not None else fallback


def compute_unified_diff(
    path: str,
    old_text: str,
    new_text: str,
    *,
    strip_leading_slash: bool = False,
    lineterm: str = "\n",
) -> str:
    """Compute a compact unified diff for edit-style file writes."""
    if old_text == new_text:
        return ""
    keepends = lineterm == "\n"
    old_lines = old_text.splitlines(keepends=keepends)
    new_lines = new_text.splitlines(keepends=keepends)
    norm_path = path.lstrip("/") if strip_leading_slash else path
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{norm_path}" if norm_path else "a/file",
            tofile=f"b/{norm_path}" if norm_path else "b/file",
            lineterm=lineterm,
        )
    )
    if not diff_lines:
        return ""
    if keepends:
        return "".join(
            line if line.endswith(("\n", "\r")) else f"{line}\n\\ No newline at end of file\n"
            for line in diff_lines
        )
    return "\n".join(diff_lines)


def classify_file_scope(path: str | None, args: Mapping[str, Any] | None = None) -> str:
    """Infer logical ``FileScope`` (workspace, memory, scratch, artifact, session, computer)."""
    if args and args.get("ArtifactMetadata"):
        return "artifact"
    p = (path or "").strip().replace("\\", "/").lower()
    if not p:
        return "workspace"
    if os.path.basename(p) in ("claude.md", "memory.md", "agents.md"):
        return "memory"
    if p.endswith(".url.json") or ("/brain/" in p and p.endswith(".md")):
        return "artifact"
    for pat, scope in _SCOPE_RULES:
        if pat.search(p):
            return scope
    is_abs = p.startswith(("/", "~")) or bool(re.search(r"^[a-z]:/", p))
    if not is_abs or _WORKSPACE_ROOT_RE.search(p):
        return "workspace"
    return "computer"


def unwrap_cursor_tool_call(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Unwrap Cursor CLI ``{ '<kind>ToolCall': { 'args': {...} } }`` envelopes if present."""
    if len(args) == 1:
        only_key, only_val = next(iter(args.items()))
        if only_key.endswith("ToolCall") and isinstance(only_val, dict):
            inner_args = only_val.get("args")
            if isinstance(inner_args, dict):
                return only_key, inner_args
    if "args" in args and isinstance(args["args"], dict) and name.endswith("ToolCall"):
        return name, args["args"]
    return name, args


def _count_diff_lines(diff_body: str | None) -> tuple[int | None, int | None]:
    if not diff_body:
        return None, None
    lines = diff_body.splitlines()
    has_unified_header = (
        len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ ")
    )
    in_hunk = not has_unified_header
    added = 0
    deleted = 0
    for line in lines:
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk and line.startswith(("--- ", "+++ ")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted


def _flush_patch_entry(
    entries: list[dict[str, Any]],
    current_op: str | None,
    current_path: str | None,
    move_dest: str | None,
    hunk_lines: list[str],
) -> None:
    if not current_op or not current_path:
        return
    scope = classify_file_scope(current_path)
    diff_body = "\n".join(hunk_lines).strip() or None
    if current_op == "Delete":
        entries.append(
            {"type": "file_delete", "file_delete": {"scope": scope, "path": current_path}}
        )
        return
    op_kind = "create" if current_op == "Add" else "edit"
    target_path = current_path
    if move_dest and move_dest != current_path:
        entries.append(
            {
                "type": "file_move",
                "file_move": {"scope": scope, "source": current_path, "destination": move_dest},
            }
        )
        if not diff_body:
            return
        target_path = move_dest
    fw: dict[str, Any] = {
        "scope": classify_file_scope(target_path),
        "path": target_path,
        "operation": op_kind,
    }
    if diff_body:
        fw["diff"] = diff_body
        added, deleted = _count_diff_lines(diff_body)
        if added is not None:
            fw["lines_added"] = added
        if deleted is not None:
            fw["lines_deleted"] = deleted
    entries.append({"type": "file_write", "file_write": fw})


def parse_codex_apply_patch(patch_text: str) -> dict[str, Any] | None:
    """Parse Codex ``apply_patch`` grammar into a canonical dict."""
    entries: list[dict[str, Any]] = []
    current_op: str | None = None
    current_path: str | None = None
    move_dest: str | None = None
    hunk_lines: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("*** Begin Patch"):
            continue
        if line.startswith("*** End Patch"):
            break
        if line.strip() == "*** End of File":
            continue
        hm = _APPLY_PATCH_HEADER_RE.match(line)
        if hm:
            _flush_patch_entry(entries, current_op, current_path, move_dest, hunk_lines)
            current_op, current_path = hm.group(1), hm.group(2).strip()
            move_dest = None
            hunk_lines = []
            continue
        mm = _APPLY_PATCH_MOVE_RE.match(line)
        if mm and current_path:
            move_dest = mm.group(1).strip()
            continue
        if current_path is not None:
            hunk_lines.append(line)
    _flush_patch_entry(entries, current_op, current_path, move_dest, hunk_lines)
    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    return {"type": "multi", "multi": {"actions": entries}}


def infer_canonical_type(canonical: dict[str, Any] | None) -> dict[str, Any] | None:
    """Populate the ``type`` discriminator on a ``CanonicalAction`` dict when absent."""
    if canonical is None:
        return None
    if canonical.get("type"):
        return canonical
    for key in CANONICAL_SEMANTIC_KEYS:
        if key in canonical and canonical[key] is not None:
            return {"type": key, **canonical}
    if "mcp" in canonical and canonical["mcp"] is not None:
        return {"type": "mcp_tool", **canonical}
    return canonical


__all__ = [
    "CANONICAL_SEMANTIC_KEYS",
    "EPOCH_ISO",
    "UUID_FULL_RE",
    "classify_file_scope",
    "compute_unified_diff",
    "extract_last_uuid",
    "fallback_id",
    "first_present",
    "format_iso",
    "infer_canonical_type",
    "normalize_timestamp",
    "ns_to_rfc3339",
    "parse_codex_apply_patch",
    "parse_iso_time",
    "parse_json_or_jsonl",
    "parse_json_safe",
    "safe_float",
    "safe_int",
    "safe_optional_int",
    "sha256_urn_for_bytes",
    "unwrap_cursor_tool_call",
    "utc_now_iso",
    "utc_now_rfc3339",
]

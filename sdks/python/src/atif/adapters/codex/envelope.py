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

"""Tool output envelope, token usage, message part, and tool call parsers for Codex logs."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import parse_json_safe, safe_int, safe_optional_int
from atif.adapters._common.normalize import (
    data_uri_mime,
    normalize_token_metrics,
    parse_optional_bool,
    parse_tool_args,
)

_CODEX_EXIT_PATTERNS = (
    re.compile(r"^Process exited with code\s+(-?\d+)\.?$", re.IGNORECASE),
    re.compile(r"^Exit code:\s*(-?\d+)\.?$", re.IGNORECASE),
)
_CODEX_HEADER_PREFIXES = (
    "chunk id:",
    "wall time:",
    "original token count:",
    "total output lines:",
)


def _match_exit_line(line: str) -> int | None:
    for pat in _CODEX_EXIT_PATTERNS:
        m = pat.fullmatch(line)
        if m:
            return safe_int(m.group(1))
    return None


def _match_codex_exit_code(text: str) -> int | None:
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty:
        return None
    for ln in non_empty:
        code = _match_exit_line(ln)
        if code is not None:
            return code
        if not ln.lower().startswith(_CODEX_HEADER_PREFIXES):
            break
    return _match_exit_line(non_empty[-1]) if len(non_empty) > 1 else None


def _is_codex_output_envelope(obj: Mapping[str, Any]) -> bool:
    if "output" not in obj:
        return False
    meta = obj.get("metadata")
    has_meta = isinstance(meta, Mapping) and ("exit_code" in meta or "duration_seconds" in meta)
    return has_meta or safe_optional_int(obj.get("exit_code")) is not None


def parse_codex_output_envelope(
    raw_output: Any,
) -> tuple[str, int | None, bool | None]:
    """Extracts `(output_text, exit_code, explicit_success)` from Codex tool outputs."""
    if isinstance(raw_output, Mapping):
        if not _is_codex_output_envelope(raw_output):
            return json.dumps(dict(raw_output)), None, None
        meta = raw_output.get("metadata")
        meta_dict = meta if isinstance(meta, Mapping) else {}
        exit_code = safe_optional_int(meta_dict.get("exit_code"))
        if exit_code is None:
            exit_code = safe_optional_int(raw_output.get("exit_code"))
        inner = raw_output["output"]
        out_str = inner if isinstance(inner, str) else json.dumps(inner)
        if exit_code is None and out_str:
            exit_code = _match_codex_exit_code(out_str)
        raw_ok = raw_output.get("success")
        explicit_ok = parse_optional_bool(raw_ok) if raw_ok is not None else None
        return out_str, exit_code, explicit_ok

    if isinstance(raw_output, str):
        s = raw_output.strip()
        if s.startswith("{") and s.endswith("}"):
            parsed = parse_json_safe(s)
            if isinstance(parsed, Mapping):
                return (
                    parse_codex_output_envelope(parsed)
                    if _is_codex_output_envelope(parsed)
                    else (raw_output, None, None)
                )
        return raw_output, _match_codex_exit_code(s), None

    return (str(raw_output) if raw_output is not None else ""), None, None


def parse_codex_token_usage(usage_dict: Mapping[str, Any]) -> dict[str, int]:
    """Maps Codex `last_token_usage` into ATIF v2.0 inclusive `StepMetrics`."""
    inp = max(0, safe_int(usage_dict.get("input_tokens")))
    cached = max(0, safe_int(usage_dict.get("cached_input_tokens")))
    out = max(0, safe_int(usage_dict.get("output_tokens")))
    reasoning = max(0, safe_int(usage_dict.get("reasoning_output_tokens")))
    return normalize_token_metrics(
        inp,
        out,
        cache_read=cached if ("cached_input_tokens" in usage_dict or cached > 0) else None,
        reasoning=reasoning if ("reasoning_output_tokens" in usage_dict or reasoning > 0) else None,
    )


def extract_codex_message_parts(content: Any, role: str) -> list[dict[str, Any]]:
    """Extracts ATIF `ContentPart` items from a Codex message payload."""
    parts: list[dict[str, Any]] = []
    if isinstance(content, str):
        if content:
            parts.append({"text": content})
        return parts
    if not isinstance(content, list):
        return parts
    for item in content:
        if isinstance(item, str):
            if item:
                parts.append({"text": item})
            continue
        if not isinstance(item, Mapping):
            continue
        itype = str(item.get("type") or "").lower()
        if itype in ("input_image", "image_url", "image"):
            url = item.get("image_url") or item.get("url")
            if isinstance(url, Mapping):
                url = url.get("url")
            if url:
                url_str = str(url)
                mtype = str(
                    item.get("media_type")
                    or item.get("mime_type")
                    or data_uri_mime(url_str, default="image/png")
                )
                parts.append({"source": {"media_type": mtype, "uri": url_str}})
            continue
        txt = item.get("text")
        if txt is None:
            txt = item.get("input_text") if role == "user" else item.get("output_text")
        if txt is None:
            txt = item.get("input_text") or item.get("output_text")
        if txt is not None and str(txt):
            parts.append({"text": str(txt)})
    return parts


def extract_tool_call_spec(rtype: str, data: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Extracts `(call_id, tool_name, arguments_dict)` from a Codex tool call."""
    cid = str(data.get("call_id") or data.get("id") or "").strip()
    if rtype in ("function_call", "custom_tool_call"):
        is_fn = rtype == "function_call"
        tname = str(data.get("name") or ("unknown_func" if is_fn else "custom_tool"))
        raw_val = data.get("arguments") if is_fn else data.get("input")
        fallback_key = "raw" if is_fn else "input"
        if raw_val is None:
            args: dict[str, Any] = {} if is_fn else {"input": None}
        elif isinstance(raw_val, str) and not raw_val.strip():
            args = {fallback_key: raw_val}
        else:
            args = parse_tool_args(
                raw_val, non_mapping_key="raw", non_str_key=fallback_key, keep_raw_str=True
            )
        return cid, tname, args

    act = data.get("action")
    tname = "local_shell" if rtype == "local_shell_call" else "web_search_call"
    return cid, tname, dict(act) if isinstance(act, Mapping) else {}


class CodexTrunkTracker:
    """Tracks active-trunk event chain and declared action IDs across Codex rollbacks."""

    def __init__(self) -> None:
        self._chain: list[str] = []
        self._decls_by_ev: dict[str, list[str]] = {}
        self._active_actions: set[str] = set()
        self._ever_declared: set[str] = set()

    def rewind_to(self, target: str | None) -> None:
        """Rewinds active-trunk tracking to `target`, or clears it when `target` is `None`."""
        if target is None:
            self._chain.clear()
            self._decls_by_ev.clear()
            self._active_actions.clear()
            return
        if target in self._chain:
            idx = self._chain.index(target)
            for removed_id in self._chain[idx + 1 :]:
                self._decls_by_ev.pop(removed_id, None)
            del self._chain[idx + 1 :]
            self._active_actions = {aid for aids in self._decls_by_ev.values() for aid in aids}

    @property
    def declared_actions(self) -> set[str]:
        """Action IDs ever declared across active or rolled-back turns."""
        return self._ever_declared

    def is_displaced_action_update(self, action: Mapping[str, Any]) -> bool:
        """Returns True when `action` updates an action whose declaration was rolled back."""
        aid = str(action.get("action_id") or "")
        if not aid or aid not in self._ever_declared or aid in self._active_actions:
            return False
        is_fresh_decl = (
            action.get("name") is not None
            and not action.get("output")
            and action.get("end_time") is None
            and action.get("error") is None
            and action.get("errored") is None
            and action.get("approval") is None
        )
        return not is_fresh_decl

    def record(
        self,
        ev_id: str,
        *,
        step: Mapping[str, Any] | None,
        action: Mapping[str, Any] | None,
    ) -> None:
        """Records an active-trunk exec event and any action IDs it declares."""
        self._chain.append(ev_id)
        decls: list[str] = []
        if step is not None:
            decls.extend(
                str(a["action_id"])
                for a in (step.get("actions") or ())
                if isinstance(a, Mapping) and a.get("action_id")
            )
        if action is not None:
            aid = str(action.get("action_id") or "")
            if aid and aid not in self._active_actions:
                decls.append(aid)
        if decls:
            self._decls_by_ev[ev_id] = decls
            self._active_actions.update(decls)
            self._ever_declared.update(decls)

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

"""Companion `conversations/<tid>.db` SQLite and protobuf decoding for Antigravity."""

from __future__ import annotations

import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path
from typing import Any

from atif.adapters._common.normalize import is_ascii_digits

from ._proto_wire import decode_proto_fields, is_dir_no_symlink, read_varint, regular_file_stat
from .events import build_step_call_index, has_companion_call_metadata

__all_reexports__ = (build_step_call_index, has_companion_call_metadata)

# Companion `conversations/<tid>.db` limits (the file is untrusted input).
COMPANION_DB_MAX_ROWS = 100_000
COMPANION_DB_MAX_VALUE_BYTES = 1024 * 1024
COMPANION_DB_TIME_BUDGET_SEC = 2.0
COMPANION_DB_PROGRESS_INTERVAL = 10_000
_MAX_TOKEN_VARINT = (1 << 50) - 1
_SAFE_CID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TRUNCATION_REASONS: dict[int, str] = {
    1: "PROMPT_CACHE_TTL_EXPIRED",
    2: "MAX_TOKEN_LIMIT",
}


def _decode_step_indices(payload: bytes) -> list[int]:
    indices: list[int] = []
    pos = 0
    while pos < len(payload):
        val, pos = read_varint(payload, pos)
        indices.append(val)
    return indices


def _decode_kv_pair(payload: bytes) -> tuple[str, str]:
    key = ""
    val = ""
    for fnum, wtype, field_val in decode_proto_fields(payload):
        if wtype != 2 or not isinstance(field_val, bytes):
            continue
        txt = field_val.decode("utf-8", errors="ignore").strip()
        if fnum == 1:
            key = txt
        elif fnum == 2:
            val = txt
    return key, val


def _decode_token_usage(payload: bytes) -> tuple[dict[str, int], int]:
    counts: dict[int, int] = {}
    for fnum, wtype, field_val in decode_proto_fields(payload):
        if wtype == 0 and isinstance(field_val, int) and 0 <= field_val <= _MAX_TOKEN_VARINT:
            counts[fnum] = field_val
    raw_in = counts.get(2, 0)
    raw_out = counts.get(3, 0)
    c_write = counts.get(4, 0)
    c_read = counts.get(5, 0)
    thinking = counts.get(9, 0)
    resp_out = counts.get(10, 0)
    inp = raw_in + c_write + c_read
    total_out = raw_out or (resp_out + thinking)
    if not (inp or total_out or c_read or c_write or thinking):
        return {}, 0
    return (
        {
            "input_tokens": inp,
            "output_tokens": total_out,
            "cache_read_tokens": c_read,
            "cache_write_tokens": c_write,
            "reasoning_tokens": thinking,
        },
        raw_in,
    )


def _decode_context_window(payload: bytes) -> tuple[int | None, dict[str, int], dict[str, Any]]:
    checkpoint_index: int | None = None
    window: dict[str, int] = {}
    gen_meta_ctx: dict[str, Any] = {}
    for fnum, wtype, field_val in decode_proto_fields(payload):
        if fnum == 2 and wtype == 0 and isinstance(field_val, int) and 0 <= field_val < (1 << 31):
            checkpoint_index = field_val
        elif fnum == 10 and wtype == 2 and isinstance(field_val, bytes):
            for wf, ww, wv in decode_proto_fields(field_val):
                if ww != 0 or not isinstance(wv, int):
                    continue
                if wf == 1 and 0 < wv < (1 << 31):
                    gen_meta_ctx["estimated_tokens_used"] = wv
                elif wf == 2 and wv > 0:
                    gen_meta_ctx["truncation_reason"] = _TRUNCATION_REASONS.get(wv, str(wv))
                elif wf == 4 and 0 < wv < (1 << 31):
                    window["context_window_tokens"] = wv
                    gen_meta_ctx["max_context_tokens"] = wv
    return checkpoint_index, window, gen_meta_ctx


def _decode_chat_meta(
    payload: bytes,
) -> tuple[str, int | None, int | None, dict[str, int], int, dict[str, int], dict[str, Any]]:
    response_model = ""
    last_step_index: int | None = None
    checkpoint_index: int | None = None
    usage: dict[str, int] = {}
    uncached_in = 0
    context_window: dict[str, int] = {}
    gen_meta_ctx: dict[str, Any] = {}
    for sfnum, swtype, sval in decode_proto_fields(payload):
        if swtype != 2 or not isinstance(sval, bytes):
            continue
        if sfnum == 19:
            response_model = sval.decode("utf-8", errors="ignore").strip()
        elif sfnum == 20:
            key, val = _decode_kv_pair(sval)
            if key == "last_step_index" and is_ascii_digits(val):
                last_step_index = int(val)
        elif sfnum == 4:
            parsed_usage, parsed_raw_in = _decode_token_usage(sval)
            if parsed_usage:
                usage = parsed_usage
                uncached_in = parsed_raw_in
        elif sfnum == 9:
            parsed_ckpt, parsed_cw, parsed_gm = _decode_context_window(sval)
            if parsed_ckpt is not None:
                checkpoint_index = parsed_ckpt
            if parsed_cw:
                context_window.update(parsed_cw)
            if parsed_gm:
                gen_meta_ctx.update(parsed_gm)
    return (
        response_model,
        last_step_index,
        checkpoint_index,
        usage,
        uncached_in,
        context_window,
        gen_meta_ctx,
    )


def parse_companion_gen_metadata_blob(data: bytes) -> dict[str, Any] | None:
    """Decodes model_id, backend, step_indices, usage, and context window from gen_metadata."""
    if not data:
        return None
    step_indices: list[int] = []
    last_step_index: int | None = None
    checkpoint_index: int | None = None
    response_model = ""
    usage: dict[str, int] = {}
    uncached_in = 0
    context_window: dict[str, int] = {}
    gen_meta_ctx: dict[str, Any] = {}
    try:
        for fnum, wtype, val in decode_proto_fields(data):
            if wtype != 2 or not isinstance(val, bytes):
                continue
            if fnum == 2:
                step_indices.extend(_decode_step_indices(val))
            elif fnum == 1:
                m_mod, m_last, m_ckpt, m_use, m_unc, m_cw, m_gm = _decode_chat_meta(val)
                if m_mod:
                    response_model = m_mod
                if m_last is not None:
                    last_step_index = m_last
                if m_ckpt is not None:
                    checkpoint_index = m_ckpt
                if m_use:
                    usage, uncached_in = m_use, m_unc
                if m_cw:
                    context_window.update(m_cw)
                if m_gm:
                    gen_meta_ctx.update(m_gm)
    except ValueError:
        return None
    model_id, _, backend = response_model.partition("|")
    clean_model = model_id.strip()
    if not clean_model and not usage and not context_window:
        return None
    result: dict[str, Any] = {
        "model_id": clean_model,
        "step_indices": step_indices,
        "last_step_index": last_step_index,
    }
    if backend.strip():
        result["backend"] = backend.strip()
    if checkpoint_index is not None:
        result["checkpoint_index"] = checkpoint_index
    if usage:
        result["token_usage"] = usage
        if usage.get("cache_read_tokens") or usage.get("cache_write_tokens"):
            result["uncached_input_tokens"] = uncached_in
    if context_window:
        result["context_window"] = context_window
    if gen_meta_ctx:
        result["gen_metadata"] = gen_meta_ctx
    return result


def _resolve_companion_db_path(filename: str, tid: str) -> Path | None:
    if not filename or not tid or tid in (".", "..") or not _SAFE_CID_RE.fullmatch(tid):
        return None
    abs_parts = Path(os.path.abspath(filename)).parts
    if "brain" not in abs_parts:
        return None
    brain_idx = len(abs_parts) - 1 - abs_parts[::-1].index("brain")
    root = Path(*abs_parts[:brain_idx]) if brain_idx > 0 else Path(".")
    conv_dir = root / "conversations"
    if not is_dir_no_symlink(conv_dir):
        return None
    try:
        conv_real = conv_dir.resolve(strict=True)
    except OSError:
        return None
    for ext in (".db", ".vscdb"):
        cand = conv_dir / f"{tid}{ext}"
        if cand.is_symlink() or regular_file_stat(cand) is None:
            continue
        try:
            cand_real = cand.resolve(strict=True)
        except OSError:
            continue
        if cand_real.is_relative_to(conv_real):
            return cand_real
    return None


def load_companion_generator_calls(
    filename: str,
    tid: str,
    *,
    max_rows: int = COMPANION_DB_MAX_ROWS,
    max_value_bytes: int = COMPANION_DB_MAX_VALUE_BYTES,
    time_budget_sec: float = COMPANION_DB_TIME_BUDGET_SEC,
    progress_interval: int = COMPANION_DB_PROGRESS_INTERVAL,
) -> list[dict[str, Any]]:
    """Loads generator_calls from sibling `conversations/<tid>.db` ordered by `idx` / `rowid`.

    The database is untrusted: `tid` must match `^[A-Za-z0-9._-]+$`, the file
    must reside inside `conversations/` as a regular non-symlink file, it is
    opened read-only with `trusted_schema=OFF`, `gen_metadata` must be a real
    table, and queries are bounded by row, value-size, and wall-clock limits.
    """
    db_path = _resolve_companion_db_path(filename, tid)
    if db_path is None:
        return []
    calls: list[dict[str, Any]] = []
    quoted_db = urllib.parse.quote(str(db_path))
    try:
        conn = sqlite3.connect(f"file:{quoted_db}?mode=ro", uri=True, timeout=1.0)
        try:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max(1, max_value_bytes))
            conn.execute("PRAGMA trusted_schema = OFF")
            deadline = time.monotonic() + time_budget_sec
            conn.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0,
                max(1, progress_interval),
            )
            tbl = conn.execute(
                "SELECT type FROM sqlite_master WHERE name = 'gen_metadata'"
            ).fetchone()
            if not tbl or tbl[0] != "table":
                return []
            try:
                cur = conn.execute(
                    "SELECT data FROM gen_metadata"
                    " WHERE length(data) <= ? ORDER BY idx ASC LIMIT ?",
                    (max_value_bytes, max_rows),
                )
            except sqlite3.OperationalError:
                cur = conn.execute(
                    "SELECT data FROM gen_metadata"
                    " WHERE length(data) <= ? ORDER BY rowid ASC LIMIT ?",
                    (max_value_bytes, max_rows),
                )
            for (blob,) in cur:
                if isinstance(blob, (bytes, bytearray, memoryview)):
                    raw_blob = bytes(blob)
                    if len(raw_blob) <= max_value_bytes:
                        parsed = parse_companion_gen_metadata_blob(raw_blob)
                        if parsed:
                            calls.append(parsed)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return []
    return calls

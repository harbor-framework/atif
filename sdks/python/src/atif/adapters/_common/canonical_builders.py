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

"""Per-variant canonical action dict builders and dispatch table."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from atif.adapters._common._helpers import (
    classify_file_scope,
    compute_unified_diff,
    first_present,
    safe_optional_int,
)
from atif.adapters._common.canonical_rules import (
    ELICITATION_TOOLS,
    FILE_DELETE_TOOLS,
    FILE_LIST_TOOLS,
    FILE_MOVE_TOOLS,
    FILE_READ_TOOLS,
    FILE_SEARCH_TOOLS,
    FILE_WRITE_TOOLS,
    GENERATE_MEDIA_TOOLS,
    MESSAGE_READ_TOOLS,
    MESSAGE_SEND_TOOLS,
    TIMER_TOOLS,
    KeySpec,
)
from atif.adapters._common.normalize import parse_non_negative_float

_PATCH_FILE_RE = re.compile(r"\*\*\* (?:Update|Add|Delete) File:\s*(.+)")


def canon_shell(args: Mapping[str, Any], cwd: str, exit_code: int | None) -> dict[str, Any]:
    """Builds canonical `shell_command` payload."""
    cmd_raw = first_present(args, "command", "CommandLine", "cmd", "script")
    cmd_str = " ".join(str(x) for x in cmd_raw) if isinstance(cmd_raw, list) else str(cmd_raw or "")
    eff_cwd = str(first_present(args, "cwd", "workdir", "Cwd", "working_directory") or cwd or "")
    shell_obj: dict[str, Any] = {"command": cmd_str}
    if eff_cwd:
        shell_obj["cwd"] = eff_cwd
    if exit_code is not None:
        shell_obj["exit_code"] = exit_code
    if args.get("task_id"):
        shell_obj["task_id"] = str(args["task_id"])
    timeout_sec_raw = first_present(args, "timeout_sec", "timeout_seconds")
    if timeout_sec_raw is not None:
        parsed_sec = parse_non_negative_float(timeout_sec_raw)
        if parsed_sec is not None:
            shell_obj["timeout_sec"] = parsed_sec
    elif args.get("timeout_ms") is not None:
        parsed_ms = parse_non_negative_float(args.get("timeout_ms"))
        if parsed_ms is not None:
            shell_obj["timeout_sec"] = parsed_ms / 1000.0
    elif args.get("timeout") is not None:
        parsed_t = parse_non_negative_float(args.get("timeout"))
        if parsed_t is not None:
            shell_obj["timeout_sec"] = parsed_t / 1000.0 if parsed_t >= 1000.0 else parsed_t
    return shell_obj


def canon_shell_send_input(args: Mapping[str, Any]) -> dict[str, Any] | None:
    """Builds canonical `shell_send_input` payload, or None if `task_id` is empty."""
    task_id = str(first_present(args, "task_id", "TaskId", "session_id", "pid") or "").strip()
    if not task_id:
        return None
    return {
        "task_id": task_id,
        "input": str(first_present(args, "input", "Input", "chars", "data") or ""),
    }


def _canon_file_read(args: Mapping[str, Any]) -> dict[str, Any] | None:
    path = str(
        first_present(
            args,
            "file_path",
            "path",
            "AbsolutePath",
            "Path",
            "target_file",
            "relative_workspace_path",
            "relativeWorkspacePath",
            "file",
        )
        or ""
    ).strip()
    if not path:
        return None
    fr: dict[str, Any] = {"scope": classify_file_scope(path), "path": path}
    ls = safe_optional_int(first_present(args, "line_start", "StartLine", "offset"))
    le = safe_optional_int(first_present(args, "line_end", "EndLine"))
    if ls is not None and ls >= 1:
        fr["line_start"] = ls
    if le is not None and le >= 1:
        fr["line_end"] = le
    return fr


def _canon_file_write(args: Mapping[str, Any]) -> dict[str, Any] | None:
    path = str(
        first_present(
            args,
            "file_path",
            "TargetFile",
            "target_file",
            "path",
            "Path",
            "NotebookPath",
            "relative_workspace_path",
            "relativeWorkspacePath",
            "file",
        )
        or ""
    ).strip()
    fw: dict[str, Any] = {"scope": classify_file_scope(path), "path": path}
    diff_str = first_present(args, "diff", "patch", "raw", "input")
    if isinstance(diff_str, str) and ("@@" in diff_str or "*** Begin Patch" in diff_str):
        fw["diff"] = diff_str
        if not path:
            match = _PATCH_FILE_RE.search(diff_str)
            if match:
                fw["path"] = match.group(1).strip()
                fw["scope"] = classify_file_scope(fw["path"])
        return fw if fw["path"] else None
    if not path:
        return None
    if "old_string" in args and ("new_string" in args or "replacement" in args):
        diff_val = compute_unified_diff(
            path,
            str(args.get("old_string") or ""),
            str(args.get("new_string") or args.get("replacement") or ""),
        )
    elif "old_content" in args and "new_content" in args:
        diff_val = compute_unified_diff(
            path, str(args.get("old_content") or ""), str(args.get("new_content") or "")
        )
    elif "TargetContent" in args and "ReplacementContent" in args:
        diff_val = compute_unified_diff(
            path, str(args.get("TargetContent") or ""), str(args.get("ReplacementContent") or "")
        )
    else:
        diff_val = ""
    if diff_val:
        fw["diff"] = diff_val
    return fw


def _canon_file_search(args: Mapping[str, Any]) -> dict[str, Any]:
    query = str(first_present(args, "pattern", "Pattern", "query", "Query") or "")
    directory = str(
        first_present(args, "path", "directory", "targetDirectory", "SearchPath", "SearchDirectory")
        or "."
    )
    return {"scope": classify_file_scope(directory), "query": query, "directory": directory}


def _canon_file_list(args: Mapping[str, Any]) -> dict[str, Any]:
    directory = str(
        first_present(
            args,
            "DirectoryPath",
            "SearchDirectory",
            "targetDirectory",
            "dir_path",
            "directory",
            "path",
            "Path",
        )
        or "."
    )
    fl: dict[str, Any] = {"scope": classify_file_scope(directory), "directory": directory}
    pat = first_present(args, "pattern", "Pattern", "glob_pattern", "globPattern", "glob")
    if pat:
        fl["glob_pattern"] = str(pat)
    recurse = first_present(args, "recurse", "recursive")
    if isinstance(recurse, bool):
        fl["recurse"] = recurse
    return fl


def _canon_file_move(args: Mapping[str, Any]) -> dict[str, Any] | None:
    src = str(first_present(args, "source", "src", "from", "old_path", "path") or "").strip()
    dst = str(
        first_present(args, "destination", "dest", "dst", "to", "new_path", "target") or ""
    ).strip()
    if not src or not dst:
        return None
    return {"scope": classify_file_scope(dst or src), "source": src, "destination": dst}


def _canon_file_delete(args: Mapping[str, Any]) -> dict[str, Any] | None:
    path = str(first_present(args, "file_path", "path", "Path", "target") or "").strip()
    if not path:
        return None
    fd: dict[str, Any] = {"scope": classify_file_scope(path), "path": path}
    recurse = first_present(args, "recurse", "recursive")
    if isinstance(recurse, bool):
        fd["recurse"] = recurse
    return fd


def _canon_message_send(args: Mapping[str, Any]) -> dict[str, Any]:
    ms: dict[str, Any] = {}
    msg = first_present(args, "message", "Message", "content", "text", "body")
    if msg is not None:
        ms["message"] = str(msg)
    tid = first_present(args, "recipient", "Recipient", "trajectory_id", "to")
    if tid:
        ms["recipients"] = [{"trajectory_id": str(tid)}]
    if args.get("task_id"):
        ms["task_id"] = str(args["task_id"])
    ch = first_present(args, "channel_id", "channel")
    if ch:
        ms["channel_id"] = str(ch)
    th = first_present(args, "thread_id", "thread")
    if th:
        ms["thread_id"] = str(th)
    return ms


def _canon_message_read(args: Mapping[str, Any]) -> dict[str, Any]:
    mr: dict[str, Any] = {}
    if args.get("channel_id"):
        mr["channel_id"] = str(args["channel_id"])
    if args.get("thread_id"):
        mr["thread_id"] = str(args["thread_id"])
    if isinstance(args.get("wait"), bool):
        mr["wait"] = args["wait"]
    return mr


def _canon_elicitation(args: Mapping[str, Any]) -> dict[str, Any]:
    q = str(first_present(args, "question", "prompt") or "")
    if not q and isinstance(args.get("questions"), list) and args["questions"]:
        first_q = args["questions"][0]
        if isinstance(first_q, Mapping):
            q = str(first_q.get("question") or "")
    el: dict[str, Any] = {"question": q}
    if isinstance(args.get("options"), list):
        el["choices"] = [str(o) for o in args["options"]]
    return el


def _canon_timer(args: Mapping[str, Any]) -> dict[str, Any]:
    tm: dict[str, Any] = {}
    if args.get("Prompt") or args.get("prompt"):
        tm["prompt"] = str(args.get("Prompt") or args.get("prompt"))
    raw_dur = first_present(args, "DurationSeconds", "duration_sec")
    parsed_dur = parse_non_negative_float(raw_dur)
    if parsed_dur is not None:
        tm["duration_sec"] = parsed_dur
    if args.get("CronExpression") or args.get("cron_expression"):
        tm["cron_expression"] = str(first_present(args, "CronExpression", "cron_expression"))
    return tm


def canon_script_exec(args: Mapping[str, Any], exit_code: int | None = None) -> dict[str, Any]:
    """Builds canonical `script_exec` payload."""
    se: dict[str, Any] = {}
    lang = first_present(args, "language", "lang")
    if lang:
        se["language"] = str(lang).lower()
    src = first_present(args, "script", "code", "source")
    if src is not None:
        se["source"] = str(src)
    path = first_present(args, "path", "file_path")
    if path:
        se["path"] = str(path)
    if exit_code is not None:
        se["exit_code"] = exit_code
    return se


def _canon_generate_media(args: Mapping[str, Any], *, modality: str = "image") -> dict[str, Any]:
    return {
        "modality": str(first_present(args, "modality") or modality),
        "prompt": str(first_present(args, "prompt", "text", "description") or ""),
    }


def _make_generate_media_fn(modality: str) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def _build(args: Mapping[str, Any]) -> dict[str, Any]:
        return _canon_generate_media(args, modality=modality)

    return _build


COMPLEX_DISPATCH: dict[str, tuple[str, Callable[[Mapping[str, Any]], dict[str, Any] | None]]] = {
    **dict.fromkeys(FILE_READ_TOOLS, ("file_read", _canon_file_read)),
    **dict.fromkeys(FILE_WRITE_TOOLS, ("file_write", _canon_file_write)),
    **dict.fromkeys(FILE_SEARCH_TOOLS, ("file_search", _canon_file_search)),
    **dict.fromkeys(FILE_LIST_TOOLS, ("file_list", _canon_file_list)),
    **dict.fromkeys(FILE_MOVE_TOOLS, ("file_move", _canon_file_move)),
    **dict.fromkeys(FILE_DELETE_TOOLS, ("file_delete", _canon_file_delete)),
    **dict.fromkeys(MESSAGE_SEND_TOOLS, ("message_send", _canon_message_send)),
    **dict.fromkeys(MESSAGE_READ_TOOLS, ("message_read", _canon_message_read)),
    **dict.fromkeys(ELICITATION_TOOLS, ("elicitation", _canon_elicitation)),
    **dict.fromkeys(TIMER_TOOLS, ("timer", _canon_timer)),
    **{
        t: (
            "generate_media",
            _make_generate_media_fn(
                "audio"
                if ("audio" in t or "speech" in t)
                else ("video" if "video" in t else "image")
            ),
        )
        for t in GENERATE_MEDIA_TOOLS
    },
}


def eval_spec(
    specs: tuple[KeySpec, ...],
    args: Mapping[str, Any],
    *,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Evaluates a tuple of `(out_key, candidate_arg_keys, default)` specs."""
    res = {
        out_key: str(first_present(args, *arg_keys) or default) if arg_keys else default
        for out_key, arg_keys, default in specs
    }
    for req_key in required_keys:
        if not str(res.get(req_key) or "").strip():
            return None
    return res

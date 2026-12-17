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

"""Linear-time skill path/script extraction and skill/subagent canonicalizer."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present
from atif.adapters._common.canonical_rules import (
    FILE_READ_TOOLS,
    RESOURCE_DISCOVERY_TOOLS,
    SHELL_TOOLS,
    SKILL_ACTIVATE_TOOLS,
    SKILL_REFERENCE_TOOLS,
    SKILL_SCRIPT_TOOLS,
    SUBAGENT_TOOLS,
)
from atif.adapters._common.canonical_skill_helpers import (
    build_subagent_entry,
    canon_resource_discovery,
    clean_skill_slug,
    extract_otel_skill_slug,
    extract_prefixed_skill_tool,
    is_agent_tool_attr,
    is_plural_skill_discovery,
    is_valid_skill_folder,
    match_delegation_prefix,
    merge_subagent_args,
)
from atif.adapters._common.normalize import attr_first_present

_SKILL_ROOT_NAMES = frozenset({"skills", ".skills", "_skills", "agent_skills"})
_SKILL_REF_SUBDIRS = frozenset({"references", "examples", "resources"})
_WS_QUOTE_SPLIT_RE = re.compile(r"[\s\"']+")


def _is_skill_md_seg(seg: str) -> bool:
    return seg[:8].lower() == "skill.md" and (
        len(seg) == 8 or not (seg[8].isalnum() or seg[8] == "_")
    )


def extract_skill_ref_from_path(path: str) -> tuple[str, str] | None:
    """Linear-time extraction of `(skill_name, path)` for `SKILL.md` or skill subdir refs."""
    norm = (path or "").strip()
    if not norm:
        return None
    low = norm.lower()
    has_md = "skill.md" in low
    has_sub = "skills" in low and any(
        f"/{sub}/" in low or f"\\{sub}\\" in low for sub in _SKILL_REF_SUBDIRS
    )
    if not has_md and not has_sub:
        return None
    tokens = _WS_QUOTE_SPLIT_RE.split(norm.replace("\\", "/"))
    if has_md:
        for tok in tokens:
            if "skill.md" not in tok.lower():
                continue
            segs = tok.split("/")
            for i in range(1, len(segs)):
                if _is_skill_md_seg(segs[i]) and is_valid_skill_folder(segs[i - 1]):
                    return segs[i - 1], norm
    if has_sub:
        for tok in tokens:
            if "skills" not in tok.lower():
                continue
            segs = tok.split("/")
            root_idx = next(
                (idx for idx, s in enumerate(segs) if s.lower() in _SKILL_ROOT_NAMES),
                None,
            )
            if root_idx is None:
                continue
            for j in range(root_idx + 2, len(segs) - 1):
                if (
                    segs[j].lower() in _SKILL_REF_SUBDIRS
                    and is_valid_skill_folder(segs[j - 1])
                    and segs[j + 1]
                ):
                    return segs[j - 1], norm
    return None


def _match_script_token(tok: str) -> tuple[str, str] | None:
    cand = tok.split("=", 1)[1] if "=" in tok and "/scripts/" not in tok.split("=", 1)[0] else tok
    norm_tok = cand.replace("\\", "/")
    t_low = norm_tok.lower()
    if "skills" not in t_low or "/scripts/" not in t_low:
        return None
    segs = norm_tok.split("/")
    root_idx = next(
        (idx for idx, s in enumerate(segs) if s.lower() in _SKILL_ROOT_NAMES),
        None,
    )
    if root_idx is None:
        return None
    for j in range(root_idx + 2, len(segs) - 1):
        if segs[j].lower() == "scripts" and is_valid_skill_folder(segs[j - 1]) and segs[j + 1]:
            return segs[j - 1], segs[j + 1]
    return None


def extract_skill_script_from_cmd(
    cmd_str: str,
    *,
    cwd: str = "",
    exit_code: int | None = None,
) -> dict[str, Any] | None:
    """Linear-time extraction of a `skill_script` dict if `cmd_str` runs a skill script."""
    if not cmd_str:
        return None
    low = cmd_str.lower()
    if "skills" not in low or ("/scripts/" not in low and "\\scripts\\" not in low):
        return None
    try:
        tokens = shlex.split(cmd_str)
    except ValueError:
        tokens = cmd_str.split()
    for idx, tok in enumerate(tokens):
        matched = _match_script_token(tok)
        if matched is None:
            continue
        skill_name, script_name = matched
        ss: dict[str, Any] = {"skill_name": skill_name, "script_name": script_name}
        if idx + 1 < len(tokens):
            ss["arguments"] = tokens[idx + 1 :]
        if cwd:
            ss["cwd"] = cwd
        return ss
    return None


def _extract_read_path(tool_lower: str, args: Mapping[str, Any]) -> str:
    if tool_lower == "readtoolcall" and isinstance(args.get("readToolCall"), Mapping):
        inner = args["readToolCall"].get("args")
        if isinstance(inner, Mapping):
            args = inner
    return str(first_present(args, "file_path", "path", "AbsolutePath", "Path", "TargetFile") or "")


def _canon_skill_script_tool(
    args: Mapping[str, Any],
    cwd: str,
    exit_code: int | None,
    *,
    default_skill: str = "unknown",
) -> dict[str, Any]:
    raw_script = (
        str(
            first_present(args, "script_name", "script", "ScriptName", "path", "command") or "run"
        ).strip()
        or "run"
    )
    inferred = extract_skill_script_from_cmd(raw_script, cwd=cwd, exit_code=exit_code)
    sname = (
        str(
            first_present(args, "skill", "skill_name", "SkillName", "name")
            or (inferred["skill_name"] if inferred else "")
            or default_skill
            or "unknown"
        ).strip()
        or "unknown"
    )
    scr_name = (
        str(
            inferred["script_name"]
            if inferred and not args.get("script_name")
            else os.path.basename(raw_script) or raw_script
        ).strip()
        or "run"
    )
    ss_obj: dict[str, Any] = {"skill_name": sname, "script_name": scr_name}
    if args.get("skill_identifier"):
        ss_obj["skill_identifier"] = str(args["skill_identifier"])
    raw_sargs = args.get("arguments") or args.get("args")
    if isinstance(raw_sargs, list):
        ss_obj["arguments"] = [str(x) for x in raw_sargs]
    elif isinstance(raw_sargs, str) and raw_sargs.strip():
        ss_obj["arguments"] = raw_sargs.strip().split()
    elif inferred and inferred.get("arguments"):
        ss_obj["arguments"] = inferred["arguments"]
    eff_cwd = str(first_present(args, "cwd", "Cwd", "workdir") or cwd or "")
    if eff_cwd:
        ss_obj["cwd"] = eff_cwd
    return {"type": "skill_script", "skill_script": ss_obj}


def _match_explicit_skill_tool(
    eff_lower: str,
    args: Mapping[str, Any],
    attrs: Mapping[str, Any],
    *,
    cwd: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    if eff_lower in SKILL_ACTIVATE_TOOLS:
        raw_sname = first_present(
            args, "skill", "skill_name", "SkillName", "name", "command", "path"
        )
        word = (
            str(raw_sname).strip().split()[0]
            if raw_sname is not None and str(raw_sname).strip()
            else ""
        )
        sname = (
            (clean_skill_slug(word) if word else "") or extract_otel_skill_slug(attrs) or "unknown"
        )
        sa: dict[str, Any] = {"skill_name": sname}
        if args.get("skill_identifier"):
            sa["skill_identifier"] = str(args["skill_identifier"])
        sprompt = first_present(args, "args", "prompt", "Prompt")
        if sprompt:
            sa["prompt"] = str(sprompt)
        return {"type": "skill_activate", "skill_activate": sa}
    if eff_lower in SKILL_REFERENCE_TOOLS:
        raw_path = str(first_present(args, "path", "file_path", "Path", "uri", "doc") or "SKILL.md")
        inferred = extract_skill_ref_from_path(raw_path)
        raw_sn = first_present(args, "skill", "skill_name", "SkillName", "name")
        sname = (
            (clean_skill_slug(str(raw_sn)) if raw_sn is not None and str(raw_sn).strip() else "")
            or (inferred[0] if inferred else "")
            or extract_otel_skill_slug(attrs)
            or "unknown"
        )
        sr: dict[str, Any] = {"skill_name": sname, "path": raw_path}
        if args.get("skill_identifier"):
            sr["skill_identifier"] = str(args["skill_identifier"])
        return {"type": "skill_reference", "skill_reference": sr}
    if eff_lower in SKILL_SCRIPT_TOOLS:
        return _canon_skill_script_tool(args, cwd, exit_code)
    if eff_lower in RESOURCE_DISCOVERY_TOOLS or is_plural_skill_discovery(eff_lower):
        return canon_resource_discovery(eff_lower, args)
    return None


def _match_inferred_skill_action(
    eff_lower: str,
    args: Mapping[str, Any],
    *,
    cwd: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    prefixed_skill = extract_prefixed_skill_tool(eff_lower)
    if prefixed_skill is not None:
        sk_type, sk_slug = prefixed_skill
        if sk_type == "skill_reference":
            rpath = str(first_present(args, "path", "file_path", "uri") or "SKILL.md")
            return {"type": sk_type, sk_type: {"skill_name": sk_slug, "path": rpath}}
        if sk_type == "skill_script":
            return _canon_skill_script_tool(args, cwd, exit_code, default_skill=sk_slug)
        return {"type": sk_type, sk_type: {"skill_name": sk_slug}}
    if eff_lower in FILE_READ_TOOLS:
        skill_ref = extract_skill_ref_from_path(_extract_read_path(eff_lower, args))
        if skill_ref is not None:
            return {
                "type": "skill_reference",
                "skill_reference": {"skill_name": skill_ref[0], "path": skill_ref[1]},
            }
    if eff_lower in SHELL_TOOLS:
        cmd_raw = first_present(args, "command", "CommandLine", "cmd", "script")
        cmd_str = (
            " ".join(str(x) for x in cmd_raw) if isinstance(cmd_raw, list) else str(cmd_raw or "")
        )
        eff_cwd = str(
            first_present(args, "cwd", "workdir", "Cwd", "working_directory") or cwd or ""
        )
        ss_cmd = extract_skill_script_from_cmd(cmd_str, cwd=eff_cwd, exit_code=exit_code)
        if ss_cmd is not None:
            return {"type": "skill_script", "skill_script": ss_cmd}
    return None


def match_skill_or_subagent_action(
    eff_lower: str,
    args: Mapping[str, Any],
    attrs: Mapping[str, Any],
    *,
    cwd: str,
    exit_code: int | None,
) -> dict[str, Any] | None:
    """Resolves skill tools, nested skill file/command calls, and subagent role/array calls."""
    explicit = _match_explicit_skill_tool(eff_lower, args, attrs, cwd=cwd, exit_code=exit_code)
    if explicit is not None:
        return explicit
    inferred = _match_inferred_skill_action(eff_lower, args, cwd=cwd, exit_code=exit_code)
    if inferred is not None:
        return inferred
    deleg_suffix = match_delegation_prefix(eff_lower)
    sub_attr_name = attr_first_present(attrs, "subagent.name")
    if (
        eff_lower in SUBAGENT_TOOLS
        or sub_attr_name
        or is_agent_tool_attr(attrs)
        or deleg_suffix is not None
    ):
        sub_list = args.get("Subagents") or args.get("subagents")
        sub_maps = (
            [item for item in sub_list if isinstance(item, Mapping)]
            if isinstance(sub_list, list)
            else []
        )
        if len(sub_maps) > 1:
            actions = [
                {
                    "type": "subagent",
                    "subagent": build_subagent_entry(
                        merge_subagent_args(args, item), attrs, sub_attr_name, deleg_suffix
                    ),
                }
                for item in sub_maps
            ]
            return {"type": "multi", "multi": {"actions": actions}}
        spec: Mapping[str, Any] = merge_subagent_args(args, sub_maps[0]) if sub_maps else args
        return {
            "type": "subagent",
            "subagent": build_subagent_entry(spec, attrs, sub_attr_name, deleg_suffix),
        }
    return None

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

"""Skill slug cleaning, `<verb>_<slug>_skill` parsing, and OTel skill/delegation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import first_present
from atif.adapters._common.canonical_rules import (
    DELEGATION_PREFIXES,
    SKILL_ACTIVATE_TOOLS,
    SKILL_REFERENCE_TOOLS,
    SKILL_SCRIPT_TOOLS,
)
from atif.adapters._common.normalize import attr_first_present

_NOT_A_SKILL_FOLDER = frozenset({"skills", ".", "..", "src", "docs"})
_SKILL_SENTINELS = (
    SKILL_ACTIVATE_TOOLS
    | SKILL_REFERENCE_TOOLS
    | SKILL_SCRIPT_TOOLS
    | frozenset({"skills", "<not specified>", "none", "null", "n/a"})
)
_SKILL_VERB_PREFIXES: tuple[tuple[str, str], ...] = (
    ("load_", "skill_activate"),
    ("activate_", "skill_activate"),
    ("use_", "skill_activate"),
    ("read_", "skill_reference"),
    ("view_", "skill_reference"),
    ("get_", "skill_reference"),
    ("run_", "skill_script"),
    ("execute_", "skill_script"),
)


SUBAGENT_NAME_KEYS: tuple[str, ...] = (
    "Role",
    "role",
    "subagent_type",
    "agent_name",
    "target_agent",
    "recipient",
    "TypeName",
    "agent_type",
    "name",
)
_SUBAGENT_PROMPT_KEYS: tuple[str, ...] = ("Prompt", "prompt", "message", "description", "task")


def is_skill_folder_name(name: str) -> bool:
    """Returns True when `name` is a safe skill folder identifier (`[A-Za-z0-9_.-]+`)."""
    return bool(name) and all(ch.isascii() and (ch.isalnum() or ch in "_.-") for ch in name)


def is_valid_skill_folder(name: str) -> bool:
    """Returns True when `name` is a safe skill folder and not a generic/dot segment."""
    return is_skill_folder_name(name) and name.lower() not in _NOT_A_SKILL_FOLDER


def clean_skill_slug(raw: str) -> str:
    """Reduces a skill name, `skill:` ref, or path into a skill folder to its slug."""
    cleaned = raw.strip().strip("\"'")
    if cleaned.lower().startswith("skill:"):
        cleaned = cleaned[6:].strip()
    norm = cleaned.replace("\\", "/")
    segs = [s for s in norm.split("/") if s]
    if len(segs) >= 2 and segs[-1].lower() == "skill.md":
        return segs[-2].strip() if is_valid_skill_folder(segs[-2]) else ""
    for i in range(len(segs) - 3):
        root_l = segs[i].lower()
        folder = segs[i + 1]
        kind_l = segs[i + 2].lower()
        if root_l in ("skills", ".skills", "_skills", "agent_skills") and kind_l in (
            "references",
            "scripts",
            "examples",
            "resources",
        ):
            return folder.strip() if is_valid_skill_folder(folder) else ""
    candidate = (segs[-1] if segs else cleaned).strip()
    return "" if candidate.lower() in _NOT_A_SKILL_FOLDER else candidate


def extract_prefixed_skill_tool(eff_lower: str) -> tuple[str, str] | None:
    """Extracts `(canonical_type, slug)` from `<verb>_<slug>_skill` (singular `_skill` only)."""
    if eff_lower.startswith("skill:"):
        slug = clean_skill_slug(eff_lower)
        if (
            slug
            and slug.lower() not in _SKILL_SENTINELS
            and slug.lower() not in _NOT_A_SKILL_FOLDER
        ):
            return ("skill_activate", slug)
        return None
    if not eff_lower.endswith("_skill"):
        return None
    body = eff_lower[: -len("_skill")]
    for prefix, canonical_type in _SKILL_VERB_PREFIXES:
        if body.startswith(prefix):
            slug = body[len(prefix) :]
            if slug and is_valid_skill_folder(slug) and slug not in _SKILL_SENTINELS:
                return (canonical_type, slug)
    return None


def is_plural_skill_discovery(eff_lower: str) -> bool:
    """Returns True for plural skill discovery tools like `search_foo_skills`."""
    return eff_lower.endswith("_skills") and eff_lower.startswith(("search_", "list_", "find_"))


def extract_otel_skill_slug(attrs: Mapping[str, Any]) -> str | None:
    """Extracts a validated skill slug from span-level `gen_ai.skill.name` / `skill.name`."""
    raw = attr_first_present(attrs, "gen_ai.skill.name", "skill.name")
    if raw is None:
        return None
    slug = clean_skill_slug(str(raw))
    if not slug or slug.lower() in _SKILL_SENTINELS or slug.lower() in _NOT_A_SKILL_FOLDER:
        return None
    return slug


def match_delegation_prefix(eff_lower: str) -> str | None:
    """Matches delegation prefixes (`transfer_to_<agent>`, etc.), returning suffix or `None`."""
    for prefix in DELEGATION_PREFIXES:
        if eff_lower.startswith(prefix):
            return eff_lower[len(prefix) :].strip()
    return None


def is_agent_tool_attr(attrs: Mapping[str, Any]) -> bool:
    """Returns True when span attributes mark a tool as `agenttool`."""
    raw = attr_first_present(attrs, "gen_ai.tool.type", "tool.type")
    return isinstance(raw, str) and raw.strip().lower() == "agenttool"


def extract_subagent_name(spec: Mapping[str, Any]) -> str | None:
    """Extracts the first non-empty subagent role/name from `spec`."""
    raw = first_present(spec, *SUBAGENT_NAME_KEYS)
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def extract_subagent_names(args: Mapping[str, Any]) -> list[str | None]:
    """Returns one role/name (or `None`) per mapping in `args['Subagents'|'subagents']`."""
    sub_list = args.get("Subagents") or args.get("subagents")
    if not isinstance(sub_list, list):
        return []
    return [extract_subagent_name(item) for item in sub_list if isinstance(item, Mapping)]


def merge_subagent_args(outer: Mapping[str, Any], child: Mapping[str, Any]) -> dict[str, Any]:
    """Merges `outer` call args with a `child` subagent entry, avoiding alias bleed-through."""
    merged = dict(outer)
    if extract_subagent_name(child) is not None:
        for key in SUBAGENT_NAME_KEYS:
            merged.pop(key, None)
    for keys in (
        _SUBAGENT_PROMPT_KEYS,
        ("trajectory_id", "conversation_id", "conversationId", "agent_id"),
    ):
        val = first_present(child, *keys)
        if val is not None and str(val).strip():
            for key in keys:
                merged.pop(key, None)
    merged.update(child)
    return merged


def build_subagent_entry(
    spec: Mapping[str, Any],
    attrs: Mapping[str, Any],
    sub_attr_name: Any,
    deleg_suffix: str | None,
) -> dict[str, Any]:
    """Builds a single canonical `subagent` detail mapping from call args and span attrs."""
    ag_name = (
        extract_subagent_name(spec)
        or sub_attr_name
        or (deleg_suffix if deleg_suffix and deleg_suffix not in ("agent", "subagent") else None)
    )
    prompt = first_present(spec, *_SUBAGENT_PROMPT_KEYS)
    tid = first_present(
        spec, "trajectory_id", "conversation_id", "conversationId", "agent_id"
    ) or attr_first_present(attrs, "subagent.trajectory_id")
    sub_obj: dict[str, Any] = {}
    if tid:
        sub_obj["trajectory_id"] = str(tid)
    if spec.get("uri"):
        sub_obj["uri"] = str(spec["uri"])
    if ag_name:
        sub_obj["agent_name"] = str(ag_name)
    if spec.get("agent_identifier"):
        sub_obj["agent_identifier"] = str(spec["agent_identifier"])
    if prompt:
        sub_obj["prompt"] = str(prompt)
    return sub_obj


def canon_resource_discovery(eff_lower: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """Builds a canonical `resource_discovery` action payload."""
    raw_q = first_present(
        args,
        "Uri",
        "uri",
        "query",
        "Query",
        "queries",
        "pattern",
        "ServerName",
        "server_name",
    )
    q_str = ", ".join(str(x) for x in raw_q) if isinstance(raw_q, list) else str(raw_q or "")
    if "skill" in eff_lower:
        rtypes = ["skill"]
    elif "marketplace" in eff_lower:
        kind = str(args.get("kind") or "plugin")
        rtypes = ["plugin", "skill"] if kind == "all" else [kind]
    elif "resource" in eff_lower:
        rtypes = ["mcp_resource"]
    elif "mcp" in eff_lower:
        rtypes = ["mcp_server"]
    elif "agent" in eff_lower:
        rtypes = ["agent"]
    else:
        rtypes = ["tool"]
    raw_types = args.get("types")
    types_val = [str(x) for x in raw_types] if isinstance(raw_types, list) else rtypes
    return {
        "type": "resource_discovery",
        "resource_discovery": {"query": q_str, "types": types_val},
    }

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

"""Regression tests for json_utils, _common canonicalization, and Claude Code adapter fixes."""

from __future__ import annotations

from typing import Any

from atif.adapters._common import canonicalize_action
from atif.adapters._common._helpers import parse_json_or_jsonl, parse_json_safe
from atif.adapters._common.canonical_mcp import (
    parse_adapter_mcp_tool_name,
    split_adapter_mcp_tool_name,
)
from atif.adapters._common.canonical_skills import (
    extract_skill_ref_from_path,
    extract_skill_script_from_cmd,
)
from atif.adapters.claude_code import events as cc_events
from atif.adapters.claude_code import norm as cc_norm
from atif.adapters.claude_code import steps as cc_steps
from atif.adapters.claude_code.translator import (
    translate_claude_code,
    translate_claude_code_to_atif_events,
)
from atif.v2 import AtifTrajectoriesDocument, EventRecord


def test_json_utils_utf8_bom_and_deep_recursion() -> None:
    doc_s, lines_s, _ = parse_json_or_jsonl('\ufeff{"k": 1}')
    assert doc_s == {"k": 1} and lines_s == []

    doc_b, lines_b, _ = parse_json_or_jsonl(b'\xef\xbb\xbf[{"a": 1}, {"b": 2}]')
    assert doc_b is None and lines_b == [{"a": 1}, {"b": 2}]

    _, nd_lines, _ = parse_json_or_jsonl('\ufeff{"x": 1}\n{"x": 2}\n')
    assert nd_lines == [{"x": 1}, {"x": 2}]

    deep_arr = "[" * 12_000 + "]" * 12_000
    deep_obj = '{"a":' * 12_000 + "1" + "}" * 12_000
    assert parse_json_safe(deep_arr) == deep_arr
    assert parse_json_or_jsonl(deep_arr)[:2] == (None, [])
    assert parse_json_or_jsonl(deep_obj)[:2] == (None, [])
    assert parse_json_or_jsonl(f'{deep_obj}\n{{"ok": true}}\n')[1] == [{"ok": True}]


def test_common_skill_precedence_mcp_prefixes_sentinels_dots_wrap_and_multi_subagent() -> None:
    # gen_ai.skill.name does not override a built-in tool, but falls back for unknown tools.
    read_c = canonicalize_action(
        "read_file", {"path": "README.md"}, extra_attrs={"gen_ai.skill.name": "deploy-guide"}
    )
    assert read_c is not None and "file_read" in read_c and "skill_activate" not in read_c
    unk_c = canonicalize_action(
        "opaque_tool", {}, extra_attrs={"gen_ai.skill.name": "deploy-guide"}
    )
    assert unk_c == {"type": "skill_activate", "skill_activate": {"skill_name": "deploy-guide"}}

    # Case-insensitive MCP prefixes & sentinel stripping.
    assert parse_adapter_mcp_tool_name("MCP__github__read_file") == ("github", "read_file")
    assert parse_adapter_mcp_tool_name("Mcp-docs_search") == ("docs", "search")
    assert parse_adapter_mcp_tool_name("MCP_jira_get_issue") == ("jira", "get_issue")
    assert split_adapter_mcp_tool_name("mcp__unknown__read_file") == (None, "read_file")
    assert parse_adapter_mcp_tool_name("mcp__none__read_file") is None

    sent_c = canonicalize_action("mcp__unknown__read_file", {"path": "a.py"})
    assert sent_c is not None and "file_read" in sent_c and "mcp" not in sent_c
    sent_with_attr = canonicalize_action(
        "mcp__unknown__read_file", {"path": "a.py"}, extra_attrs={"mcp.server.name": "real-srv"}
    )
    assert sent_with_attr is not None and sent_with_attr.get("mcp") == {
        "server_name": "real-srv",
        "tool_name": "read_file",
    }

    # Reject dot/generic folders for SKILL.md and skill subdirs/scripts.
    for bad in ("./SKILL.md", "../SKILL.md", "skills/./references/r.md", "skills/../examples/e.py"):
        assert extract_skill_ref_from_path(bad) is None
    assert extract_skill_script_from_cmd("python skills/../scripts/run.py") is None
    assert extract_skill_ref_from_path("/repo/skills/deploy/SKILL.md") == (
        "deploy",
        "/repo/skills/deploy/SKILL.md",
    )

    # call_mcp_tool preserves extra_attrs (e.g. subagent.name) and keeps mcp_tool on unknown.
    wrapped_sub = canonicalize_action(
        "call_mcp_tool",
        {"ServerName": "fleet", "ToolName": "delegate_work", "Arguments": {"prompt": "check"}},
        extra_attrs={"subagent.name": "auditor"},
    )
    assert wrapped_sub is not None
    assert wrapped_sub.get("subagent", {}).get("agent_name") == "auditor"
    assert wrapped_sub.get("mcp") == {"server_name": "fleet", "tool_name": "delegate_work"}

    wrapped_unk = canonicalize_action(
        "call_mcp_tool",
        {"ServerName": "crm", "ToolName": "fetch_account", "Arguments": {}},
        extra_attrs={"gen_ai.skill.name": "sales-skill"},
    )
    assert wrapped_unk == {
        "type": "mcp_tool",
        "mcp": {"server_name": "crm", "tool_name": "fetch_account"},
    }

    # Multi-subagent preserves distinct roles.
    multi = canonicalize_action(
        "invoke_subagent",
        {
            "Subagents": [
                {"Role": "researcher", "Prompt": "find"},
                {"Role": "reviewer", "Prompt": "audit"},
            ]
        },
    )
    assert multi is not None and multi.get("type") == "multi"
    roles = [a["subagent"]["agent_name"] for a in multi["multi"]["actions"]]
    assert roles == ["researcher", "reviewer"]


def test_claude_code_interrupt_markers_string_booleans_and_non_mapping_input() -> None:
    # INTERRUPT_MARKERS emits agent cancelled step without a bogus user step.
    for marker in ("[Request interrupted by user]", "[Request interrupted by user for tool use]"):
        payloads = cc_steps.build_user_payloads(
            {},
            {"content": [{"type": "text", "text": marker}]},
            "2026-10-10T10:00:00Z",
            next_id_fn=lambda p: f"{p}-1",
            action_canonical_types={},
        )
        assert payloads == [("step", {"source": "agent", "stop_reason": "cancelled"}, None)]

    # String booleans "false"/"0" are NOT truthy; non-mapping tool_use.input is preserved.
    entries: list[dict[str, Any]] = [
        {
            "uuid": "u1",
            "type": "user",
            "isSidechain": "false",
            "isMeta": "0",
            "isCompactSummary": "no",
            "timestamp": "2026-10-10T10:00:00Z",
            "message": {"role": "user", "content": "Run task"},
        },
        {
            "uuid": "a1",
            "parentUuid": "u1",
            "type": "assistant",
            "isApiErrorMessage": "false",
            "timestamp": "2026-10-10T10:00:01Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "tool_use", "id": "tu_str", "name": "custom", "input": "raw-arg"},
                    {"type": "tool_use", "id": "tu_lst", "name": "custom", "input": [1, 2]},
                ],
            },
        },
        {
            "uuid": "u2",
            "parentUuid": "a1",
            "type": "user",
            "timestamp": "2026-10-10T10:00:02Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_str",
                        "is_error": "false",
                        "content": "ok",
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_lst",
                        "is_error": "0",
                        "content": "still ok",
                    },
                ],
            },
        },
        {
            "uuid": "s_ok",
            "parentUuid": "u2",
            "type": "system",
            "is_error": "false",
            "message": "not an error",
            "timestamp": "2026-10-10T10:00:03Z",
        },
        {
            "uuid": "s_api",
            "parentUuid": "s_ok",
            "type": "system",
            "subtype": "api_error",
            "message": "overloaded",
            "timestamp": "2026-10-10T10:00:04Z",
        },
    ]
    is_sub, _, _ = cc_norm.detect_subagent("main.jsonl", entries)
    assert is_sub is False
    doc = AtifTrajectoriesDocument.model_validate(translate_claude_code(entries, session_id="cc-1"))
    steps = doc.trajectories[0].steps
    assert steps[0].source == "user" and steps[0].message_text == "Run task"
    assert steps[0].compaction is None
    agent_step = steps[1]
    assert agent_step.stop_reason == "tools"
    acts = {a.action_id: a for a in (agent_step.actions or [])}
    assert acts["tu_str"].arguments == {"raw": "raw-arg"} and acts["tu_str"].errored is False
    assert acts["tu_lst"].arguments == {"raw": [1, 2]} and acts["tu_lst"].errored is False
    sys_steps = [s for s in steps if s.source == "system"]
    assert len(sys_steps) == 1 and sys_steps[0].message_text == "overloaded"


def test_claude_code_provider_inference_midsession_updates_and_anchored_exit_code() -> None:
    assert cc_events.resolve_claude_provider({}, {}, "us.anthropic.claude-sonnet-4") == "bedrock"
    assert cc_events.resolve_claude_provider({}, {}, "claude-sonnet-4@20260101") == "vertex"
    assert cc_events.resolve_claude_provider({}, {}, "claude-sonnet-4-6") == "anthropic"
    assert cc_events.resolve_claude_provider({}, {}, "custom-local-llm") is None
    assert (
        cc_events.resolve_claude_provider({"model_provider": "foundry"}, {}, "claude-sonnet-4")
        == "foundry"
    )

    entries: list[dict[str, Any]] = [
        {
            "uuid": "e1",
            "type": "assistant",
            "cwd": "/repo/a",
            "gitBranch": "main",
            "version": "1.0",
            "timestamp": "2026-10-10T10:00:00Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "step 1"}],
            },
        },
        {
            "uuid": "e2",
            "parentUuid": "e1",
            "type": "assistant",
            "cwd": "/repo/b",
            "gitBranch": "feat",
            "version": "1.1",
            "timestamp": "2026-10-10T10:00:05Z",
            "message": {
                "role": "assistant",
                "model": "us.anthropic.claude-opus-4",
                "content": [{"type": "text", "text": "step 2"}],
            },
        },
    ]
    evs = translate_claude_code_to_atif_events(entries, session_id="cc-upd")
    for ev in evs:
        EventRecord.model_validate(ev)
    traj_patches = [e["event"]["trajectory"] for e in evs if "trajectory" in e["event"]]
    assert len(traj_patches) == 2
    assert traj_patches[0]["agent"]["model"] == {
        "name": "claude-sonnet-4-6",
        "provider": "anthropic",
    }
    assert traj_patches[1]["agent"]["model"] == {
        "name": "us.anthropic.claude-opus-4",
        "provider": "bedrock",
    }
    assert traj_patches[1]["agent"]["version"] == "1.1"
    assert traj_patches[1]["environments"] == [
        {"cwd": "/repo/b", "vcs": {"system": "git", "branch": "feat"}}
    ]

    # Anchored exit code matches first or last non-empty line, never mid-stdout.
    assert cc_norm.extract_exit_code_from_tool_result({}, "Exit code: 2\nfailed") == 2
    assert cc_norm.extract_exit_code_from_tool_result({}, "failed\nProcess exited with code 7") == 7
    assert (
        cc_norm.extract_exit_code_from_tool_result({}, "line 1\nExit code: 9\ntrailing output")
        is None
    )


def _cc_asst(uid: str, model: str, prov: str | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "model": model, "content": uid}
    if prov is not None:
        msg["provider"] = prov
    return {"uuid": uid, "type": "assistant", "timestamp": "2026-10-10T10:00:00Z", "message": msg}


def _traj_models(evs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        e["event"]["trajectory"]["agent"]["model"]
        for e in evs
        if "model" in e["event"].get("trajectory", {}).get("agent", {})
    ]


def _agent_step_models(evs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        e["event"]["step"]["model"]
        for e in evs
        if e["event"].get("step", {}).get("source") == "agent"
    ]


def test_claude_code_explicit_provider_preserved_and_non_explicit_inference() -> None:
    doc_in: dict[str, Any] = {
        "provider": "bedrock",
        "messages": [
            _cc_asst("a1", "claude-sonnet-4-6"),
            _cc_asst("a2", "claude-haiku-4-5"),
            _cc_asst("a3", "claude-sonnet-4-6", "vertex"),
            _cc_asst("a4", "claude-haiku-4-5"),
        ],
    }
    evs = translate_claude_code_to_atif_events(doc_in, session_id="cc-exp")
    for ev in evs:
        EventRecord.model_validate(ev)
    expected_p = ["bedrock", "bedrock", "vertex", "bedrock"]
    assert [m["provider"] for m in _traj_models(evs)] == expected_p
    assert [m["provider"] for m in _agent_step_models(evs)] == expected_p

    u0 = {"uuid": "u0", "type": "user", "message": {"role": "user", "content": "hi"}}
    evs_uf = translate_claude_code_to_atif_events(
        {"provider": "bedrock", "messages": [u0, _cc_asst("a1", "claude-sonnet-4-6")]},
        session_id="cc-uf",
    )
    assert _traj_models(evs_uf) == [{"name": "claude-sonnet-4-6", "provider": "bedrock"}]
    assert _agent_step_models(evs_uf) == [{"name": "claude-sonnet-4-6", "provider": "bedrock"}]

    evs_inf = translate_claude_code_to_atif_events(
        [
            _cc_asst("i1", "claude-sonnet-4-6"),
            _cc_asst("i2", "us.anthropic.claude-opus-4"),
            _cc_asst("i3", "custom-local-llm"),
        ],
        session_id="cc-inf",
    )
    expected_inf = [
        {"name": "claude-sonnet-4-6", "provider": "anthropic"},
        {"name": "us.anthropic.claude-opus-4", "provider": "bedrock"},
        {"name": "custom-local-llm"},
    ]
    assert _traj_models(evs_inf) == expected_inf[:2]
    assert _agent_step_models(evs_inf) == expected_inf

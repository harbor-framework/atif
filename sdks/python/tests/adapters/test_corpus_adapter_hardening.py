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

"""Regression tests for real-corpus Codex and Claude Code adapter hardening."""

from __future__ import annotations

import json
from typing import Any

from atif.adapters.claude_code.control import reorder_early_tool_results
from atif.adapters.claude_code.norm import looks_like_claude_code
from atif.adapters.claude_code.translator import translate_claude_code
from atif.adapters.codex.norm import looks_like_codex
from atif.adapters.codex.translator import translate_codex
from atif.v2 import AtifTrajectoriesDocument

from ._compat import dumps_atif_jsonl, loads_atif_jsonl, validate_trajectories_document_strict


def _jsonl(items: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(x) for x in items) + "\n"


def _roundtrip(raw_doc: Any) -> AtifTrajectoriesDocument:
    parsed = AtifTrajectoriesDocument.model_validate(raw_doc)
    reloaded = loads_atif_jsonl(dumps_atif_jsonl(parsed), strict=True)
    assert isinstance(reloaded, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(reloaded)
    return reloaded


def test_codex_shell_command_unpaired_calls_exec_json_and_rich_metadata() -> None:
    rollout = _jsonl(
        [
            {
                "type": "session_meta",
                "timestamp": "2026-10-10T10:00:00Z",
                "payload": {
                    "id": "cx-meta-1",
                    "cwd": "/work/app",
                    "cli_version": "0.99.0",
                    "base_instructions": {"text": "Follow AGENTS.md."},
                    "git": {
                        "branch": "main",
                        "commit_hash": "deadbeef",
                        "repo_uri": "https://git.invalid/r",
                    },
                    "dynamic_tools": [
                        {
                            "name": "lookup_doc",
                            "description": "Fetch docs",
                            "inputSchema": {"type": "object"},
                        }
                    ],
                },
            },
            {
                "type": "turn_context",
                "timestamp": "2026-10-10T10:00:01Z",
                "payload": {
                    "model": "gpt-5.2-codex",
                    "effort": "high",
                    "approval_policy": "on-request",
                    "sandbox_policy": {
                        "mode": "workspace-write",
                        "writable_roots": ["/work/app"],
                        "network_access": False,
                    },
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:02Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell_command",
                    "arguments": '{"command":"echo hi"}',
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:03Z",
                "payload": {
                    "type": "function_call_output",
                    "output": "Process exited with code 0\nhi",
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:04Z",
                "payload": {
                    "type": "function_call",
                    "name": "write_stdin",
                    "arguments": '{"session_id":"p1","chars":"q"}',
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:05Z",
                "payload": {
                    "type": "function_call_output",
                    "output": "Exit code: 0",
                },
            },
        ]
    )
    doc = _roundtrip(translate_codex(rollout, filename="cx-meta-1.jsonl"))
    traj = doc.trajectories[0].trajectory
    assert traj.agent is not None and traj.agent.system_instructions == "Follow AGENTS.md."
    assert traj.agent.tools and traj.agent.tools[0].name == "lookup_doc"
    env = (traj.environments or [])[0]
    assert env.vcs is not None and env.vcs.repo_uri == "https://git.invalid/r"
    assert env.sandbox is not None and env.sandbox.approval_mode == "on-request"
    assert env.sandbox.writable_roots == ["/work/app"] and env.sandbox.network_restricted is True
    acts = [a for st in doc.trajectories[0].steps for a in (st.actions or ())]
    assert [(a.name, a.output_text) for a in acts] == [
        ("shell_command", "Process exited with code 0\nhi"),
        ("write_stdin", "Exit code: 0"),
    ]
    assert acts[0].canonical is not None and acts[0].canonical.shell_command is not None
    assert acts[0].canonical.shell_command.exit_code == 0
    assert acts[1].canonical is not None and acts[1].canonical.type == "shell_send_input"
    assert acts[1].canonical.shell_command is None

    exec_stream = _jsonl(
        [
            {"type": "thread.started", "thread_id": "exec-t1"},
            {"type": "turn.started"},
            {
                "type": "item.started",
                "item": {
                    "id": "it-1",
                    "type": "command_execution",
                    "command": "pwd",
                    "aggregated_output": "",
                    "status": "in_progress",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "it-1",
                    "type": "command_execution",
                    "command": "pwd",
                    "aggregated_output": "/repo\n",
                    "exit_code": 0,
                    "status": "completed",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "it-2",
                    "type": "mcp_tool_call",
                    "server": "docs",
                    "tool": "search",
                    "arguments": {"query": "cli"},
                    "result": "ok",
                },
            },
            {
                "type": "item.completed",
                "item": {"id": "it-3", "type": "agent_message", "text": "Done."},
            },
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20},
            },
        ]
    )
    assert looks_like_codex(exec_stream) is True
    exec_doc = _roundtrip(translate_codex(exec_stream, filename="exec.jsonl"))
    exec_acts = [a for st in exec_doc.trajectories[0].steps for a in (st.actions or ())]
    assert len(exec_acts) == 2 and exec_doc.trajectories[0].trajectory.status == "completed"


def test_claude_code_markers_control_records_and_out_of_order_tool_results() -> None:
    cc = _jsonl(
        [
            {
                "type": "queue-operation",
                "operation": "enqueue",
                "sessionId": "cc-ooo-1",
                "timestamp": "2026-10-10T10:00:00Z",
            },
            {
                "type": "file-history-snapshot",
                "messageId": "m0",
                "snapshot": {"trackedFileBackups": {}},
            },
            {"type": "permission-mode", "permissionMode": "acceptEdits", "sessionId": "cc-ooo-1"},
            {"type": "ai-title", "aiTitle": "Draft Title", "sessionId": "cc-ooo-1"},
            {"type": "custom-title", "customTitle": "Final Title", "sessionId": "cc-ooo-1"},
            {"type": "agent-name", "agentName": "implementer", "sessionId": "cc-ooo-1"},
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "cc-ooo-1",
                "cwd": "/repo",
                "gitBranch": "feat",
                "timestamp": "2026-10-10T10:00:01Z",
                "message": {"role": "user", "content": "Run cmd"},
            },
            # Out-of-order tool_result arrives before its tool_use chunk!
            {
                "type": "user",
                "uuid": "tr1",
                "parentUuid": "a1",
                "sessionId": "cc-ooo-1",
                "timestamp": "2026-10-10T10:00:03Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu-late", "content": "ok"}],
                },
            },
            {
                "type": "user",
                "uuid": "tr-orph",
                "sessionId": "cc-ooo-1",
                "timestamp": "2026-10-10T10:00:01Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-orphan", "content": "orphan-out"}
                    ],
                },
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "parentUuid": "u1",
                "sessionId": "cc-ooo-1",
                "timestamp": "2026-10-10T10:00:02Z",
                "message": {
                    "id": "msg_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-late",
                            "name": "Bash",
                            "input": {"command": "echo ok"},
                        }
                    ],
                },
            },
        ]
    )
    assert looks_like_claude_code(cc) is True
    doc = _roundtrip(translate_claude_code(cc, filename="cc-ooo-1.jsonl"))
    traj = doc.trajectories[0].trajectory
    assert traj.title == "Final Title"
    assert traj.agent is not None and traj.agent.role == "implementer"
    env = (traj.environments or [])[0]
    assert (env.cwd, env.vcs and env.vcs.branch) == ("/repo", "feat")
    assert env.sandbox is not None and env.sandbox.approval_mode == "acceptEdits"
    raw_entries = [json.loads(ln) for ln in cc.splitlines() if ln.strip()]
    reordered_uuids = [
        e.get("uuid") for e in reorder_early_tool_results(raw_entries) if e.get("uuid")
    ]
    assert reordered_uuids == ["u1", "tr-orph", "a1", "tr1"]
    cc_acts = [
        (a.action_id, a.output_text) for st in doc.trajectories[0].steps for a in (st.actions or ())
    ]
    assert cc_acts == [("tu-late", "ok")]


def test_codex_turn_failed_mapping_without_message() -> None:
    failed = _jsonl(
        [
            {"type": "thread.started", "thread_id": "exec-fail-1"},
            {"type": "turn.failed", "error": {}, "message": "Quota exceeded"},
            {"type": "turn.failed", "error": {}},
        ]
    )
    doc = _roundtrip(translate_codex(failed, filename="exec-fail.jsonl"))
    err_steps = [st for st in doc.trajectories[0].steps if st.error is not None]
    assert [st.error.message for st in err_steps if st.error] == ["Quota exceeded", "Turn failed"]


def test_codex_idless_web_search_does_not_mis_pair_later_function_output() -> None:
    rollout = _jsonl(
        [
            {
                "type": "session_meta",
                "timestamp": "2026-10-10T10:00:00Z",
                "payload": {"id": "ws-1"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:01Z",
                "payload": {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "atif v2"},
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:02Z",
                "payload": {
                    "type": "function_call",
                    "name": "shell_command",
                    "arguments": '{"command":"pwd"}',
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-10-10T10:00:03Z",
                "payload": {"type": "function_call_output", "output": "/repo"},
            },
        ]
    )
    doc = _roundtrip(translate_codex(rollout, filename="rollout-ws.jsonl"))
    acts = [a for st in doc.trajectories[0].steps for a in (st.actions or ())]
    assert [(a.name, a.output_text) for a in acts] == [
        ("web_search_call", ""),
        ("shell_command", "/repo"),
    ]

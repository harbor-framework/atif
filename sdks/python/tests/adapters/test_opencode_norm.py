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


"""OpenCode normalization helpers."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters.opencode.actions import normalize_opencode_action
from atif.adapters.opencode.norm import (
    append_reasoning,
    append_text,
    duration_ms,
    error_stop_reason,
    extract_opencode_metrics,
    file_part,
    is_legacy_inclusive_output,
    iso_time,
    later_time,
    metadata_failure,
    model_meta,
    model_tuple,
    normalize_error_info,
    normalize_stop_reason,
    tool_approval,
    tool_output,
)


def test_timestamps() -> None:
    a, b = iso_time(1798522667479), iso_time(1798522668000)
    assert later_time(b, a) == later_time(a, b) == b
    assert later_time("", a) == a
    assert iso_time(0) == iso_time("never") == ""
    assert duration_ms(1000 + 1798522667000, 1798522668500) == 500
    assert duration_ms(b, a) is None


def test_token_accounting() -> None:
    tokens = {"input": 100, "output": 40, "reasoning": 10, "cache": {"read": 20, "write": 5}}
    current = extract_opencode_metrics(tokens, cost=0.5)
    assert current == {
        "input_tokens": 125,
        "output_tokens": 50,
        "cache_read_tokens": 20,
        "cache_write_tokens": 5,
        "reasoning_tokens": 10,
        "cost_usd": 0.5,
        "cost_source": "reported",
    }
    assert is_legacy_inclusive_output("1.3.15") is True
    assert is_legacy_inclusive_output("1.3.16") is False
    assert is_legacy_inclusive_output("dev") is None
    legacy = extract_opencode_metrics({**tokens, "total": 165})
    assert legacy is not None and legacy["output_tokens"] == 40
    split = extract_opencode_metrics({**tokens, "total": 175})
    assert split is not None and split["output_tokens"] == 50
    assert extract_opencode_metrics(None) is None


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ({"type": "aborted", "message": "x"}, "cancelled"),
        ({"type": "compaction.interrupted", "message": "x"}, "cancelled"),
        ({"name": "MessageAbortedError", "data": {"message": "x"}}, "cancelled"),
        ({"name": "ContextOverflowError", "data": {"message": "x"}}, "context_limit"),
        (
            {"type": "provider.invalid-request", "message": "prompt is too long: 9 > 5"},
            "context_limit",
        ),
        ({"type": "provider.timeout", "message": "x"}, "timed_out"),
        ({"name": "MessageOutputLengthError", "data": {}}, "max_tokens"),
        ({"type": "provider.content-filter", "message": "x"}, "refused"),
        ({"type": "provider.internal", "message": "x"}, "errored"),
        ("plain failure", "errored"),
    ],
)
def test_error_stop_reasons(raw: Any, reason: str) -> None:
    info = normalize_error_info(raw)
    assert error_stop_reason(info) == reason
    assert normalize_stop_reason("stop", info) == reason


def test_finish_reasons() -> None:
    assert normalize_stop_reason("tool-calls") == "tools"
    assert normalize_stop_reason("length") == "max_tokens"
    assert normalize_stop_reason("content-filter", {"message": "x"}) == "refused"
    assert normalize_stop_reason("unknown", has_tools=True) == "tools"
    assert normalize_stop_reason(None) is None


@pytest.mark.parametrize(
    ("raw", "authority"),
    [
        ("Permission denied: shell", "policy"),
        ({"type": "permission.rejected", "message": "Blocked by configuration policy"}, "policy"),
        ({"type": "permission.rejected", "message": "Blocked by Acme's policy"}, "policy"),
        ("Permission shell needs approval, and nobody is present to give it", "policy"),
        (
            "This non-interactive run cannot ask the user for permission...",
            "policy",
        ),
        ({"type": "aborted", "message": "The user declined this tool call"}, "user"),
        (
            {
                "type": "tool.execution",
                "message": "The user rejected permission to use this specific tool call.",
            },
            "user",
        ),
        ({"type": "permission.rejected", "message": "use a permission timeout instead"}, "user"),
        ({"type": "tool.execution", "message": "ENOENT: permission denied"}, None),
        ({"type": "provider.internal", "message": "Permission denied: shell"}, None),
    ],
)
def test_permission_approvals(raw: Any, authority: str | None) -> None:
    info = normalize_error_info(raw)
    assert info is not None
    approval = tool_approval(info, "2026-01-01T00:00:00Z")
    assert (approval or {}).get("authority") == authority


@pytest.mark.parametrize(
    ("meta", "failure"),
    [
        ({"exit": 0}, ""),
        ({"exit": 2}, "Command exited with code 2"),
        ({"timeout": True}, "Command timed out"),
        ({"signal": "SIGKILL"}, "Command terminated by SIGKILL"),
        ({"killed": True}, "Command was killed"),
        ({"toolCalls": [], "error": True}, "Execution failed"),
    ],
)
def test_metadata_failures(meta: dict[str, Any], failure: str) -> None:
    assert metadata_failure(meta) == failure


def test_media_and_tool_output() -> None:
    att = {
        "data": "AAAA",
        "mime": "image/png",
        "source": {"type": "uri", "uri": "file:///a.png"},
        "name": "a.png",
    }
    assert file_part(att) == {
        "type": "image",
        "source": {
            "media_type": "image/png",
            "uri": "data:image/png;base64,AAAA",
            "filename": "a.png",
        },
    }
    digest = "a" * 64
    ref = file_part({"uri": f"media:{digest}", "mime": "application/pdf"})
    assert ref is not None and ref["source"]["digest"] == f"urn:sha256:{digest}"
    assert file_part({"mime": "image/png"}) is None

    content = [{"type": "text", "text": "(no output)"}, {"type": "text", "text": "Exit code: 1"}]
    want = [{"type": "text", "text": "(no output)\nExit code: 1"}]
    assert tool_output({"content": content}) == want
    envelope = {"output": "flat", "metadata": {"content": content}}
    assert tool_output(envelope, enveloped=True) == want
    v1_err = {"status": "error", "error": "Tool execution aborted", "metadata": {"output": "half"}}
    assert tool_output(v1_err) == [{"type": "text", "text": "half"}]
    v1_att = {
        "output": "ok",
        "attachments": [{"mime": "audio/wav", "url": "data:audio/wav;base64,AA"}],
    }
    assert [p["type"] for p in tool_output(v1_att)] == ["text", "audio"]


def test_text_and_reasoning_parts() -> None:
    parts: list[dict[str, Any]] = []
    append_text(parts, "")
    append_text(parts, "one")
    append_text(parts, "two")
    assert parts == [{"type": "text", "text": "one\ntwo"}]
    parts = []
    append_reasoning(parts, {"text": "a"})
    append_reasoning(parts, {"text": "b"})
    append_reasoning(parts, {"text": "c", "metadata": {"anthropic": {"signature": "s1"}}})
    append_reasoning(parts, {"text": "", "state": {"openai": {"reasoningEncryptedContent": "e"}}})
    assert [p["reasoning"] for p in parts] == [
        {"text": "a\nb"},
        {"text": "c", "signature": "s1"},
        {"signature": "e"},
    ]


def test_models() -> None:
    assert model_tuple({"id": "m", "providerID": "p", "variant": "default"}) == ("m", "p", "")
    assert model_meta(model_tuple({"modelID": "m", "providerID": "p", "variant": "high"})) == {
        "name": "m",
        "provider": "p",
        "parameters": {"variant": "high"},
    }


def _canon(name: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
    canon = normalize_opencode_action(name, args, cwd="/w", **kw)
    assert canon is not None
    return canon


@pytest.mark.parametrize(
    ("name", "args", "kind"),
    [
        ("shell", {"command": "ls"}, "shell_command"),
        ("bash", {"command": "ls"}, "shell_command"),
        ("read", {"path": "a.py"}, "file_read"),
        ("read", {"filePath": "/w/a.py"}, "file_read"),
        ("write", {"path": "a.py", "content": "x"}, "file_write"),
        ("grep", {"pattern": "x"}, "file_search"),
        ("glob", {"pattern": "*.py"}, "file_list"),
        ("list", {"path": "/w"}, "file_list"),
        ("webfetch", {"url": "https://example.com"}, "web_fetch"),
        ("websearch", {"query": "q"}, "search"),
        ("codesearch", {"query": "q"}, "search"),
        ("subagent", {"agent": "explore", "description": "d", "prompt": "p"}, "subagent"),
        ("task", {"subagent_type": "explore", "description": "d", "prompt": "p"}, "subagent"),
        ("skill", {"id": "s"}, "skill_activate"),
        ("execute", {"code": "1"}, "script_exec"),
        ("cancel", {"ids": ["sh_1"]}, "task_stop"),
        ("cancel", {"ids": ["sh_1", "sh_2"]}, "multi"),
        ("handoff", {"message": "m"}, "message_send"),
        ("opencode_session_prompt", {"sessionID": "ses_b", "text": "hi"}, "message_send"),
        ("opencode_session_interrupt", {"sessionID": "ses_b"}, "task_stop"),
        ("opencode_models", {"query": "gpt"}, "resource_discovery"),
        ("experimental_image_generate", {"prompt": "cat"}, "generate_media"),
    ],
)
def test_canonical_kinds(name: str, args: dict[str, Any], kind: str) -> None:
    assert _canon(name, args)["type"] == kind


def test_canonical_arguments() -> None:
    assert _canon("shell", {"command": "ls", "timeout": 300})["shell_command"]["timeout_sec"] == 0.3
    read = _canon("read", {"filePath": "/w/a", "offset": 5, "limit": 3})["file_read"]
    assert (read["line_start"], read["line_end"]) == (5, 7)
    grep = _canon("grep", {"pattern": "x", "include": "*.ts"})["file_search"]
    assert grep["file_extensions"] == [".ts"]
    assert _canon("execute", {"raw": "partial"})["script_exec"]["source"] == "partial"
    assert _canon("skill", {"id": "sk"})["skill_activate"]["skill_name"] == "sk"
    question = {
        "questions": [
            {"question": "Q?", "header": "H", "options": [{"label": "A", "description": ""}]}
        ]
    }
    assert _canon("question", question)["elicitation"]["choices"] == ["A"]
    assert normalize_opencode_action("batch", {"tool_calls": []}) is None
    assert normalize_opencode_action("cancel", {"ids": []}) is None


def test_file_write_enrichment() -> None:
    patch = (
        "*** Begin Patch\n*** Add File: a.py\n+a\n*** Update File: b.py\n@@\n-x\n+y\n*** End Patch"
    )
    files = [
        {"file": "a.py", "patch": "pa", "additions": 1, "deletions": 0, "status": "modified"},
        {"file": "b.py", "patch": "pb", "additions": 1, "deletions": 1, "status": "modified"},
    ]
    kids = _canon("patch", {"patchText": patch}, metadata={"files": files})["multi"]["actions"]
    assert [(k["file_write"]["operation"], k["file_write"]["diff"]) for k in kids] == [
        ("edit", "pa"),
        ("edit", "pb"),
    ]
    v1 = [
        {
            "filePath": "/w/a.py",
            "relativePath": "a.py",
            "type": "add",
            "diff": "da",
            "additions": 1,
            "deletions": 0,
        },
        {
            "filePath": "/w/b.py",
            "relativePath": "b.py",
            "type": "update",
            "diff": "db",
            "additions": 1,
            "deletions": 1,
        },
    ]
    kids = _canon("apply_patch", {"patchText": patch}, metadata={"files": v1})["multi"]["actions"]
    assert kids[0]["file_write"]["operation"] == "create"
    assert kids[1]["file_write"]["diff"] == "db"
    assert "operation" not in _canon("write", {"path": "a", "content": ""})["file_write"]
    over = _canon("write", {"filePath": "/w/a", "content": ""}, metadata={"exists": True})
    assert over["file_write"]["operation"] == "edit"
    results = [{"diff": "d1", "filediff": {"additions": 2, "deletions": 1}}] * 2
    multi = _canon("multiedit", {"filePath": "/w/a", "edits": []}, metadata={"results": results})
    assert multi["file_write"]["lines_added"] == 4
    huge = f"*** Begin Patch\n*** Update File: a\n@@ -1,{'9' * 5000} +1 @@\n-x\n+y\n*** End Patch"
    normalize_opencode_action("patch", {"patchText": huge}, cwd="/w")


def test_subagent_and_mcp_identity() -> None:
    args = {"agent": "explore", "description": "d", "prompt": "p"}
    for text in (
        "Subagent failed (sessionID: ses_kid): boom",
        '<subagent sessionID="ses_kid" state="completed">',
        '<task id="ses_kid" state="completed">',
        "task_id: ses_kid (for resuming to continue this task if needed)",
    ):
        sub = _canon("subagent", args, output_text=text, session_id="ses_root")["subagent"]
        assert sub["trajectory_id"] == "ses_kid"
    mcp = _canon("my_srv_get", {}, metadata={"mcpApp": {"server": "my.srv"}})
    assert mcp == {"type": "mcp_tool", "mcp": {"server_name": "my.srv", "tool_name": "get"}}


def test_match_change_and_write_result_regression() -> None:
    patch = "*** Begin Patch\n*** Update File: src/b.py\n@@\n-x\n+y\n*** End Patch"
    files = [
        {"file": "test/b.py", "patch": "p_test", "additions": 1, "deletions": 0},
        {"file": "src/b.py", "patch": "p_src", "additions": 2, "deletions": 1},
    ]
    fw = _canon("patch", {"patchText": patch}, metadata={"files": files})["file_write"]
    assert (fw["diff"], fw["lines_added"]) == ("p_src", 2)
    no_match = [
        {"file": "test/b.py", "patch": "p_test", "additions": 1, "deletions": 0},
        {"file": "other.py", "patch": "p_other", "additions": 1, "deletions": 0},
    ]
    other = _canon("patch", {"patchText": patch}, metadata={"files": no_match})["file_write"]
    assert other["diff"] == "@@\n-x\n+y"
    wrote = _canon(
        "write", {"path": "a.py", "content": "x"}, output_text="Wrote file successfully."
    )
    assert wrote["file_write"]["operation"] == "edit"
    created = _canon(
        "write", {"path": "a.py", "content": "x"}, output_text="Created file successfully."
    )
    assert created["file_write"]["operation"] == "create"

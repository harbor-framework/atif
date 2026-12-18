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

"""Normalization, ID resolution, media, and metric helper tests for Claude Code."""

from __future__ import annotations

import json

from atif.adapters.claude_code import norm as cc_norm
from atif.adapters.claude_code.norm import looks_like_claude_code


def test_coerce_and_looks_like_claude_code_variants() -> None:
    msg_doc = {"messages": [{"type": "user", "message": {"role": "user", "content": "hi"}}]}
    entries, meta = cc_norm.coerce_claude_entries(json.dumps(msg_doc))
    assert len(entries) == 1 and "messages" in meta

    single_entry, single_meta = cc_norm.coerce_claude_entries(
        {"type": "user", "message": {"role": "user", "content": "one"}}
    )
    assert len(single_entry) == 1 and single_meta == {}
    assert cc_norm.coerce_claude_entries({"unrelated": True}) == ([], {"unrelated": True})

    assert looks_like_claude_code(
        {"model": "claude-sonnet-4-6", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert not looks_like_claude_code({"model": "claude-sonnet-4-6", "messages": []})
    assert looks_like_claude_code(
        [{"type": "assistant", "message": {"role": "assistant", "model": "claude-3-7"}}]
    )
    assert looks_like_claude_code(
        [{"type": "assistant", "message": {"content": [{"type": "tool_use"}]}}]
    )
    assert looks_like_claude_code(
        [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}}]
    )
    assert not looks_like_claude_code(b"\xff\xfe")
    assert not looks_like_claude_code([{"type": "custom", "message": {}}])


def test_subagent_detection_and_id_resolution_paths() -> None:
    is_sub, aid, psid = cc_norm.detect_subagent(
        "/tmp/agent-helper42.jsonl", [{"type": "user", "message": {"content": "hi"}}]
    )
    assert (is_sub, aid, psid) == (True, "helper42", "")

    is_sub2, aid2, psid2 = cc_norm.detect_subagent(
        "nested.jsonl",
        [
            {"type": "user", "isSidechain": True, "agentId": "sub9", "sessionId": "parent-99"},
            {"type": "assistant", "isSidechain": True},
        ],
    )
    assert (is_sub2, aid2, psid2) == (True, "sub9", "parent-99")

    uid = "12345678-1234-4123-8123-123456789abc"
    sid_file, tid_file, _, _ = cc_norm.resolve_session_and_trajectory_ids(
        session_id="",
        trajectory_id="",
        filename=f"/logs/{uid}.jsonl",
        entries=[{"type": "user"}],
        top_meta={},
        raw_data="seed",
    )
    assert (sid_file, tid_file) == (uid, uid)

    sid_entry, tid_sub, is_sidechain, psid_entry = cc_norm.resolve_session_and_trajectory_ids(
        session_id="",
        trajectory_id="",
        filename="plain.jsonl",
        entries=[{"type": "user", "isSidechain": True, "sessionId": "main-sid"}],
        top_meta={},
        raw_data="sub-seed",
    )
    assert is_sidechain is True
    assert sid_entry == "main-sid"
    assert tid_sub.startswith("main-sid#sub-")
    assert psid_entry == "main-sid"

    sid_fb, tid_exp, _, _ = cc_norm.resolve_session_and_trajectory_ids(
        session_id="",
        trajectory_id="explicit-tid",
        filename="plain.jsonl",
        entries=[],
        top_meta={},
        raw_data="fallback-seed",
    )
    assert sid_fb.startswith("claude-") and tid_exp == "explicit-tid"


def test_norm_metrics_stop_reason_media_and_exit_code_helpers() -> None:
    assert cc_norm.anthropic_step_metrics({}, {}) is None
    with_cost = cc_norm.anthropic_step_metrics(
        {"costUSD": 0.025},
        {"usage": {"input_tokens": 10, "output_tokens": 5}},
    )
    assert with_cost == {
        "input_tokens": 10,
        "output_tokens": 5,
        "cost_usd": 0.025,
        "cost_source": "reported",
    }
    bool_cost = cc_norm.anthropic_step_metrics({"costUSD": True}, {"usage": {"input_tokens": 1}})
    assert bool_cost == {"input_tokens": 1, "output_tokens": 0}

    assert cc_norm.map_anthropic_stop_reason("end_turn", True) == "errored"
    assert cc_norm.map_anthropic_stop_reason("   ", False) is None
    assert cc_norm.map_anthropic_stop_reason("max_tokens", False) == "max_tokens"
    assert cc_norm.map_anthropic_stop_reason("refusal", False) == "refused"
    assert cc_norm.map_anthropic_stop_reason("pause_turn", False) == "pause_turn"

    assert cc_norm.convert_media_block({"type": "image", "source": "bad"}) is None
    assert cc_norm.convert_media_block(
        {"type": "image", "source": {"type": "url", "url": "https://example.invalid/x.png"}}
    ) == {"source": {"media_type": "image/png", "uri": "https://example.invalid/x.png"}}
    doc_b64 = cc_norm.convert_media_block(
        {"type": "document", "source": {"type": "base64", "data": "SGk="}}
    )
    assert doc_b64 == {
        "source": {
            "media_type": "application/pdf",
            "uri": "data:application/pdf;base64,SGk=",
            "size_bytes": 2,
        }
    }
    assert cc_norm.convert_media_block(
        {"type": "image", "source": {"type": "file", "path": "/tmp/img.png"}}
    ) == {"source": {"media_type": "image/png", "uri": "/tmp/img.png"}}

    assert cc_norm.tool_result_to_content_parts(None) == ([], "")
    assert cc_norm.tool_result_to_content_parts({"k": 1}) == ([{"data": {"k": 1}}], '{"k": 1}')
    assert cc_norm.tool_result_to_content_parts(99) == ([{"text": "99"}], "99")
    parts, flat = cc_norm.tool_result_to_content_parts(
        [
            "plain",
            7,
            {"type": "image", "source": {"type": "url", "url": "https://example.invalid/y.png"}},
            {"type": "text", "text": "line2"},
            {"raw": True},
        ]
    )
    assert len(parts) == 5 and "plain" in flat and "line2" in flat

    assert (
        cc_norm.extract_exit_code_from_tool_result({"toolUseResult": {"exitCode": True}}, "")
        is None
    )
    assert cc_norm.extract_exit_code_from_tool_result({"toolUseResult": {"returnCode": 5}}, "") == 5
    assert cc_norm.extract_exit_code_from_tool_result({}, "Done\nExit code: 127") == 127

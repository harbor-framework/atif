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

"""Regression tests for strict validation, Codex/Claude edge cases, discovery, and plugins."""

from __future__ import annotations

import copy
import io
import json
from collections import deque
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, ClassVar

import pytest

import atif
from atif import Finding, adapters, consolidate
from atif.adapters._common import canonicalize_action, consolidate_events
from atif.adapters._common._helpers import parse_codex_apply_patch
from atif.adapters._common.canonical_skill_helpers import (
    canon_resource_discovery,
    extract_otel_skill_slug,
    extract_prefixed_skill_tool,
)
from atif.adapters.claude_code.events import build_compact_boundary_step
from atif.adapters.claude_code.norm import looks_like_claude_code
from atif.adapters.claude_code.translator import (
    translate_claude_code,
    translate_claude_code_to_atif_events,
)
from atif.adapters.codex.steps import build_chat_tool_action
from atif.adapters.codex.translator import translate_codex, translate_codex_to_atif_events
from atif.errors import AtifDecodeError, UnsupportedFormatError
from atif.findings import Severity
from atif.v2 import AtifTrajectoriesDocument, CanonicalAction, EventRecord, TrajectoryWithSteps

from ._compat import validate_events_strict, validate_trajectories_document_strict


def test_canonical_omits_invalid_line_numbers_and_empty_required_fields() -> None:
    fr_zero = canonicalize_action("Read", {"file_path": "a.py", "offset": 0, "EndLine": -3})
    assert fr_zero is not None
    assert fr_zero["file_read"]["path"] == "a.py"
    assert "line_start" not in fr_zero["file_read"]
    assert "line_end" not in fr_zero["file_read"]
    CanonicalAction.model_validate(fr_zero)

    fr_bad = canonicalize_action("Read", {"file_path": "a.py", "offset": "not-a-number"})
    assert fr_bad is not None
    assert "line_start" not in fr_bad["file_read"]

    fr_valid = canonicalize_action("Read", {"file_path": "a.py", "offset": 1, "EndLine": 10})
    assert fr_valid is not None
    assert fr_valid["file_read"]["line_start"] == 1
    assert fr_valid["file_read"]["line_end"] == 10

    assert canonicalize_action("Read", {}) is None
    assert canonicalize_action("Write", {"content": "hello"}) is None
    assert canonicalize_action("edit_file", {"path": "", "changes": []}) is None
    assert canonicalize_action("move_file", {"source": "a.py"}) is None
    assert canonicalize_action("delete_file", {}) is None
    assert canonicalize_action("send_input", {"input": "y\n"}) is None
    assert canonicalize_action("TaskStatus", {}) is None
    assert canonicalize_action("TaskStop", {"task_id": "   "}) is None
    assert canonicalize_action("WebFetch", {}) is None

    skill_empty = canonicalize_action("Skill", {})
    assert skill_empty is not None
    assert skill_empty["skill_activate"]["skill_name"] == "unknown"
    CanonicalAction.model_validate(skill_empty)

    rd = canon_resource_discovery("search_tools", {"query": "deploy", "types": [1, "skill"]})
    assert rd["resource_discovery"]["types"] == ["1", "skill"]
    CanonicalAction.model_validate(rd)

    # Codex exec --json file_change with changes: [] must still validate cleanly.
    stream = "\n".join(
        json.dumps(x)
        for x in [
            {"type": "thread.started", "thread_id": "fc-empty-1"},
            {
                "type": "item.completed",
                "timestamp": "2026-10-30T10:00:00Z",
                "item": {"id": "fc1", "type": "file_change", "changes": []},
            },
        ]
    )
    events = translate_codex_to_atif_events(stream)
    validate_events_strict(events)


def test_claude_compaction_tokens_before_guards_invalid_values() -> None:
    neg = build_compact_boundary_step(
        {"compactMetadata": {"trigger": "auto", "preTokens": -10}},
        "2026-10-30T10:00:00Z",
        end_event_id=None,
    )
    assert "tokens_before" not in neg["compaction"]

    bad = build_compact_boundary_step(
        {"compactMetadata": {"trigger": "auto", "preTokens": "oops"}},
        "2026-10-30T10:00:00Z",
        end_event_id=None,
    )
    assert "tokens_before" not in bad["compaction"]

    ok = build_compact_boundary_step(
        {"compactMetadata": {"trigger": "auto", "preTokens": 0}},
        "2026-10-30T10:00:00Z",
        end_event_id=None,
    )
    assert ok["compaction"]["tokens_before"] == 0


def test_codex_orphan_approval_backfills_name_and_consolidates_cleanly() -> None:
    rollout = "\n".join(
        json.dumps(x)
        for x in [
            {
                "timestamp": "2026-10-30T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": "cx-appr-1"},
            },
            {
                "timestamp": "2026-10-30T10:00:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "exec_approval_decision",
                    "call_id": "call-orphan-1",
                    "decision": "denied",
                },
            },
        ]
    )
    events = translate_codex_to_atif_events(rollout)
    validate_events_strict(events)
    findings: list[Finding] = []
    doc = consolidate([EventRecord.model_validate(e) for e in events], on_finding=findings.append)
    assert not [f for f in findings if f.severity == Severity.ERROR]
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 1
    assert actions[0].name == "tool_approval"
    assert actions[0].approval is not None


def test_codex_late_r9_patch_after_rollback_does_not_mutate_prior_turn() -> None:
    rollout = "\n".join(
        json.dumps(x)
        for x in [
            {
                "timestamp": "2026-10-30T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": "cx-rb-r9"},
            },
            {
                "timestamp": "2026-10-30T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "turn 1"}],
                },
            },
            {
                "timestamp": "2026-10-30T10:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "answer 1"}],
                },
            },
            {
                "timestamp": "2026-10-30T10:00:03Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 10, "output_tokens": 5}},
                },
            },
            {
                "timestamp": "2026-10-30T10:00:04Z",
                "type": "event_msg",
                "payload": {"type": "task_complete"},
            },
            {
                "timestamp": "2026-10-30T10:00:05Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "turn 2 bad"}],
                },
            },
            {
                "timestamp": "2026-10-30T10:00:06Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "partial 2"}],
                },
            },
            {
                "timestamp": "2026-10-30T10:00:07Z",
                "type": "event_msg",
                "payload": {"type": "thread_rolled_back", "num_turns": 1},
            },
            {
                "timestamp": "2026-10-30T10:00:08Z",
                "type": "event_msg",
                "payload": {"type": "turn_aborted"},
            },
            {
                "timestamp": "2026-10-30T10:00:09Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 999, "output_tokens": 888}},
                },
            },
            {
                "timestamp": "2026-10-30T10:00:10Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "turn 2 retry"}],
                },
            },
        ]
    )
    events = translate_codex_to_atif_events(rollout)
    validate_events_strict(events)
    doc = translate_codex(rollout)
    assert isinstance(doc, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(doc)
    agent_steps = [s for s in doc.trajectories[0].steps if s.source == "agent"]
    assert len(agent_steps) == 1
    assert agent_steps[0].stop_reason == "completed"
    assert agent_steps[0].metrics is not None
    assert agent_steps[0].metrics.input_tokens == 10
    assert agent_steps[0].metrics.output_tokens == 5


def test_codex_web_search_dedups_anonymous_and_preserves_start_time() -> None:
    exec_stream = "\n".join(
        json.dumps(x)
        for x in [
            {"type": "thread.started", "thread_id": "ws-exec-1"},
            {
                "type": "item.started",
                "timestamp": "2026-10-30T10:00:01Z",
                "item": {"type": "web_search", "query": "atif v2"},
            },
            {
                "type": "item.completed",
                "timestamp": "2026-10-30T10:00:04Z",
                "item": {"type": "web_search", "query": "atif v2"},
            },
            {
                "type": "item.started",
                "timestamp": "2026-10-30T10:00:05Z",
                "item": {"id": "ws-named", "type": "web_search", "query": "harbor"},
            },
            {
                "type": "item.completed",
                "timestamp": "2026-10-30T10:00:09Z",
                "item": {"id": "ws-named", "type": "web_search", "query": "harbor"},
            },
        ]
    )
    doc = translate_codex(exec_stream)
    assert isinstance(doc, AtifTrajectoriesDocument)
    validate_trajectories_document_strict(doc)
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 2
    assert actions[0].start_time == "2026-10-30T10:00:01Z"
    assert actions[0].end_time == "2026-10-30T10:00:04Z"
    assert actions[1].action_id == "ws-named"
    assert actions[1].start_time == "2026-10-30T10:00:05Z"
    assert actions[1].end_time == "2026-10-30T10:00:09Z"


def test_looks_like_claude_code_rejects_non_claude_docs_with_claude_model() -> None:
    assert not looks_like_claude_code(
        {"schema_version": "ATIF-v1.6", "model": "claude-sonnet-4-5", "steps": []}
    )
    assert not looks_like_claude_code(
        {"session": {"id": "s1"}, "model": "claude-sonnet-4-5", "items": [{"type": "message"}]}
    )
    assert not looks_like_claude_code({"model": "claude-sonnet-4-5", "foo": "bar"})
    assert not looks_like_claude_code(
        {
            "model": "claude-sonnet-4-5",
            "messages": [
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "ls"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            ],
        }
    )


def test_discovery_dedup_normalization_and_no_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cc_proj = tmp_path / "projects"
    cc_proj.mkdir()
    cc_file = cc_proj / "cc.jsonl"
    cc_file.write_text(
        json.dumps({"type": "user", "sessionId": "s1", "message": {"role": "user", "content": "x"}})
        + "\n",
        encoding="utf-8",
    )
    cx_file = cc_proj / "cx.jsonl"
    cx_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "cx-1"}}) + "\n",
        encoding="utf-8",
    )

    # agent=None with explicit roots detects each file once without duplicating across agents.
    found_all = adapters.discover_sessions(roots=(tmp_path, tmp_path))
    assert {(s.agent, s.path) for s in found_all} == {
        ("claude-code", cc_file),
        ("codex", cx_file),
    }
    assert len(found_all) == 2

    # Underscore agent name normalizes cleanly for both existing_log_roots and discover_sessions.
    monkeypatch.setattr(
        adapters.ClaudeCodeAdapter, "default_locations", (str(tmp_path), str(tmp_path))
    )
    adapters.reset_registry_cache()
    try:
        assert adapters.existing_log_roots("claude_code") == [tmp_path]
        found_cc = adapters.discover_sessions("claude_code", roots=(tmp_path,))
        assert len(found_cc) == 2
        assert all(s.agent == "claude-code" for s in found_cc)
    finally:
        adapters.reset_registry_cache()


def test_plugin_version_isolation_and_hint_immutability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _custom_convert(stream: BinaryIO, options: adapters.ConvertOptions) -> list[dict[str, Any]]:
        del stream, options
        return [
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"title": "hi"},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "trajectory": {"agent": {"name": "custom"}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "user", "content": [{"text": "hello"}]},
                },
            },
        ]

    shared_events = _custom_convert(io.BytesIO(b""), adapters.ConvertOptions())
    original_snapshot = copy.deepcopy(shared_events)

    class _InstanceAdapter:
        format: ClassVar[str] = "inst-agent"
        info: ClassVar[adapters.AdapterInfo] = adapters.AdapterInfo(
            format="inst-agent", label="Inst", version="1.2.3", source="plugin"
        )

        def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
            del sample, filename
            return False

        def iter_events(
            self, stream: BinaryIO, *, options: adapters.ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del stream, options
            return iter(shared_events)

        def import_stream(
            self,
            source: BinaryIO,
            destination: BinaryIO,
            *,
            options: adapters.ConvertOptions | None = None,
        ) -> adapters.ConvertResult:
            return adapters.write_event_stream(
                destination, self.iter_events(source, options=options), options=options
            )

    broken_loaded = False

    class _FakeEP:
        def __init__(self, name: str, value: str, loader: Any, version: str = "2.5.0") -> None:
            self.name = name
            self.value = value
            self._loader = loader
            self.dist = SimpleNamespace(version=version)

        def load(self) -> Any:
            return self._loader()

    def _boom() -> Any:
        nonlocal broken_loaded
        broken_loaded = True
        raise RuntimeError("boom")

    eps = (
        _FakeEP("aaa-broken", "broken_pkg:bad", _boom),
        _FakeEP("ext-fn", "atif.adapters_extra:convert", lambda: _custom_convert, version="3.1.4"),
        _FakeEP("inst-agent", "inst_pkg:Adapter", _InstanceAdapter, version="1.2.3"),
    )
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": eps if group == adapters.ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    try:
        # list_adapters() never calls ep.load() on third-party plugins.
        listed = {a.name: a for a in adapters.list_adapters()}
        assert not broken_loaded
        assert listed["aaa-broken"].source == "plugin"
        assert listed["ext-fn"].version == "3.1.4"

        # get_adapter() propagates plugin load errors instead of masking them.
        with pytest.raises(RuntimeError, match="boom"):
            adapters.get_adapter("aaa-broken")
        assert broken_loaded

        # Callable plugin version propagates from dist.version and non-builtin prefix is preserved.
        assert adapters.get_adapter("ext-fn").info.version == "3.1.4"

        # Plugin adapter instances are returned unwrapped (preserving isinstance).
        inst = adapters.get_adapter("inst-agent")
        assert isinstance(inst, _InstanceAdapter)
        assert adapters.get_adapter("inst-agent") is inst

        # Adapter instances receive hints without mutating returned dicts or adding nameless agent.
        out = list(
            adapters.iter_events_bytes(
                "payload",
                from_format="inst-agent",
                options=adapters.ConvertOptions(model="gemini-4-neon", agent_version="0.9"),
            )
        )
        assert shared_events == original_snapshot
        assert "agent" not in out[0]["event"]["trajectory"]
        assert out[1]["event"]["trajectory"]["agent"]["model"] == {"name": "gemini-4-neon"}
        assert out[1]["event"]["trajectory"]["agent"]["version"] == "0.9"
    finally:
        monkeypatch.setattr(metadata, "entry_points", lambda *, group="": ())
        adapters.reset_registry_cache()

    # Line 2 > 64 KiB after a short non-identifying line 1 is read completely for detection.
    big_jsonl = tmp_path / "line2_big.jsonl"
    pad = "x" * 70_000
    big_jsonl.write_text(
        '{"note":"header"}\n'
        + json.dumps(
            {
                "type": "user",
                "sessionId": "s-big",
                "message": {"role": "user", "content": pad},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert adapters.detect_adapter(big_jsonl) == "claude-code"

    # Unrecognized Path fails fast during detect without calling Path.read_bytes.
    unknown_file = tmp_path / "unknown.jsonl"
    unknown_file.write_text('{"unrelated": 1}\n', encoding="utf-8")
    monkeypatch.setattr(
        Path, "read_bytes", lambda _self: (_ for _ in ()).throw(AssertionError("read full file"))
    )
    with pytest.raises(UnsupportedFormatError):
        adapters.iter_events(unknown_file)


def test_apply_patch_end_markers_diff_counts_nan_and_chat_empty_output() -> None:
    patch = (
        "*** Begin Patch\n"
        "*** Update File: doc.md\n"
        "@@\n"
        "----\n"
        "+++\n"
        "*** End of File\n"
        "*** End Patch\n"
        "+should-be-ignored\n"
    )
    parsed = parse_codex_apply_patch(patch)
    assert parsed is not None
    fw = parsed["file_write"]
    assert "should-be-ignored" not in fw["diff"]
    assert "*** End of File" not in fw["diff"]
    assert fw["lines_added"] == 1
    assert fw["lines_deleted"] == 1

    with pytest.raises(AtifDecodeError):
        consolidate_events(
            [
                {
                    "type": "event",
                    "trajectory_id": "t1",
                    "event": {
                        "event_id": "e1",
                        "timestamp": "2026-10-30T10:00:00Z",
                        "step": {"source": "agent", "metrics": {"cost_usd": float("nan")}},
                    },
                }
            ]
        )

    act = build_chat_tool_action(
        "2026-10-30T10:00:00Z",
        "",
        {"tool_call_id": "c1", "name": "noop"},
        lambda: "call-1",
        pending_chat_calls=deque(),
        known_call_ids={"c1"},
    )
    assert "output" not in act

    # Return types match annotations for translate_claude_code / translate_codex.
    cc_line = json.dumps(
        {
            "type": "user",
            "sessionId": "s-ret",
            "timestamp": "2026-10-30T10:00:00Z",
            "message": {"role": "user", "content": "hi"},
        }
    )
    assert isinstance(translate_claude_code(cc_line, bundle=True), AtifTrajectoriesDocument)
    assert isinstance(translate_claude_code(cc_line, bundle=False), TrajectoryWithSteps)
    assert isinstance(atif.adapters.load_bytes(cc_line), AtifTrajectoriesDocument)


def test_codex_displaced_action_update_does_not_taint_later_turn_and_branch_ts() -> None:
    rb1_ts = "2026-10-10T11:00:03Z"
    late_out_ts = "2026-10-10T11:00:04Z"
    records: list[dict[str, Any]] = [
        {"timestamp": "2026-10-10T11:00:00Z", "type": "session_meta", "payload": {"id": "cx-rb"}},
        {
            "timestamp": "2026-10-10T11:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 1"},
        },
        {
            "timestamp": "2026-10-10T11:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "c1",
                "name": "read_file",
                "arguments": '{"path": "a.py"}',
            },
        },
        {
            "timestamp": rb1_ts,
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": late_out_ts,
            "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": "c1", "output": "late-res"},
        },
        {
            "timestamp": "2026-10-10T11:00:05Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 2"},
        },
        {
            "timestamp": "2026-10-10T11:00:06Z",
            "type": "event_msg",
            "payload": {"type": "thread_rolled_back", "num_turns": 1},
        },
        {
            "timestamp": "2026-10-10T11:00:07Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "turn 3"},
        },
    ]
    evs = translate_codex_to_atif_events(records)
    for ev in evs:
        EventRecord.model_validate(ev)
    standalone_branch = next(e for e in evs if "branch" in e["event"] and "step" not in e["event"])
    assert standalone_branch["event"]["timestamp"] == rb1_ts

    doc = AtifTrajectoriesDocument.model_validate(translate_codex(records))
    trunk = doc.trajectories[0]
    assert [s.message_text for s in trunk.steps] == ["turn 3"]
    assert [a.action_id for s in trunk.steps for a in (s.actions or [])] == []


def test_clean_skill_slug_rejects_dot_segments_and_parses_skill_dir() -> None:
    assert extract_otel_skill_slug({"gen_ai.skill.name": "./SKILL.md"}) is None
    assert extract_prefixed_skill_tool("skill:../SKILL.md") is None
    assert extract_otel_skill_slug({"gen_ai.skill.name": ".."}) is None
    assert extract_otel_skill_slug({"gen_ai.skill.name": "skills/deploy/SKILL.md"}) == "deploy"
    ref_canon = canonicalize_action(
        "read_skill_reference",
        {"skill": "./SKILL.md", "path": "skills/deploy/references/guide.md"},
    )
    assert ref_canon == {
        "type": "skill_reference",
        "skill_reference": {"skill_name": "deploy", "path": "skills/deploy/references/guide.md"},
    }
    act_canon = canonicalize_action(
        "load_skill",
        {"path": "./SKILL.md"},
        extra_attrs={"gen_ai.skill.name": "deploy"},
    )
    assert act_canon == {"type": "skill_activate", "skill_activate": {"skill_name": "deploy"}}
    assert canonicalize_action(
        "read_skill_reference",
        {"skill": "skills", "path": "skills/deploy/references/guide.md"},
    ) == {
        "type": "skill_reference",
        "skill_reference": {"skill_name": "deploy", "path": "skills/deploy/references/guide.md"},
    }
    assert canonicalize_action(
        "load_skill",
        {"path": "."},
        extra_attrs={"gen_ai.skill.name": "deploy"},
    ) == {"type": "skill_activate", "skill_activate": {"skill_name": "deploy"}}


def _cc_provider_entry(
    uid: str,
    role: str,
    *,
    model: str | None = None,
    provider: str | None = None,
    stop_reason: str | None = None,
    content: str = "msg",
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": role, "content": content}
    if model is not None:
        msg["model"] = model
    if provider is not None:
        msg["provider"] = provider
    if stop_reason is not None:
        msg["stop_reason"] = stop_reason
    return {"uuid": uid, "type": role, "timestamp": "2026-10-10T10:00:00Z", "message": msg}


def test_claude_code_per_entry_provider_does_not_overwrite_session_or_inference() -> None:
    evs_vertex = translate_claude_code_to_atif_events(
        {
            "provider": "vertex",
            "messages": [
                _cc_provider_entry("a1", "assistant", model="gpt-4o", provider="openai"),
                _cc_provider_entry("a2", "assistant", model="claude-sonnet-4-6"),
            ],
        },
        session_id="cc-vtx",
    )
    for ev in evs_vertex:
        EventRecord.model_validate(ev)
    step_models_vtx = [
        e["event"]["step"]["model"]
        for e in evs_vertex
        if e["event"].get("step", {}).get("source") == "agent"
    ]
    assert step_models_vtx == [
        {"name": "gpt-4o", "provider": "openai"},
        {"name": "claude-sonnet-4-6", "provider": "vertex"},
    ]

    evs_inf = translate_claude_code_to_atif_events(
        [
            _cc_provider_entry("a1", "assistant", model="gpt-4o", provider="openai"),
            _cc_provider_entry("a2", "assistant", model="claude-sonnet-4-6"),
        ],
        session_id="cc-inf2",
    )
    step_models_inf = [
        e["event"]["step"]["model"]
        for e in evs_inf
        if e["event"].get("step", {}).get("source") == "agent"
    ]
    assert step_models_inf == [
        {"name": "gpt-4o", "provider": "openai"},
        {"name": "claude-sonnet-4-6", "provider": "anthropic"},
    ]

    evs_same = translate_claude_code_to_atif_events(
        {
            "provider": "bedrock",
            "messages": [
                _cc_provider_entry("a1", "assistant", model="claude-sonnet-4-6"),
                _cc_provider_entry("a2", "assistant", model="claude-sonnet-4-6", provider="vertex"),
                _cc_provider_entry("a3", "assistant", model="claude-sonnet-4-6"),
            ],
        },
        session_id="cc-same",
    )
    for ev in evs_same:
        EventRecord.model_validate(ev)
    assert [
        e["event"]["step"]["model"]["provider"]
        for e in evs_same
        if e["event"].get("step", {}).get("source") == "agent"
    ] == ["bedrock", "vertex", "bedrock"]
    same_doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(
            {
                "provider": "bedrock",
                "messages": [
                    _cc_provider_entry("a1", "assistant", model="claude-sonnet-4-6"),
                    _cc_provider_entry(
                        "a2", "assistant", model="claude-sonnet-4-6", provider="vertex"
                    ),
                    _cc_provider_entry("a3", "assistant", model="claude-sonnet-4-6"),
                ],
            },
            session_id="cc-same",
        )
    )
    same_agent = same_doc.trajectories[0].trajectory.agent
    assert same_agent is not None and same_agent.model is not None
    assert same_agent.model.provider == "bedrock"


def test_claude_code_providerless_switch_and_empty_model_provider_noop() -> None:
    doc = AtifTrajectoriesDocument.model_validate(
        translate_claude_code(
            [
                _cc_provider_entry(
                    "a1", "assistant", model="claude-sonnet-4-6", stop_reason="end_turn"
                ),
                _cc_provider_entry("a2", "assistant", model="gpt-4o", stop_reason="end_turn"),
            ],
            session_id="cc-pl",
        )
    )
    traj_model = (
        doc.trajectories[0].trajectory.agent.model if doc.trajectories[0].trajectory.agent else None
    )
    assert traj_model is not None
    assert traj_model.name == "claude-sonnet-4-6"
    assert traj_model.provider == "anthropic"
    step2 = doc.trajectories[0].steps[1]
    assert step2.model is not None and step2.model.name == "gpt-4o" and step2.model.provider is None

    evs_noop = translate_claude_code_to_atif_events(
        [
            _cc_provider_entry("u1", "user", content="hi"),
            _cc_provider_entry("u2", "user", provider="bedrock", content="still hi"),
        ],
        session_id="cc-noop",
    )
    traj_evs = [e for e in evs_noop if "trajectory" in e["event"]]
    assert len(traj_evs) == 1

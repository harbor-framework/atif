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

"""Tests for the ATIF adapter interface, plugin discovery, and built-in adapters."""

from __future__ import annotations

import io
import json
import tomllib
import typing
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, ClassVar

import pytest

import atif
from atif import adapters
from atif.adapters._common import EPOCH_ISO, make_atif_event
from atif.adapters.claude_code.translator import ClaudeCodeTranslator
from atif.errors import AmbiguousAdapterError, UnsupportedFormatError
from atif.findings import Severity
from atif.normalization import (
    ActionNormalizer,
    ActionNormalizerChain,
    BuiltinActionNormalizer,
    NoopActionNormalizer,
)
from atif.v2.documents import AtifTrajectoriesDocument

FIXTURES = Path(__file__).parent / "fixtures"
PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


@pytest.fixture(autouse=True)
def _reset_adapter_registry() -> Generator[None, None, None]:
    adapters.reset_registry_cache()
    try:
        yield
    finally:
        adapters.reset_registry_cache()


@pytest.mark.parametrize(
    ("agent", "fixture_rel"),
    [
        ("claude-code", "claude_code/minimal.jsonl"),
        ("codex", "codex/minimal.jsonl"),
        ("cursor", "cursor/minimal.jsonl"),
        ("antigravity", "antigravity/minimal.jsonl"),
    ],
)
def test_fixture_roundtrip_and_strict_validation(
    tmp_path: Path, agent: str, fixture_rel: str
) -> None:
    """Fixtures detect cleanly, emit valid ``.atif-e.jsonl``, and consolidate cleanly."""
    fixture = FIXTURES / fixture_rel
    assert adapters.detect_adapter(fixture) == agent

    events = list(adapters.iter_events(fixture))
    assert events

    ev_path = tmp_path / f"{agent}.atif-e.jsonl"
    with atif.EventWriter(
        ev_path,
        auto_seq=False,
        extensions=adapters.adapter_meta_extensions(agent),
    ) as writer:
        for rec in events:
            writer.write(rec)

    ev_findings = atif.validate(ev_path)
    ev_errors = [f for f in ev_findings if f.severity == Severity.ERROR]
    assert ev_errors == [], ev_errors

    doc = adapters.convert(fixture)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.extensions == {
        adapters.ADAPTER_EXTENSION_NAMESPACE: {
            "name": agent,
            "version": atif.__version__,
        }
    }
    assert len(doc.trajectories) == 1
    assert len(doc.trajectories[0].steps) >= 3

    traj_path = tmp_path / f"{agent}.atif.jsonl"
    atif.dump(doc, traj_path)
    traj_findings = atif.validate(traj_path)
    traj_errors = [f for f in traj_findings if f.severity == Severity.ERROR]
    assert traj_errors == [], traj_errors


def test_plugin_entry_point_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Third-party callables registered under ``atif.adapters`` receive ``(stream, options)``."""
    seen_opts: list[adapters.ConvertOptions] = []

    def _custom_convert(stream: BinaryIO, options: adapters.ConvertOptions) -> list[dict[str, Any]]:
        assert stream.read() == b"{}"
        seen_opts.append(options)
        return [
            {
                "type": "event",
                "trajectory_id": "t-plugin",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"agent": {"name": "terminus-2"}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t-plugin",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "hello"}]},
                },
            },
        ]

    class _FakeEP:
        name = "terminus-2"
        value = "example_pkg.adapter:convert"
        dist = SimpleNamespace(version="2.3.4")

        def load(self) -> Any:
            return _custom_convert

    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (_FakeEP(),) if group == adapters.ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    names = {a.name for a in adapters.list_adapters()}
    assert "terminus-2" in names
    assert "claude-code" in names

    opts = adapters.ConvertOptions(model="gemini-4-neon", adapter_options={"flag": True})
    events = list(adapters.iter_events_bytes("{}", agent="terminus_2", options=opts))
    assert events[0]["event"]["trajectory"]["agent"]["model"] == {"name": "gemini-4-neon"}
    assert seen_opts[-1].adapter_options == {"flag": True}

    doc = adapters.convert_bytes("{}", agent="terminus_2")
    assert doc.meta.extensions == {
        adapters.ADAPTER_EXTENSION_NAMESPACE: {
            "name": "terminus-2",
            "version": "2.3.4",
        }
    }


def test_unknown_adapter_and_undetectable_input_raise() -> None:
    with pytest.raises(UnsupportedFormatError):
        adapters.get_adapter("does-not-exist")
    with pytest.raises(UnsupportedFormatError):
        adapters.get_session_store("does-not-exist")
    with pytest.raises(UnsupportedFormatError):
        adapters.iter_events_bytes("not a known harness log")


def test_entry_points_registered_in_package_metadata() -> None:
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    ep_groups = pyproject["project"]["entry-points"]
    assert {"antigravity", "claude-code", "codex", "cursor"} <= set(
        ep_groups[adapters.ENTRY_POINT_GROUP]
    )
    assert {"antigravity", "claude-code", "codex", "cursor"} <= set(
        ep_groups[adapters.STORE_ENTRY_POINT_GROUP]
    )

    for name in ("antigravity", "claude-code", "codex", "cursor"):
        adapter = adapters.get_adapter(name)
        assert isinstance(adapter, adapters.StreamAdapter)
        assert adapter.info.name == name
        assert adapter.info.source == "builtin"
        assert adapters.get_adapter(name) is adapter

        store = adapters.get_session_store(name)
        assert isinstance(store, adapters.SessionStore)
        assert store.info == adapter.info
        assert store.default_locations

    listed = {a.name: a for a in adapters.list_adapters()}
    assert adapters.AntigravityAdapter.info == listed["antigravity"]
    assert adapters.ClaudeCodeAdapter.info == listed["claude-code"]
    assert adapters.CodexAdapter.info == listed["codex"]
    assert {
        "AntigravityAdapter",
        "AntigravityStore",
        "ClaudeCodeAdapter",
        "ClaudeCodeStore",
        "CodexAdapter",
        "CodexStore",
        "CursorAdapter",
        "CursorStore",
    } <= set(adapters.__all__)
    assert {
        "ClaudeCodeAdapter",
        "ClaudeCodeStore",
        "CodexAdapter",
        "CodexStore",
        "CursorAdapter",
        "CursorStore",
    } <= set(dir(adapters))
    assert "ClaudeCodeTranslator" not in adapters.__all__
    assert "list_mappers" not in adapters.__all__


def test_discover_sessions_and_canonical_codex_apply_patch(tmp_path: Path) -> None:
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    log = proj / "s1.jsonl"
    log.write_text("{}", encoding="utf-8")
    found = adapters.discover_sessions("claude-code", roots=(tmp_path,))
    assert len(found) == 1
    assert found[0].path == log

    from atif.adapters._common.canonical import canonicalize_action

    patch = "*** Begin Patch\n*** Add File: foo.py\n+print(1)\n*** End Patch"
    canon = canonicalize_action("apply_patch", {"input": patch})
    assert canon is not None
    assert canon["type"] == "file_write"
    assert canon["file_write"]["path"] == "foo.py"
    assert canon["file_write"]["operation"] == "create"


def test_skill_script_omits_exit_code_and_streaming_feed() -> None:
    """``skill_script`` complies with ATIF v2.0 schema (no ``exit_code``); ``feed()`` streams."""
    from atif.adapters._common.canonical import canonicalize_action

    canon = canonicalize_action(
        "Bash",
        {"command": "python skills/demo/scripts/run.py --flag"},
        cwd="/workspace",
        exit_code=0,
    )
    assert canon is not None
    assert canon["type"] == "skill_script"
    assert "exit_code" not in canon["skill_script"]

    translator = ClaudeCodeTranslator(session_id="s-stream", trajectory_id="t-stream")
    out1 = translator.feed(
        {
            "type": "user",
            "uuid": "u1",
            "timestamp": "2026-10-30T10:00:00Z",
            "message": {"role": "user", "content": "hello"},
        }
    )
    assert any(ev["event"].get("step", {}).get("source") == "user" for ev in out1)


def test_skill_script_outcome_omits_exit_code_and_preserves_error(tmp_path: Path) -> None:
    """Skill-script outcome patches omit unsupported ``exit_code`` while preserving ``errored``."""
    cc_log = (
        '{"type":"user","uuid":"u1","sessionId":"s-sk","timestamp":"2026-10-30T10:00:00Z",'
        '"message":{"role":"user","content":"run script"}}\n'
        '{"type":"assistant","uuid":"a1","parentUuid":"u1","sessionId":"s-sk",'
        '"timestamp":"2026-10-30T10:00:01Z","message":{"id":"m1","role":"assistant",'
        '"model":"claude-sonnet-4-5","stop_reason":"tool_use","content":['
        '{"type":"tool_use","id":"c_ok","name":"Bash",'
        '"input":{"command":"python skills/demo/scripts/ok.py"}},'
        '{"type":"tool_use","id":"c_fail","name":"Bash",'
        '"input":{"command":"python skills/demo/scripts/fail.py"}}'
        "]}}\n"
        '{"type":"user","uuid":"u2","parentUuid":"a1","sessionId":"s-sk",'
        '"timestamp":"2026-10-30T10:00:02Z","toolUseResult":{"exitCode":0},'
        '"message":{"role":"user","content":['
        '{"type":"tool_result","tool_use_id":"c_ok","content":"done"}'
        "]}}\n"
        '{"type":"user","uuid":"u3","parentUuid":"u2","sessionId":"s-sk",'
        '"timestamp":"2026-10-30T10:00:03Z","toolUseResult":{"exitCode":2},'
        '"message":{"role":"user","content":['
        '{"type":"tool_result","tool_use_id":"c_fail","content":"boom"}'
        "]}}\n"
    )
    events = list(adapters.iter_events_bytes(cc_log, agent="claude-code"))
    ev_path = tmp_path / "sk.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)
    assert [f for f in atif.validate(ev_path) if f.severity == Severity.ERROR] == []

    doc = adapters.convert_bytes(cc_log, agent="claude-code")
    actions = {a.action_id: a for s in doc.trajectories[0].steps for a in s.actions}
    assert actions["c_ok"].errored is False
    assert actions["c_fail"].errored is True
    assert actions["c_ok"].canonical is not None
    assert actions["c_ok"].canonical.type == "skill_script"


def test_codex_legacy_chat_function_call_pairs_generated_id(tmp_path: Path) -> None:
    """Legacy chat ``role: function`` results attach to the generated ``call-*`` ID."""
    legacy_log = (
        '{"timestamp":"2026-10-30T10:00:00Z","role":"user","content":"list files"}\n'
        '{"timestamp":"2026-10-30T10:00:01Z","role":"assistant",'
        '"function_call":{"name":"shell_command","arguments":"{\\"command\\":\\"ls\\"}"}}\n'
        '{"timestamp":"2026-10-30T10:00:02Z","role":"function","name":"shell_command",'
        '"content":"Exit code: 0\\nOutput:\\nREADME.md"}\n'
    )
    doc = adapters.convert_bytes(legacy_log, agent="codex")
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 1
    assert actions[0].action_id == "call-1"
    assert actions[0].errored is False
    assert actions[0].output and "README.md" in (actions[0].output[0].text or "")
    assert actions[0].canonical is not None
    assert actions[0].canonical.shell_command is not None
    assert actions[0].canonical.shell_command.exit_code == 0

    out_path = tmp_path / "legacy.atif.jsonl"
    atif.dump(doc, out_path)
    assert [f for f in atif.validate(out_path) if f.severity == Severity.ERROR] == []


def test_codex_late_token_count_and_completion_attach_via_r9() -> None:
    """Post-tool ``token_count`` and ``task_complete`` patch the prior agent step under R9."""
    doc = adapters.convert(FIXTURES / "codex/minimal.jsonl")
    steps = doc.trajectories[0].steps
    assert len(steps) == 3
    assert steps[1].actions and steps[1].actions[0].action_id == "call_cx_1"
    assert steps[1].metrics is not None
    assert steps[1].metrics.input_tokens == 90
    assert steps[1].metrics.output_tokens == 20
    assert steps[2].content and steps[2].content[0].text == "Working tree is clean."
    assert steps[2].metrics is None

    # A post-tool `task_complete` with a known model also merges into the prior agent step.
    base_lines = (FIXTURES / "codex/minimal.jsonl").read_text(encoding="utf-8").splitlines()
    completed_log = "\n".join(
        [
            *base_lines[:5],
            '{"timestamp":"2026-10-30T11:00:04Z","type":"event_msg",'
            '"payload":{"type":"task_complete"}}',
        ]
    )
    completed_doc = adapters.convert_bytes(completed_log, agent="codex")
    c_steps = completed_doc.trajectories[0].steps
    assert len(c_steps) == 2
    assert c_steps[1].stop_reason == "completed"


def test_codex_exec_failed_file_change_preserves_error() -> None:
    """Failed Codex exec JSON ``file_change`` items emit ``errored=True`` instead of ``ok``."""
    exec_log = (
        '{"type":"thread.started","thread_id":"th-fc","timestamp":"2026-10-30T10:00:00Z"}\n'
        '{"type":"item.completed","timestamp":"2026-10-30T10:00:01Z","item":{'
        '"id":"fc_ok","type":"file_change","status":"completed",'
        '"changes":[{"path":"a.py","kind":"update"}]}}\n'
        '{"type":"item.completed","timestamp":"2026-10-30T10:00:02Z","item":{'
        '"id":"fc_fail","type":"file_change","status":"failed",'
        '"changes":[{"path":"b.py","kind":"update"}]}}\n'
    )
    doc = adapters.convert_bytes(exec_log, agent="codex")
    actions = {a.action_id: a for s in doc.trajectories[0].steps for a in s.actions}
    assert actions["fc_ok"].errored is False
    assert actions["fc_ok"].output and actions["fc_ok"].output[0].text == "ok"
    assert actions["fc_fail"].errored is True
    assert actions["fc_fail"].output and actions["fc_fail"].output[0].text != "ok"
    assert actions["fc_fail"].error is not None


def test_prefixed_skill_script_tool_populates_script_name(tmp_path: Path) -> None:
    """Inferred ``run_<slug>_skill`` tools include required ``script_name`` for strict ATIF v2."""
    from atif.adapters._common.canonical import canonicalize_action

    canon = canonicalize_action("run_demo_skill", {"script_name": "demo.py", "args": "--fast"})
    assert canon == {
        "type": "skill_script",
        "skill_script": {"skill_name": "demo", "script_name": "demo.py", "arguments": ["--fast"]},
    }

    fallback = canonicalize_action("execute_demo_skill", {})
    assert fallback == {
        "type": "skill_script",
        "skill_script": {"skill_name": "demo", "script_name": "run"},
    }

    log = (
        '{"timestamp":"2026-10-30T10:00:00Z","role":"user","content":"run demo"}\n'
        '{"timestamp":"2026-10-30T10:00:01Z","role":"assistant","tool_calls":[{'
        '"id":"c1","type":"function","function":{"name":"run_demo_skill",'
        '"arguments":"{\\"script_name\\":\\"demo.py\\"}"}}]}\n'
        '{"timestamp":"2026-10-30T10:00:02Z","role":"tool","tool_call_id":"c1","content":"ok"}\n'
    )
    events = list(adapters.iter_events_bytes(log, agent="codex"))
    ev_path = tmp_path / "prefixed_skill.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)
    assert [f for f in atif.validate(ev_path) if f.severity == Severity.ERROR] == []


def test_codex_orphan_tool_outputs_supply_fallback_name(tmp_path: Path) -> None:
    """Orphan Codex rollout and chat tool outputs get fallback ``name`` for strict validation."""
    rollout = (
        '{"timestamp":"2026-10-30T11:00:00Z","type":"session_meta","payload":{"id":"cx-orph"}}\n'
        '{"timestamp":"2026-10-30T11:00:01Z","type":"response_item",'
        '"payload":{"type":"function_call_output","call_id":"missing-1","output":"ok"}}\n'
    )
    doc = adapters.convert_bytes(rollout, agent="codex")
    out_path = tmp_path / "orphan.atif.jsonl"
    atif.dump(doc, out_path)
    assert [f for f in atif.validate(out_path) if f.severity == Severity.ERROR] == []
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 1
    assert actions[0].action_id == "missing-1"
    assert actions[0].name == "tool_output"

    chat = '{"timestamp":"2026-10-30T11:00:01Z","role":"tool","tool_call_id":"m2","content":"hi"}\n'
    chat_doc = adapters.convert_bytes(chat, agent="codex")
    chat_path = tmp_path / "chat_orphan.atif.jsonl"
    atif.dump(chat_doc, chat_path)
    assert [f for f in atif.validate(chat_path) if f.severity == Severity.ERROR] == []
    assert chat_doc.trajectories[0].steps[0].actions[0].name == "tool_output"


def test_discover_sessions_skips_generated_atif_files(tmp_path: Path) -> None:
    """``discover_sessions`` excludes ``.atif.jsonl`` and ``.atif-e.jsonl`` outputs."""
    proj = tmp_path / "projects" / "demo"
    proj.mkdir(parents=True)
    native = proj / "sess.jsonl"
    native.write_text('{"type":"user"}\n', encoding="utf-8")
    (proj / "sess.atif.jsonl").write_text('{"type":"meta"}\n', encoding="utf-8")
    (proj / "sess.atif-e.jsonl").write_text('{"type":"meta"}\n', encoding="utf-8")
    found = adapters.discover_sessions("claude-code", roots=(tmp_path,))
    assert [s.path for s in found] == [native]


def test_detect_adapter_preserves_records_over_64kib(tmp_path: Path) -> None:
    """``detect_adapter(Path)`` does not truncate >64 KiB JSON docs or first JSONL lines."""
    big_text = "x" * 70_000
    codex_json = tmp_path / "big_codex.json"
    codex_json.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "timestamp": "2026-10-30T11:00:00Z",
                "payload": {"id": "cx-big", "instructions": big_text},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    assert adapters.detect_adapter(codex_json) == "codex"

    cc_jsonl = tmp_path / "big_cc.jsonl"
    cc_jsonl.write_text(
        "\n"
        + json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "cc-big",
                "timestamp": "2026-10-30T10:00:00Z",
                "message": {"role": "user", "content": big_text},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert adapters.detect_adapter(cc_jsonl) == "claude-code"


def test_unified_diff_preserves_line_boundaries_without_trailing_newline() -> None:
    """``compute_unified_diff`` separates deletion/addition lines lacking trailing newlines."""
    from atif.adapters._common._helpers import compute_unified_diff

    diff = compute_unified_diff("demo.py", "foo", "bar")
    assert "-foo+bar" not in diff
    assert "-foo\n" in diff
    assert "+bar\n" in diff
    assert "\\ No newline at end of file" in diff


def test_codex_turn_aborted_after_tool_attaches_via_r9() -> None:
    """Post-tool ``turn_aborted`` attaches ``cancelled`` via R9 without adding an agent step."""
    base_lines = (FIXTURES / "codex/minimal.jsonl").read_text(encoding="utf-8").splitlines()
    aborted_log = "\n".join(
        [
            *base_lines[:6],
            '{"timestamp":"2026-10-30T11:00:04Z","type":"event_msg",'
            '"payload":{"type":"turn_aborted","reason":"user_interrupted"}}',
        ]
    )
    doc = adapters.convert_bytes(aborted_log, agent="codex")
    steps = doc.trajectories[0].steps
    assert len(steps) == 2
    assert steps[1].source == "agent"
    assert steps[1].stop_reason == "cancelled"
    assert doc.trajectories[0].trajectory.final_metrics is not None
    assert doc.trajectories[0].trajectory.final_metrics.total_llm_calls == 1


def test_deterministic_timestamps_reuse_last_seen_or_epoch() -> None:
    """Untimestamped Claude Code, Codex, and raw events never stamp wall-clock time."""
    cc_log = "\n".join(
        json.dumps(r)
        for r in [
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "s1",
                "timestamp": "2026-10-30T10:00:00Z",
                "message": {"role": "user", "content": "hi"},
            },
            {"type": "custom-title", "customTitle": "My session", "sessionId": "s1"},
            {"type": "permission-mode", "permissionMode": "plan", "sessionId": "s1"},
        ]
    )
    a = list(adapters.iter_events_bytes(cc_log, agent="claude-code"))
    b = list(adapters.iter_events_bytes(cc_log, agent="claude-code"))
    assert a == b
    assert all(ev["event"]["timestamp"] == "2026-10-30T10:00:00Z" for ev in a)
    doc = adapters.convert_bytes(cc_log, agent="claude-code")
    assert doc.trajectories[0].trajectory.end_time == "2026-10-30T10:00:00Z"

    # Untimestamped leading record falls back to epoch (not wall-clock), keeping prefix stability.
    leading_untimed = "\n".join(
        json.dumps(r)
        for r in [
            {"type": "custom-title", "customTitle": "Early title", "sessionId": "s2"},
            {
                "type": "user",
                "uuid": "u2",
                "sessionId": "s2",
                "timestamp": "2026-10-30T12:00:00Z",
                "message": {"role": "user", "content": "hello"},
            },
        ]
    )
    lead_evs = list(adapters.iter_events_bytes(leading_untimed, agent="claude-code"))
    assert lead_evs[0]["event"]["timestamp"] == EPOCH_ISO
    assert lead_evs[1]["event"]["timestamp"] == EPOCH_ISO
    assert lead_evs[-1]["event"]["timestamp"] == "2026-10-30T12:00:00Z"

    # Codex untimestamped records also reuse last seen timestamp (or EPOCH_ISO before first ts).
    cx_log = "\n".join(
        json.dumps(r)
        for r in [
            {"type": "session_meta", "timestamp": "2026-10-30T10:00:00Z", "payload": {"id": "c1"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "ping"}],
                },
            },
        ]
    )
    cx_evs = list(adapters.iter_events_bytes(cx_log, agent="codex"))
    assert all(ev["event"]["timestamp"] == "2026-10-30T10:00:00Z" for ev in cx_evs)

    # Low-level event helper uses EPOCH_ISO instead of wall-clock when timestamp is empty.
    raw_ev = make_atif_event(
        trajectory_id="t0",
        event_id="e0",
        timestamp="",
        step={"source": "user", "content": [{"text": "x"}]},
    )
    assert raw_ev["event"]["timestamp"] == EPOCH_ISO


def test_path_stream_and_bytes_api_contracts() -> None:
    """``str`` is a file path in ``convert``/``iter_events``; raw payloads use ``*_bytes``."""
    fixture_str = str(FIXTURES / "claude_code/minimal.jsonl")
    codex_raw = (FIXTURES / "codex/minimal.jsonl").read_text(encoding="utf-8")

    # str path works directly across detect_adapter, iter_events, and convert.
    assert adapters.detect_adapter(fixture_str) == "claude-code"
    assert list(adapters.iter_events(fixture_str))
    assert isinstance(adapters.convert(fixture_str), AtifTrajectoriesDocument)

    # Open binary and text streams work without closing caller's stream.
    raw_bytes = (FIXTURES / "claude_code/minimal.jsonl").read_bytes()
    bio = io.BytesIO(raw_bytes)
    assert list(adapters.iter_events(bio))
    assert not bio.closed

    sio = io.StringIO(raw_bytes.decode("utf-8"))
    assert list(adapters.iter_events(sio))
    assert not sio.closed

    # Non-seekable binary stream auto-detects and streams cleanly via prefix replay.
    class _NonSeekable:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

        def readline(self, size: int = -1) -> bytes:
            return self._buf.readline(size)

        def seekable(self) -> bool:
            return False

    assert list(adapters.iter_events(_NonSeekable(raw_bytes)))  # ty: ignore[invalid-argument-type]

    # Raw bytes / Mapping / Sequence are rejected by convert()/iter_events().
    with pytest.raises(TypeError, match="convert_bytes"):
        adapters.convert(raw_bytes)  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        adapters.iter_events_bytes({"type": "user"})  # ty: ignore[invalid-argument-type]

    # Missing file raises FileNotFoundError eagerly before consuming the iterator.
    with pytest.raises(FileNotFoundError):
        adapters.iter_events("/nonexistent/path/to/session.jsonl")

    # Cross-adapter mismatch or non-log text raises UnsupportedFormatError.
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes("plain prose that is not a log", agent="claude-code"))
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes(codex_raw, agent="claude-code"))
    with pytest.raises(UnsupportedFormatError):
        adapters.convert_bytes(codex_raw, agent="claude-code")

    # Empty input returns [] cleanly when agent is explicitly provided.
    assert list(adapters.iter_events_bytes("", agent="claude-code")) == []
    assert list(adapters.iter_events_bytes(b"   \n", agent="codex")) == []


def test_discovery_skips_claude_subagents_and_supports_plugin_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code skips ``subagents/`` and plugin ``SessionStore``s integrate seamlessly."""
    cc_root = tmp_path / "claude"
    proj = cc_root / "projects" / "demo"
    sub = proj / "sess-1" / "subagents"
    sub.mkdir(parents=True)
    parent_log = proj / "sess-1.jsonl"
    sub_log = sub / "agent-a1.jsonl"
    cc_payload = (
        json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "sess-1",
                "timestamp": "2026-10-30T10:00:00Z",
                "message": {"role": "user", "content": "hi"},
            }
        )
        + "\n"
    )
    parent_log.write_text(cc_payload, encoding="utf-8")
    sub_log.write_text(cc_payload, encoding="utf-8")

    refs = adapters.discover_sessions("claude-code", location=cc_root)
    assert [r.path for r in refs] == [parent_log]
    assert refs[0].session_id == "sess-1"
    assert refs[0].etag is not None
    assert [r.path for r in adapters.discover_sessions(location=cc_root)] == [parent_log]

    # convert_session & convert_all work directly against SessionStore.
    doc = adapters.convert_session("claude-code", "sess-1", location=cc_root)
    assert doc.trajectories[0].trajectory.agent is not None
    assert doc.trajectories[0].trajectory.agent.name == "claude-code"
    all_docs = adapters.convert_all("claude-code", location=cc_root)
    assert len(all_docs) == 1 and all_docs[0][0].session_id == "sess-1"

    # Plugin 1: StreamAdapter + FilesystemSessionStore bridge (no manual walking).
    plugin_root_1 = tmp_path / "plug1"
    plugin_root_1.mkdir()
    p1_log = plugin_root_1 / "run1.jsonl"
    p1_log.write_text('{"plug1": true}\n', encoding="utf-8")

    class _RootsOnlyAdapter:
        info: ClassVar[adapters.AdapterInfo] = adapters.AdapterInfo(
            name="roots-only", label="Roots Only", version="0.4.0"
        )

        def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
            del filename
            return b'"plug1"' in sample

        def iter_events(
            self, stream: BinaryIO, *, options: adapters.ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del stream, options
            return iter(())

    roots_only_store = adapters.FilesystemSessionStore.for_adapter(
        _RootsOnlyAdapter, default_locations=(str(plugin_root_1),)
    )

    # Plugin 2: DB-only / custom SessionStore (registered in atif.session_stores).
    plugin_root_2 = tmp_path / "plug2"
    plugin_root_2.mkdir()
    p2_log = plugin_root_2 / "trace.customlog"
    p2_log.write_text("CUSTOM_TRACE\n", encoding="utf-8")

    class _CustomSession:
        def __init__(self, root: Path) -> None:
            self._root = root

        def discover(self) -> list[adapters.SessionRef]:
            return [
                adapters.make_file_session_ref("custom-disc", fp, fp.stat())
                for fp in self._root.rglob("*.customlog")
            ]

        def iter_events(
            self, ref: adapters.SessionRef, *, options: adapters.ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del ref, options
            return iter(())

        def close(self) -> None:
            return None

    class _CustomStore:
        info: ClassVar[adapters.AdapterInfo] = adapters.AdapterInfo(
            name="custom-disc", label="Custom Discover", version="1.1.0"
        )
        default_locations: ClassVar[tuple[str, ...]] = (str(plugin_root_2),)

        def open(
            self, location: adapters.PathLike | None = None
        ) -> AbstractContextManager[adapters.StoreSession]:
            root = Path(location) if location is not None else plugin_root_2

            @contextmanager
            def _ctx() -> Generator[adapters.StoreSession, None, None]:
                sess = _CustomSession(root)
                try:
                    yield sess
                finally:
                    sess.close()

            return _ctx()

    class _CustomAdapter:
        info: ClassVar[adapters.AdapterInfo] = _CustomStore.info

        def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
            return bool(filename and filename.endswith(".customlog")) or sample.startswith(
                b"CUSTOM_TRACE"
            )

        def iter_events(
            self, stream: BinaryIO, *, options: adapters.ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del stream, options
            return iter(())

    class _FakeEP:
        def __init__(self, name: str, value: str, obj: Any, version: str) -> None:
            self.name = name
            self.value = value
            self._obj = obj
            self.dist = SimpleNamespace(version=version)

        def load(self) -> Any:
            return self._obj

    adapter_eps = (
        _FakeEP("roots-only", "p1:RootsOnly", _RootsOnlyAdapter, "0.4.0"),
        _FakeEP("custom-disc", "p2:CustomAdapter", _CustomAdapter, "1.1.0"),
    )
    store_eps = (
        _FakeEP("roots-only", "p1:RootsOnlyStore", roots_only_store, "0.4.0"),
        _FakeEP("custom-disc", "p2:CustomStore", _CustomStore, "1.1.0"),
    )
    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (
            adapter_eps
            if group == adapters.ENTRY_POINT_GROUP
            else (store_eps if group == adapters.STORE_ENTRY_POINT_GROUP else ())
        ),
    )
    monkeypatch.setattr(adapters.AntigravityStore, "default_locations", ())
    monkeypatch.setattr(adapters.ClaudeCodeStore, "default_locations", ())
    monkeypatch.setattr(adapters.CodexStore, "default_locations", ())
    monkeypatch.setattr(adapters.CursorStore, "default_locations", ())
    adapters.reset_registry_cache()

    listed = {a.name: a for a in adapters.list_adapters()}
    assert listed["roots-only"].source == "plugin"
    assert isinstance(adapters.get_adapter("roots-only"), _RootsOnlyAdapter)
    assert adapters.get_adapter("roots-only").info.source == "plugin"
    assert adapters.existing_log_roots("roots-only") == [plugin_root_1]

    discovered = adapters.discover_sessions()
    assert {(s.agent, s.path) for s in discovered} == {
        ("roots-only", p1_log),
        ("custom-disc", p2_log),
    }

    found_mixed = adapters.discover_sessions(roots=(plugin_root_1, plugin_root_2))
    assert {(s.agent, s.path) for s in found_mixed} == {
        ("roots-only", p1_log),
        ("custom-disc", p2_log),
    }


def test_ambiguous_detection_normalization_and_dict_consolidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambiguous detect raises; normalization is unified; consolidate_events skips json.dumps."""
    fixture = FIXTURES / "claude_code/minimal.jsonl"

    # 1. Ambiguous detection raises AmbiguousAdapterError (subclass of UnsupportedFormatError).
    class _DupClaude:
        info: ClassVar[adapters.AdapterInfo] = adapters.AdapterInfo(
            name="dup-claude", label="Dup", version="0.1.0"
        )

        def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
            del sample, filename
            return True

        def iter_events(
            self, stream: BinaryIO, *, options: adapters.ConvertOptions | None = None
        ) -> Iterator[dict[str, Any]]:
            del stream, options
            return iter(())

    class _FakeEP:
        name = "dup-claude"
        value = "dup_pkg:DupClaude"
        dist = SimpleNamespace(version="0.1.0")

        def load(self) -> Any:
            return _DupClaude

    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (_FakeEP(),) if group == adapters.ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    with pytest.raises(AmbiguousAdapterError) as exc_info:
        adapters.detect_adapter(fixture)
    assert "claude-code" in exc_info.value.matches
    assert "dup-claude" in exc_info.value.matches

    monkeypatch.setattr(metadata, "entry_points", lambda *, group="": ())
    adapters.reset_registry_cache()

    # 2. ConvertOptions(normalize=False), NoopActionNormalizer, and BuiltinActionNormalizer.
    raw_doc = adapters.convert(fixture, options=adapters.ConvertOptions(normalize=False))
    raw_actions = [a for s in raw_doc.trajectories[0].steps for a in s.actions]
    assert raw_actions and all(a.canonical is None for a in raw_actions)

    noop_doc = adapters.convert(fixture, normalizer=NoopActionNormalizer())
    assert all(a.canonical is None for s in noop_doc.trajectories[0].steps for a in s.actions)

    re_norm = atif.normalize_document_actions(raw_doc, BuiltinActionNormalizer())
    re_actions = [a for s in re_norm.trajectories[0].steps for a in s.actions]
    assert any(a.canonical is not None for a in re_actions)

    chain_doc = adapters.convert(
        fixture,
        normalizer=ActionNormalizerChain([NoopActionNormalizer(), BuiltinActionNormalizer()]),
    )
    assert any(a.canonical is not None for s in chain_doc.trajectories[0].steps for a in s.actions)

    # 3. Public consolidate_events validates mappings directly without json.dumps.
    evs = list(adapters.iter_events(fixture))
    monkeypatch.setattr(
        json, "dumps", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("called json.dumps"))
    )
    doc = adapters.consolidate_events(
        evs, meta_extensions=adapters.adapter_meta_extensions("claude-code")
    )
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.extensions == adapters.adapter_meta_extensions("claude-code")

    # 4. convert() return annotation resolves cleanly to AtifTrajectoriesDocument.
    hints = typing.get_type_hints(
        adapters.convert,
        localns={
            "AtifTrajectoriesDocument": AtifTrajectoriesDocument,
            "ActionNormalizer": ActionNormalizer,
        },
    )
    assert hints["return"] is AtifTrajectoriesDocument

    # 5. get_adapter() gives a targeted hint for store-only plugins without loading them.
    class _StoreOnlyEp:
        name = "store-only-db"
        value = "ext_pkg.store:DbStore"
        group = adapters.STORE_ENTRY_POINT_GROUP
        dist = None

        def load(self) -> Any:
            raise AssertionError("get_adapter() must not load store-only entry point")

    monkeypatch.setattr(
        metadata,
        "entry_points",
        lambda *, group="": (_StoreOnlyEp(),) if group == adapters.STORE_ENTRY_POINT_GROUP else (),
    )
    adapters.reset_registry_cache()
    with pytest.raises(UnsupportedFormatError) as store_exc:
        adapters.get_adapter("store-only-db")
    assert "SessionStore, not a StreamAdapter" in str(store_exc.value)
    assert "get_session_store('store-only-db')" in str(store_exc.value)

    # 6. BuiltinActionNormalizer carries forward existing shell_command cwd/exit_code.
    from atif.v2 import Action, CanonicalAction

    shell_action = Action(
        action_id="a1",
        type="tool_call",
        name="Bash",
        arguments={"command": "pytest"},
        canonical=CanonicalAction.model_validate(
            {
                "type": "shell_command",
                "shell_command": {"command": "pytest", "cwd": "/repo", "exit_code": 0},
            }
        ),
    )
    renorm = BuiltinActionNormalizer().normalize(shell_action)
    assert renorm is not None and renorm.shell_command is not None
    assert renorm.shell_command.cwd == "/repo"
    assert renorm.shell_command.exit_code == 0


def test_antigravity_brain_discovery_and_adapter_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity discovery prefers ``transcript_full.jsonl`` and plumbs ``adapter_options``."""
    cid = "11111111-2222-3333-4444-555555555555"
    logs_dir = tmp_path / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    full = logs_dir / "transcript_full.jsonl"
    compact = logs_dir / "transcript.jsonl"
    full.write_text('{"type":"USER_INPUT","content":"hi"}\n', encoding="utf-8")
    compact.write_text('{"type":"USER_INPUT","content":"hi"}\n', encoding="utf-8")
    found = adapters.discover_sessions("antigravity", location=tmp_path)
    assert [s.path for s in found] == [full]
    assert found[0].session_id == cid

    from atif.adapters.antigravity import companion as ag_companion

    seen_lookup: list[tuple[str, str]] = []

    def _fake_load(filename: str, conv_id: str) -> list[dict[str, Any]]:
        seen_lookup.append((filename, conv_id))
        return []

    monkeypatch.setattr(ag_companion, "load_companion_generator_calls", _fake_load)
    opts = adapters.ConvertOptions(adapter_options={"lookup_companion_db": True})
    adapters.convert_session("antigravity", cid, location=tmp_path, options=opts)
    assert seen_lookup == [(str(full), cid)]


def test_antigravity_companion_usage_not_double_counted() -> None:
    """Entry-level metrics mark the shared companion call credited to avoid double-counting."""
    from atif.adapters.antigravity.runner import translate_antigravity_to_atif_events

    records = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-30T13:00:00Z",
            "content": "hi",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-30T13:00:01Z",
            "content": "first",
            "usage": {"promptTokenCount": 100, "candidatesTokenCount": 10},
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-30T13:00:02Z",
            "content": "second",
        },
    ]
    calls = [{"step_indices": [1, 2], "token_usage": {"input_tokens": 100, "output_tokens": 10}}]
    events = translate_antigravity_to_atif_events(records, generator_calls=calls, session_id="s-cc")
    step_metrics = [
        ev["event"]["step"].get("metrics")
        for ev in events
        if ev.get("type") == "event" and ev["event"].get("step", {}).get("source") == "agent"
    ]
    assert len(step_metrics) == 2
    assert step_metrics[0] is not None and step_metrics[0]["input_tokens"] == 100
    assert step_metrics[1] is None


def test_antigravity_detached_task_completion_is_separate_action(tmp_path: Path) -> None:
    """Detached background-task completion emits a separate action correlated by ``task_id``."""
    from atif.adapters.antigravity.runner import translate_antigravity_to_atif_events

    records = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-10-30T13:00:00Z",
            "content": "go",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-10-30T13:00:01Z",
            "tool_calls": [
                {"id": "tc-bg", "name": "run_command", "arguments": {"command": "sleep 5"}}
            ],
        },
        {
            "step_index": 2,
            "type": "TOOL_RESPONSE",
            "created_at": "2026-10-30T13:00:02Z",
            "tool_call_id": "tc-bg",
            "content": "Tool is running as a background task with task id: bg-1",
        },
        {
            "step_index": 3,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-10-30T13:00:07Z",
            "content": 'Task id "bg-1" finished with result:\nCommand exited with code 1\nboom',
        },
    ]
    events = translate_antigravity_to_atif_events(records, session_id="s-bg")
    ev_path = tmp_path / "bg.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)
    assert [f for f in atif.validate(ev_path) if f.severity == Severity.ERROR] == []

    doc = atif.hydrate(atif.consolidate(atif.load(ev_path)), recompute=False)  # ty: ignore[invalid-argument-type]
    traj_path = tmp_path / "bg.atif.jsonl"
    atif.dump(doc, traj_path)
    assert [f for f in atif.validate(traj_path) if f.severity == Severity.ERROR] == []

    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 2
    launch, done = actions
    assert launch.action_id == "tc-bg"
    assert launch.task_id == "bg-1"
    assert launch.task_detached is True
    assert launch.errored is False
    assert launch.end_time == "2026-10-30T13:00:02Z"
    assert done.action_id != "tc-bg"
    assert done.task_id == "bg-1"
    assert done.errored is True
    assert done.canonical is not None and done.canonical.type == "task_status"

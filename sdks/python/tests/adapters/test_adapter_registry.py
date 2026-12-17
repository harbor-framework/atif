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

import json
import typing
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import atif
from atif import adapters
from atif.adapters._common import EPOCH_ISO, make_atif_event
from atif.adapters.claude_code.translator import ClaudeCodeTranslator
from atif.errors import UnsupportedFormatError
from atif.findings import Severity
from atif.v2.documents import AtifTrajectoriesDocument

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("agent", "fixture_rel"),
    [
        ("claude-code", "claude_code/minimal.jsonl"),
        ("codex", "codex/minimal.jsonl"),
    ],
)
def test_fixture_roundtrip_and_strict_validation(
    tmp_path: Path, agent: str, fixture_rel: str
) -> None:
    """Fixtures detect cleanly, emit valid ``.atif-e.jsonl``, and consolidate cleanly."""
    fixture = FIXTURES / fixture_rel
    assert adapters.detect_adapter(fixture) == agent

    events = adapters.convert_to_events(fixture)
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
    """Third-party callables registered under ``atif.adapters`` are discovered and invoked."""

    def _custom_convert(raw_data: Any, *, filename: str = "") -> list[dict[str, Any]]:
        _ = (raw_data, filename)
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

    monkeypatch.setattr(adapters, "_iter_entry_points", lambda: (_FakeEP(),))
    names = {a.name for a in adapters.list_adapters()}
    assert "terminus-2" in names
    assert "claude-code" in names

    events = adapters.convert_to_events("{}", agent="terminus_2", model="gemini-4-neon")
    assert events[0]["event"]["trajectory"]["agent"]["model"] == {"name": "gemini-4-neon"}

    doc = adapters.convert("{}", agent="terminus_2")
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
        adapters.convert_to_events("not a known harness log")


def test_entry_points_registered_in_package_metadata() -> None:
    eps = {ep.name: ep for ep in metadata.entry_points(group=adapters.ENTRY_POINT_GROUP)}
    assert {"claude-code", "codex"} <= set(eps)
    for name in ("claude-code", "codex"):
        loaded = eps[name].load()()
        assert isinstance(loaded, adapters.Adapter)
        assert loaded.info.name == name
        assert loaded.info.source == "builtin"

    listed = {a.name: a for a in adapters.list_adapters()}
    assert adapters.ClaudeCodeAdapter().info == listed["claude-code"]
    assert adapters.CodexAdapter().info == listed["codex"]
    assert "ClaudeCodeAdapter" in adapters.__all__
    assert "CodexAdapter" in adapters.__all__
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
    events = adapters.convert_to_events(cc_log, agent="claude-code")
    ev_path = tmp_path / "sk.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for rec in events:
            writer.write(rec)
    assert [f for f in atif.validate(ev_path) if f.severity == Severity.ERROR] == []

    doc = adapters.convert(cc_log, agent="claude-code")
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
    doc = adapters.convert(legacy_log, agent="codex")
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
    completed_doc = adapters.convert(completed_log, agent="codex")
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
    doc = adapters.convert(exec_log, agent="codex")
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
    events = adapters.convert_to_events(log, agent="codex")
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
    doc = adapters.convert(rollout, agent="codex")
    out_path = tmp_path / "orphan.atif.jsonl"
    atif.dump(doc, out_path)
    assert [f for f in atif.validate(out_path) if f.severity == Severity.ERROR] == []
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert len(actions) == 1
    assert actions[0].action_id == "missing-1"
    assert actions[0].name == "tool_output"

    chat = '{"timestamp":"2026-10-30T11:00:01Z","role":"tool","tool_call_id":"m2","content":"hi"}\n'
    chat_doc = adapters.convert(chat, agent="codex")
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
    doc = adapters.convert(aborted_log, agent="codex")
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
    a = adapters.convert_to_events(cc_log, agent="claude-code")
    b = adapters.convert_to_events(cc_log, agent="claude-code")
    assert a == b
    assert all(ev["event"]["timestamp"] == "2026-10-30T10:00:00Z" for ev in a)
    doc = adapters.convert(cc_log, agent="claude-code")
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
    lead_evs = adapters.convert_to_events(leading_untimed, agent="claude-code")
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
    cx_evs = adapters.convert_to_events(cx_log, agent="codex")
    assert all(ev["event"]["timestamp"] == "2026-10-30T10:00:00Z" for ev in cx_evs)

    # Low-level event helper uses EPOCH_ISO instead of wall-clock when timestamp is empty.
    raw_ev = make_atif_event(
        trajectory_id="t0",
        event_id="e0",
        timestamp="",
        step={"source": "user", "content": [{"text": "x"}]},
    )
    assert raw_ev["event"]["timestamp"] == EPOCH_ISO


def test_unreadable_nonempty_input_raises_with_path_hint() -> None:
    """Non-empty input yielding no steps/actions raises ``UnsupportedFormatError``."""
    fixture_str = str(FIXTURES / "claude_code/minimal.jsonl")
    codex_raw = (FIXTURES / "codex/minimal.jsonl").read_text(encoding="utf-8")

    # File path passed as str (with and without agent=) mentions Path(...).
    with pytest.raises(UnsupportedFormatError, match="Path"):
        adapters.convert_to_events(fixture_str)
    with pytest.raises(UnsupportedFormatError, match="Path"):
        adapters.convert_to_events(fixture_str, agent="claude-code")
    with pytest.raises(UnsupportedFormatError, match="Path"):
        adapters.convert(fixture_str, agent="claude-code")

    # Plain non-log text raises without claiming it looks like a file path.
    with pytest.raises(UnsupportedFormatError) as plain_exc:
        adapters.convert_to_events("plain prose that is not a log", agent="claude-code")
    assert "Path" not in str(plain_exc.value)

    # Cross-adapter mismatch (Codex log forced through Claude Code) raises instead of empty traj.
    with pytest.raises(UnsupportedFormatError):
        adapters.convert_to_events(codex_raw, agent="claude-code")
    with pytest.raises(UnsupportedFormatError):
        adapters.convert(codex_raw, agent="claude-code")

    # Empty input still returns [] cleanly when agent is explicitly provided.
    assert adapters.convert_to_events("", agent="claude-code") == []
    assert adapters.convert_to_events(b"   \n", agent="codex") == []


def test_discovery_skips_claude_subagents_and_supports_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code skips ``subagents/`` and plugins discover via ``log_roots`` or ``discover``."""
    # Claude Code layout with a top-level session and nested subagent transcript.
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

    assert [s.path for s in adapters.discover_sessions("claude-code", roots=(cc_root,))] == [
        parent_log
    ]
    assert [s.path for s in adapters.discover_sessions(roots=(cc_root,))] == [parent_log]

    # Plugin 1: only declares AdapterInfo.log_roots (no discover method) + omits source="plugin".
    plugin_root_1 = tmp_path / "plug1"
    plugin_root_1.mkdir()
    p1_log = plugin_root_1 / "run1.jsonl"
    p1_log.write_text('{"plug1": true}\n', encoding="utf-8")

    class _RootsOnlyPlugin:
        info = adapters.AdapterInfo(
            name="roots-only",
            label="Roots Only",
            version="0.4.0",
            log_roots=(str(plugin_root_1),),
            description="Uses AdapterInfo.log_roots without custom discover().",
        )

        def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
            del filename
            text = (
                raw_data.decode("utf-8", errors="ignore")
                if isinstance(raw_data, bytes)
                else raw_data
            )
            return '"plug1"' in text

        def convert(self, raw_data: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            del raw_data
            return []

    # Plugin 2: implements custom discover() for non-JSONL files.
    plugin_root_2 = tmp_path / "plug2"
    plugin_root_2.mkdir()
    p2_log = plugin_root_2 / "trace.customlog"
    p2_log.write_text("CUSTOM_TRACE\n", encoding="utf-8")

    class _CustomDiscoverPlugin:
        info = adapters.AdapterInfo(
            name="custom-disc",
            label="Custom Discover",
            version="1.1.0",
            log_roots=(str(plugin_root_2),),
            description="Custom discover() hook.",
        )

        def detect(self, raw_data: str | bytes, *, filename: str = "") -> bool:
            text = (
                raw_data.decode("utf-8", errors="ignore")
                if isinstance(raw_data, bytes)
                else raw_data
            )
            return filename.endswith(".customlog") or text.startswith("CUSTOM_TRACE")

        def convert(self, raw_data: Any, **_kwargs: Any) -> list[dict[str, Any]]:
            del raw_data
            return []

        def discover(
            self, roots: typing.Sequence[Path] | None = None
        ) -> list[adapters.DiscoveredSession]:
            scan = list(roots) if roots is not None else [plugin_root_2]
            found: list[adapters.DiscoveredSession] = []
            for r in scan:
                for fp in r.rglob("*.customlog"):
                    st = fp.stat()
                    found.append(
                        adapters.DiscoveredSession(
                            agent=self.info.name, path=fp, mtime=st.st_mtime, size=st.st_size
                        )
                    )
            return found

    class _FakeEP:
        def __init__(self, name: str, value: str, obj: Any, version: str) -> None:
            self.name = name
            self.value = value
            self._obj = obj
            self.dist = SimpleNamespace(version=version)

        def load(self) -> Any:
            return self._obj

    eps = (
        _FakeEP("roots-only", "p1:RootsOnly", _RootsOnlyPlugin, "0.4.0"),
        _FakeEP("custom-disc", "p2:CustomDisc", _CustomDiscoverPlugin, "1.1.0"),
    )
    monkeypatch.setattr(adapters, "_iter_entry_points", lambda: eps)
    monkeypatch.setitem(adapters.DEFAULT_LOG_ROOTS, "claude-code", ())
    monkeypatch.setitem(adapters.DEFAULT_LOG_ROOTS, "codex", ())

    # list_adapters honors plugin label/log_roots/description AND forces source="plugin".
    listed = {a.name: a for a in adapters.list_adapters()}
    assert listed["roots-only"].label == "Roots Only"
    assert listed["roots-only"].log_roots == (str(plugin_root_1),)
    assert listed["roots-only"].source == "plugin"
    assert adapters.get_adapter("roots-only").info.source == "plugin"
    assert adapters.existing_log_roots("roots-only") == [plugin_root_1]

    # Default discover_sessions() picks up both plugins automatically.
    discovered = adapters.discover_sessions()
    assert {(s.agent, s.path) for s in discovered} == {
        ("roots-only", p1_log),
        ("custom-disc", p2_log),
    }

    # Explicit roots without agent= also discovers custom non-JSONL plugin sessions.
    found_mixed = adapters.discover_sessions(roots=(plugin_root_1, plugin_root_2))
    assert {(s.agent, s.path) for s in found_mixed} == {
        ("roots-only", p1_log),
        ("custom-disc", p2_log),
    }


def test_builtin_function_override_keeps_detection_single_hints_and_convert_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Function override keeps built-in detection; ``apply_hints`` runs once; ``convert`` typed."""
    cc_sample = (
        '{"type":"user","uuid":"u1","sessionId":"s1","timestamp":"2026-10-30T10:00:00Z",'
        '"message":{"role":"user","content":"hi"}}\n'
    )

    def _override_cc(raw_data: Any) -> list[dict[str, Any]]:
        del raw_data
        return [
            {
                "type": "event",
                "trajectory_id": "t-ov",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"agent": {"name": "claude-code"}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t-ov",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "overridden"}]},
                },
            },
        ]

    class _OverrideEP:
        name = "claude-code"
        value = "custom_cc:override"
        dist = SimpleNamespace(version="9.0.0")

        def load(self) -> Any:
            return _override_cc

    monkeypatch.setattr(adapters, "_iter_entry_points", lambda: (_OverrideEP(),))
    assert adapters.detect_adapter(cc_sample) == "claude-code"

    calls = 0
    orig_apply_hints = adapters.apply_hints

    def _counting_apply_hints(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return orig_apply_hints(*args, **kwargs)

    monkeypatch.setattr(adapters, "apply_hints", _counting_apply_hints)
    evs = adapters.convert_to_events(cc_sample, model="override-model")
    assert calls == 1
    assert evs[0]["event"]["trajectory"]["agent"]["model"] == {"name": "override-model"}

    # convert() return annotation resolves cleanly to AtifTrajectoriesDocument.
    hints = typing.get_type_hints(
        adapters.convert,
        localns={"AtifTrajectoriesDocument": AtifTrajectoriesDocument},
    )
    assert hints["return"] is AtifTrajectoriesDocument

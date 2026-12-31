# SPDX-License-Identifier: Apache-2.0
"""Synthetic, credential-free classic OpenHands adapter regression cases."""

import io
import json

import pytest

from atif import validate_document
from atif.adapters import AdapterRegistry, load_bytes, open_store
from atif.adapters.openhands import OpenHandsAdapter


def event(eid, **fields):
    return {
        "id": eid,
        "timestamp": "2026-01-01T00:00:00",
        "source": "agent",
        "message": "",
        **fields,
    }


def action(eid, call_id, args, response):
    return event(
        eid,
        action="run",
        args={"cmd": "fallback"},
        tool_call_metadata={
            "function_name": "terminal",
            "tool_call_id": call_id,
            "model_response": {"choices": [{"message": {"tool_calls": response}}]},
        },
    )


def call(cid, args):
    return {"id": cid, "function": {"name": "terminal", "arguments": json.dumps(args)}}


def sample():
    calls = [call("one", {"cmd": "first"}), call("two", {"cmd": "second"})]
    return [
        event(0, source="environment", action="system", message="system"),
        event(1, source="user", action="message", message="question"),
        action(2, "one", {}, calls),
        action(3, "two", {}, calls),
        event(
            4,
            observation="run",
            cause=3,
            content="failed",
            success=False,
            extras={"metadata": {"exit_code": 1}},
        ),
        event(5, observation="run", cause=2, content="ok", success=True, extras={"exit_code": 0}),
        action(6, "one", {}, [call("one", {"cmd": "third"})]),
        event(7, observation="run", cause=6, content="unknown", success=None),
        event(8, action="finish", message="done"),
    ]


def convert(rows):
    out = io.BytesIO()
    result = OpenHandsAdapter().import_stream(io.BytesIO(json.dumps(rows).encode()), out)
    return result, out.getvalue()


def test_link_by_native_cause_and_provider_id():
    result, raw = convert(sample())
    assert [f.rule_id for f in result.findings] == ["openhands-naive-timestamp"]
    doc = load_bytes(raw, from_format="atif-e@2.0")
    assert not validate_document(doc)
    steps = doc.trajectories[0].steps
    actions = {a.action_id: a for s in steps for a in (s.actions or [])}
    assert set(actions) == {"native-2", "native-3", "native-6"}
    assert actions["native-2"].arguments == {"cmd": "first"}
    assert actions["native-3"].arguments == {"cmd": "second"}
    assert actions["native-6"].arguments == {"cmd": "third"}
    assert actions["native-2"].errored is False
    assert actions["native-3"].errored is True
    assert actions["native-6"].errored is None
    ns = "io.github.pasariga.openhands"
    second = actions["native-3"].extensions
    third = actions["native-6"].extensions
    assert second is not None and third is not None
    assert second[ns]["provider_call_id"] == "two"
    assert second[ns]["result_native_event_id"] == 4
    assert second[ns]["exit_code"] == 1
    assert third[ns]["provider_call_id"] == "one"


def test_ambiguous_arguments_and_unlinked_observation_report_findings():
    rows = [
        action(0, "duplicate", {}, [call("duplicate", {"x": 1}), call("duplicate", {"x": 2})]),
        event(1, observation="run", cause=999, content="unlinked"),
    ]
    result, raw = convert(rows)
    assert {f.rule_id for f in result.findings} == {
        "openhands-naive-timestamp",
        "openhands-argument-fallback",
        "openhands-unlinked-observation",
    }
    doc = load_bytes(raw, from_format="atif-e@2.0")
    assert not validate_document(doc)
    assert doc.trajectories[0].steps[0].actions[0].arguments == {"cmd": "fallback"}


def test_duplicate_ids_and_bad_timestamps_fail():
    with pytest.raises(ValueError, match="unique"):
        convert([event(0, action="message"), event(0, action="message")])
    with pytest.raises(ValueError):
        convert([event(0, action="message", timestamp="not-a-time")])
    with pytest.raises(ValueError, match="event array"):
        convert({"journal": []})


def test_registry_and_discovery(tmp_path):
    p = tmp_path / "session" / "openhands.trajectory.json"
    p.parent.mkdir()
    p.write_text(json.dumps(sample()))
    (tmp_path / "unrelated.json").write_text("[]")
    adapter = AdapterRegistry.default().get_importer("openhands")
    assert isinstance(adapter, OpenHandsAdapter)
    refs = adapter.discover(tmp_path)
    assert len(refs) == 1 and refs[0].path == p
    with open_store("openhands", location=tmp_path) as store:
        assert len(store.discover()) == 1
    dest = tmp_path / "out.jsonl"
    result = adapter.import_path(tmp_path, dest)
    assert result.records_written > 0
    assert not validate_document(load_bytes(dest.read_bytes(), from_format="atif-e@2.0"))


def test_conflicting_observation_and_bad_shapes():
    calls = [call("one", {"cmd": "first"})]
    rows = [
        action(0, "one", {}, calls),
        event(
            1,
            observation="run",
            cause=0,
            content="wrong",
            success=True,
            tool_call_metadata={"tool_call_id": "other", "function_name": "terminal"},
        ),
        event(2, observation="run", cause=0, content="early", timestamp="2025-12-31T23:59:59Z"),
    ]
    result, raw = convert(rows)
    assert "openhands-conflicting-observation" in {f.rule_id for f in result.findings}
    doc = load_bytes(raw, from_format="atif-e@2.0")
    assert not validate_document(doc)
    assert doc.trajectories[0].steps[0].actions[0].end_time is None
    for bad in [
        [event(0)],
        [event(0, action="message", timestamp="2026-01-01")],
        [event(0, action="message", content={})],
        [event(0, action="message", success="true")],
        [event(0, source="user", action="run", tool_call_metadata={"function_name": "x"})],
        [event(0, action="run", tool_call_metadata={"function_name": ""})],
    ]:
        with pytest.raises(ValueError):
            convert(bad)


def test_discovery_ids_and_atomic_path(tmp_path):
    adapter = OpenHandsAdapter()
    a = tmp_path / "a" / "openhands.trajectory.json"
    b = tmp_path / "b" / "openhands.trajectory.json"
    a.parent.mkdir()
    b.parent.mkdir()
    a.write_text(json.dumps(sample()))
    b.write_text(json.dumps([event(0, action="message", message="different")]))
    refs = adapter.discover(tmp_path)
    assert len({r.session_id for r in refs}) == 2
    with open_store("openhands", location=tmp_path) as store:
        for ref in store.discover():
            doc = store.load(ref)
            assert doc.trajectories[0].session_id == ref.session_id
    before = a.read_bytes()
    with pytest.raises(ValueError, match="different files"):
        adapter.import_path(a, a)
    assert a.read_bytes() == before
    broken = tmp_path / "broken.json"
    broken.write_text("[")
    dest = tmp_path / "existing.jsonl"
    dest.write_text("keep")
    with pytest.raises(ValueError):
        adapter.import_path(broken, dest)
    assert dest.read_text() == "keep"
    assert not adapter.detect(b"[1, 2]", filename="openhands.trajectory.json")

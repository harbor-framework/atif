"""Unit and property tests for pure-fold stream consolidation (``atif.consolidation``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel

import atif
from atif.consolidation import StreamConsolidator, consolidate
from atif.findings import Finding, Severity
from atif.hydration import TreeIndex, hydrate
from atif.v2.canonical_actions import (
    CanonicalAction,
    CanonicalFileRead,
    CanonicalMcpProvenance,
    CanonicalMultiAction,
    CanonicalShellCommand,
)
from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument
from atif.v2.models import (
    ActionEvent,
    AgentMetadata,
    AgentMetadataPatch,
    ApprovalInfo,
    Citation,
    CompactionInfo,
    ContentPartEvent,
    DocumentMeta,
    EnvironmentDefinition,
    ErrorInfo,
    EventBranch,
    ExtensionPayload,
    FinalMetrics,
    McpServerDefinition,
    ModelMetadata,
    Principal,
    ReasoningContent,
    SandboxConfig,
    Session,
    SessionPatch,
    SkillDefinition,
    Step,
    StepEvent,
    StepMetrics,
    SubagentDefinition,
    ToolDefinition,
    Trajectory,
    TrajectoryEvent,
    TrajectoryPatch,
)
from atif.v2.records import (
    AtifRecord,
    EventRecord,
    ExtensionRecord,
    MetaRecord,
    SessionRecord,
    StepRecord,
    TrajectoryRecord,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFORMANCE_CONSOLIDATION_DIR = REPO_ROOT / "conformance" / "v2" / "consolidation"
CONFORMANCE_EVENTS_VALID_DIR = REPO_ROOT / "conformance" / "v2" / "events" / "valid"

_PROVENANCE_KEYS = ("original_trajectory_id", "original_trajectory_reason")


def _all_consolidation_inputs() -> list[Path]:
    if not CONFORMANCE_CONSOLIDATION_DIR.is_dir():
        return []
    return sorted(
        entry / "input.atif-e.jsonl"
        for entry in CONFORMANCE_CONSOLIDATION_DIR.iterdir()
        if not entry.is_symlink() and entry.is_dir() and (entry / "input.atif-e.jsonl").is_file()
    )


_CONSOLIDATION_INPUTS = _all_consolidation_inputs()


def _strip_step_provenance(step: Step) -> dict[str, Any]:
    data = step.model_dump(mode="python", exclude_none=True)
    for key in _PROVENANCE_KEYS:
        data.pop(key, None)
    return data


def _collect_mutable_ids(root: Any) -> list[tuple[int, str]]:
    """Iteratively collect ``(id(obj), path)`` for every mutable container/model reachable."""
    found: list[tuple[int, str]] = []
    seen_traversal: set[int] = set()
    stack: list[tuple[Any, str]] = [(root, "$")]

    while stack:
        obj, path = stack.pop()
        obj_type = type(obj)
        if obj_type in (type(None), bool, int, float, str, bytes) or isinstance(obj, Path):
            continue

        obj_id = id(obj)
        if isinstance(obj, (BaseModel, list, dict, set)):
            found.append((obj_id, path))

        if obj_id in seen_traversal:
            continue
        seen_traversal.add(obj_id)

        if obj_type is list:
            for idx, item in enumerate(obj):
                stack.append((item, f"{path}[{idx}]"))
        elif obj_type is tuple:
            for idx, item in enumerate(obj):
                stack.append((item, f"{path}({idx})"))
        elif obj_type is set:
            for idx, item in enumerate(obj):
                stack.append((item, f"{path}{{{idx}}}"))
        elif obj_type is dict:
            for k, v in obj.items():
                stack.append((v, f"{path}.{k}"))
        elif isinstance(obj, BaseModel):
            for fk, fv in obj.__dict__.items():
                stack.append((fv, f"{path}.{fk}"))
            if obj.__pydantic_extra__:
                found.append((id(obj.__pydantic_extra__), f"{path}.__extra__"))
                for ek, ev in obj.__pydantic_extra__.items():
                    stack.append((ev, f"{path}.__extra__.{ek}"))
            priv = obj.__pydantic_private__
            if priv:
                for pk, pv in priv.items():
                    if pk == "_record_order":
                        continue
                    if pk == "_step_envelopes":
                        for env_key, (_, _, env_extra) in pv.items():
                            if env_extra:
                                stack.append((env_extra, f"{path}._step_envelopes[{env_key}]"))
                        continue
                    stack.append((pv, f"{path}.{pk}"))
    return found


def _assert_zero_shared_mutables(doc: AtifTrajectoriesDocument) -> None:
    seen: dict[int, str] = {}
    for obj_id, path in _collect_mutable_ids(doc):
        assert obj_id not in seen, f"Shared mutable object at {path} and {seen[obj_id]}"
        seen[obj_id] = path


def _ev(
    event_id: str,
    timestamp: str,
    *,
    trajectory_id: str | None = "traj-1",
    session_id: str | None = None,
    response_id: str | None = None,
    branch: EventBranch | None = None,
    session: SessionPatch | None = None,
    trajectory: TrajectoryPatch | None = None,
    step: StepEvent | None = None,
    action: ActionEvent | None = None,
    extra: dict[str, Any] | None = None,
) -> EventRecord:
    ev_kwargs: dict[str, Any] = {
        "event_id": event_id,
        "timestamp": timestamp,
        "response_id": response_id,
        "branch": branch,
        "session": session,
        "trajectory": trajectory,
        "step": step,
        "action": action,
    }
    if extra:
        ev_kwargs.update(extra)
    return EventRecord(
        session_id=session_id,
        trajectory_id=trajectory_id,
        event=TrajectoryEvent(**ev_kwargs),
    )


# ---------------------------------------------------------------------------
# Property Tests Across the Entire Consolidation Conformance Corpus
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _CONSOLIDATION_INPUTS, reason="conformance/ absent outside checkout")
@pytest.mark.parametrize("input_path", _CONSOLIDATION_INPUTS, ids=lambda p: p.parent.name)
def test_duplicate_event_invariance(input_path: Path) -> None:
    """Interleaving duplicate events leaves output identical modulo dedup findings."""
    doc = atif.load(input_path, format="v2_events")
    assert isinstance(doc, AtifEventsDocument)

    base_findings: list[Finding] = []
    base_out = consolidate(doc, on_finding=base_findings.append)

    duplicated_records: list[AtifRecord] = []
    for rec in doc.to_records():
        duplicated_records.append(rec)
        if isinstance(rec, EventRecord):
            duplicated_records.append(rec.model_copy(deep=True))

    dup_findings: list[Finding] = []
    dup_out = consolidate(duplicated_records, on_finding=dup_findings.append)

    assert atif.dumps(dup_out) == atif.dumps(base_out)
    ignored_rules = ("consolidation-duplicate-event-id", "consolidation-invalid-event-payload")
    non_dup_base = [
        (f.rule_id, f.severity, f.trajectory_id, f.step_id, f.action_id, f.field_path)
        for f in base_findings
        if f.rule_id not in ignored_rules
    ]
    non_dup_after = [
        (f.rule_id, f.severity, f.trajectory_id, f.step_id, f.action_id, f.field_path)
        for f in dup_findings
        if f.rule_id not in ignored_rules
    ]
    assert non_dup_after == non_dup_base
    assert any(f.rule_id == "consolidation-duplicate-event-id" for f in dup_findings)


@pytest.mark.skipif(not _CONSOLIDATION_INPUTS, reason="conformance/ absent outside checkout")
@pytest.mark.parametrize("input_path", _CONSOLIDATION_INPUTS, ids=lambda p: p.parent.name)
def test_delta_splice_matches_self_contained_across_all_fixtures(input_path: Path) -> None:
    """``TreeIndex.resolve_delta_steps()`` on Delta output matches ``self_contained=True`` steps."""
    doc = atif.load(input_path, format="v2_events")
    assert isinstance(doc, AtifEventsDocument)

    delta_doc = consolidate(doc, self_contained=False)
    sc_doc = consolidate(doc, self_contained=True)

    delta_tree = TreeIndex.from_document(delta_doc)
    assert [t.trajectory_id for t in delta_doc.trajectories] == [
        t.trajectory_id for t in sc_doc.trajectories
    ]

    for sc_entry in sc_doc.trajectories:
        tid = sc_entry.trajectory_id
        spliced = delta_tree.resolve_delta_steps(tid)
        assert [_strip_step_provenance(s) for s in spliced] == [
            _strip_step_provenance(s) for s in sc_entry.steps
        ], f"{input_path.parent.name}: mismatch for {tid}"

        delta_entry = delta_tree.get(tid)
        assert delta_entry is not None
        if delta_entry.trajectory.parent_steps_excluded is True:
            assert sc_entry.trajectory.parent_steps_excluded is False
            assert sc_entry.trajectory.first_step_id == 1

    # Also verify hydrate idempotence in-memory even for invalid-output cases.
    assert atif.dumps(hydrate(delta_doc)) == atif.dumps(delta_doc)
    assert atif.dumps(hydrate(sc_doc)) == atif.dumps(sc_doc)

    # Zero shared mutable sub-objects in both modes.
    _assert_zero_shared_mutables(delta_doc)
    _assert_zero_shared_mutables(sc_doc)


# ---------------------------------------------------------------------------
# Repeatability, Incremental Feeding & Caller Mutation Isolation
# ---------------------------------------------------------------------------


def test_repeatable_and_incremental_finalize_without_duplicate_findings() -> None:
    """``finalize()`` is repeatable, non-destructive, and supports retroactive late branches."""
    sc = StreamConsolidator()
    sc.feed(
        MetaRecord(
            meta=DocumentMeta(
                schema_version="ATIF-v2.0",
                document_type="events",
                create_time="2026-10-30T10:00:00Z",
            )
        )
    )
    sc.feed_all(
        [
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="agent-x")),
            ),
            _ev(
                "ev-1",
                "2026-10-30T10:00:01Z",
                step=StepEvent(source="user", content=[ContentPartEvent(text="Hi")]),
            ),
            # Duplicate ev-1 to verify findings never accumulate across finalize() calls.
            _ev(
                "ev-1",
                "2026-10-30T10:00:01Z",
                step=StepEvent(source="user", content=[ContentPartEvent(text="Dup")]),
            ),
            _ev(
                "ev-2",
                "2026-10-30T10:00:02Z",
                step=StepEvent(
                    source="agent",
                    content=[ContentPartEvent(text="Draft")],
                    stop_reason="cancelled",
                ),
            ),
        ]
    )

    first = sc.finalize()
    first_findings = sc.findings
    second = sc.finalize()
    second_findings = sc.findings

    assert len(first_findings) == 1
    assert first_findings == second_findings
    assert atif.dumps(first) == atif.dumps(second)
    assert [t.trajectory_id for t in first.trajectories] == ["traj-1"]

    # Mutating `first` and `first_findings` must not affect subsequent `finalize()` calls.
    first.trajectories[0].steps[0].content[0].text = "MUTATED"
    first_findings.clear()
    third = sc.finalize()
    assert third.trajectories[0].steps[0].content[0].text == "Hi"
    assert len(sc.findings) == 1

    # Zero shared mutable objects between repeated finalize() outputs.
    ids_second = {oid for oid, _ in _collect_mutable_ids(second)}
    ids_third = {oid for oid, _ in _collect_mutable_ids(third)}
    assert ids_second.isdisjoint(ids_third)

    # Feed a retroactive branch jump moving `ev-2` off trunk onto `traj-1#retry-1`.
    sc.feed(
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            branch=EventBranch(after_event_id="ev-1"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="Final")],
                stop_reason="completed",
            ),
        )
    )
    fourth = sc.finalize(create_time="2026-10-30T10:00:09Z")
    assert fourth.meta.create_time == "2026-10-30T10:00:09Z"
    assert [t.trajectory_id for t in fourth.trajectories] == ["traj-1", "traj-1#retry-1"]
    assert fourth.trajectories[0].steps[1].message_text == "Final"
    assert fourth.trajectories[1].steps[0].message_text == "Draft"
    assert len(sc.findings) == 1


def test_caller_mutation_after_feed_does_not_corrupt_state() -> None:
    """Mutating fed records, nested lists, or dicts after ``feed()`` leaves consolidator intact."""
    sc = StreamConsolidator()
    args_dict: dict[str, Any] = {"command": "pytest"}
    ext_data: dict[str, Any] = {"score": 1.0, "nested": ["ok"]}

    meta_rec = MetaRecord(
        meta=DocumentMeta(
            schema_version="ATIF-v2.0",
            document_type="events",
            extensions={"com.example.doc": {"v": 1}},
        )
    )
    ev0 = _ev(
        "ev-0",
        "2026-10-30T10:00:00Z",
        trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="my-agent"), tags=["keep"]),
    )
    ev1 = _ev(
        "ev-1",
        "2026-10-30T10:00:01Z",
        step=StepEvent(
            source="agent",
            content=[ContentPartEvent(action_id="c1")],
            actions=[ActionEvent(action_id="c1", name="Bash", arguments=args_dict)],
            stop_reason="completed",
        ),
    )
    ext_rec = ExtensionRecord(
        trajectory_id="traj-1",
        extension=ExtensionPayload(namespace="com.example.note", data=ext_data),
    )

    sc.feed_all([meta_rec, ev0, ev1, ext_rec])

    # Mutate every caller-held reference after feeding.
    assert meta_rec.meta.extensions is not None
    meta_rec.meta.extensions["com.example.doc"]["v"] = 999
    assert ev0.event.trajectory is not None
    ev0.event.trajectory.tags.append("corrupted")
    args_dict["command"] = "rm -rf /"
    ext_data["nested"].append("tampered")

    out = sc.finalize()
    assert out.meta.extensions == {"com.example.doc": {"v": 1}}
    assert out.trajectories[0].trajectory.tags == ["keep"]
    assert out.trajectories[0].steps[0].actions[0].arguments == {"command": "pytest"}
    assert out.extensions[0].extension.data == {"score": 1.0, "nested": ["ok"]}


# ---------------------------------------------------------------------------
# ATIF-v2.1 Forward Compatibility & Unknown Fields / Records
# ---------------------------------------------------------------------------


def test_v2_1_unknown_fields_and_records_survive_consolidation() -> None:
    """``model_extra``, ``_meta_extra``, ``UnknownRecord``, and ``ExtensionRecord`` survive."""
    raw = "\n".join(
        [
            json.dumps(
                {
                    "type": "meta",
                    "meta_env_extra": "kept",
                    "meta": {
                        "schema_version": "ATIF-v2.1",
                        "document_type": "events",
                        "create_time": "2026-10-30T10:00:00Z",
                        "future_meta": {"flag": True},
                    },
                }
            ),
            json.dumps({"type": "future_checkpoint", "checkpoint_id": "cp-1"}),
            json.dumps(
                {
                    "type": "event",
                    "session_id": "sess-v21",
                    "event": {
                        "event_id": "sev-1",
                        "timestamp": "2026-10-30T10:00:00Z",
                        "session": {"title": "v2.1", "sess_extra": "a"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event",
                    "session_id": "sess-v21",
                    "event": {
                        "event_id": "sev-2",
                        "timestamp": "2026-10-30T10:00:00Z",
                        "session": {"sess_extra": "b"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event",
                    "session_id": "sess-v21",
                    "trajectory_id": "traj-v21",
                    "event": {
                        "event_id": "ev-future",
                        "timestamp": "2026-10-30T10:00:00Z",
                        "checkpoint": {"id": "cp-1"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event",
                    "session_id": "sess-v21",
                    "trajectory_id": "traj-v21",
                    "event": {
                        "event_id": "ev-0",
                        "timestamp": "2026-10-30T10:00:00Z",
                        "trajectory": {
                            "traj_extra": 42,
                            "agent": {
                                "name": "future-agent",
                                "agent_extra": "yes",
                                "model": {"name": "m-next", "model_extra_key": 7},
                            },
                            "environments": [{"name": "e1", "os": "linux", "env_extra": "ok"}],
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "event",
                    "session_id": "sess-v21",
                    "trajectory_id": "traj-v21",
                    "event": {
                        "event_id": "ev-1",
                        "timestamp": "2026-10-30T10:00:01Z",
                        "response_id": "r1",
                        "step": {
                            "source": "agent",
                            "step_extra": "s1",
                            "content": [
                                {"text": "part1"},
                                {"text": "part2", "part_extra": "no-fold"},
                                {"type": "model3d", "mesh": {"uri": "a.glb"}},
                            ],
                            "actions": [
                                {
                                    "action_id": "a1",
                                    "name": "Click",
                                    "action_extra": "x",
                                    "canonical": {
                                        "type": "browser_click",
                                        "browser_click": {"selector": "#go"},
                                    },
                                }
                            ],
                            "metrics": {"input_tokens": 10, "output_tokens": 5, "m_extra": 99},
                            "stop_reason": "completed",
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "extension",
                    "session_id": "sess-v21",
                    "trajectory_id": "traj-v21",
                    "ext_env_extra": "pass",
                    "extension": {"namespace": "com.example.future", "data": {"ok": True}},
                }
            ),
        ]
    )

    loaded = atif.loads(raw, format="v2_events", unknown="preserve")
    assert isinstance(loaded, AtifEventsDocument)
    findings: list[Finding] = []
    out = consolidate(loaded, on_finding=findings.append)
    assert findings == []

    lines = [json.loads(line) for line in atif.dumps(out).decode("utf-8").splitlines() if line]
    assert lines[0]["meta_env_extra"] == "kept"
    assert lines[0]["meta"]["schema_version"] == "ATIF-v2.1"
    assert lines[0]["meta"]["future_meta"] == {"flag": True}
    assert lines[1]["session"]["sess_extra"] == "b"
    assert lines[2]["trajectory"]["traj_extra"] == 42
    assert lines[2]["trajectory"]["agent"]["agent_extra"] == "yes"
    assert lines[2]["trajectory"]["agent"]["model"]["model_extra_key"] == 7
    assert lines[2]["trajectory"]["environments"][0]["env_extra"] == "ok"
    step_obj = lines[3]["step"]
    assert step_obj["step_extra"] == "s1"
    # `part_extra` prevented folding "part1" and "part2" together!
    assert len(step_obj["content"]) == 3
    assert step_obj["content"][0] == {"type": "text", "text": "part1"}
    assert step_obj["content"][1] == {"type": "text", "text": "part2", "part_extra": "no-fold"}
    assert step_obj["content"][2] == {"type": "model3d", "mesh": {"uri": "a.glb"}}
    assert step_obj["actions"][0]["action_extra"] == "x"
    assert step_obj["actions"][0]["canonical"] == {
        "type": "browser_click",
        "browser_click": {"selector": "#go"},
    }
    assert step_obj["metrics"]["m_extra"] == 99
    assert lines[4]["ext_env_extra"] == "pass"
    assert lines[5] == {"type": "future_checkpoint", "checkpoint_id": "cp-1"}


def test_empty_event_on_v2_1_still_emits_invalid_event_payload() -> None:
    """Even on ``ATIF-v2.1``, a genuinely empty event with no ``model_extra`` emits an ERROR."""
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.1", document_type="events")),
        _ev("ev-empty", "2026-10-30T10:00:00Z"),
        _ev(
            "ev-0",
            "2026-10-30T10:00:01Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
    ]
    findings: list[Finding] = []
    consolidate(records, on_finding=findings.append)
    assert [f.rule_id for f in findings] == ["consolidation-invalid-event-payload"]


# ---------------------------------------------------------------------------
# Explicit `[]` Clear-Patches, Merge Operators & Folding Guards
# ---------------------------------------------------------------------------


def test_explicit_empty_list_clear_patches() -> None:
    """Explicit ``[]`` patches clear prior catalog & unkeyed list fields and omit empty arrays."""
    records: list[AtifRecord] = [
        _ev(
            "sev-1",
            "2026-10-30T10:00:00Z",
            trajectory_id=None,
            session_id="s1",
            session=SessionPatch(tags=["s-tag"]),
        ),
        _ev(
            "sev-2",
            "2026-10-30T10:00:00Z",
            trajectory_id=None,
            session_id="s1",
            session=SessionPatch(tags=[]),
        ),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            session_id="s1",
            trajectory=TrajectoryPatch(
                tags=["t1", "t2"],
                agent=AgentMetadataPatch(
                    name="my-agent",
                    model=ModelMetadata(name="m1", supported_modalities=["text", "image"]),
                    tools=[ToolDefinition(name="Bash")],
                    skills=[SkillDefinition(name="debug")],
                    mcp_servers=[McpServerDefinition(name="gh", args=["--stdio"], tools=["issue"])],
                    subagents=[SubagentDefinition(name="worker", allowed_tools=["Bash"])],
                ),
                environments=[
                    EnvironmentDefinition(
                        name="dev",
                        sandbox=SandboxConfig(type="docker", writable_roots=["/workspace"]),
                    )
                ],
            ),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            session_id="s1",
            trajectory=TrajectoryPatch(
                tags=[],
                agent=AgentMetadataPatch(
                    model=ModelMetadata(supported_modalities=[]),
                    tools=[],
                    skills=[],
                    mcp_servers=[McpServerDefinition(name="gh", args=[], tools=[])],
                    subagents=[],
                ),
                environments=[
                    EnvironmentDefinition(name="dev", sandbox=SandboxConfig(writable_roots=[]))
                ],
            ),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            session_id="s1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="done")]),
        ),
    ]
    out = consolidate(records)
    assert out.sessions[0].session.tags == []
    traj = out.trajectories[0].trajectory
    assert traj.tags == []
    assert traj.agent.tools == []
    assert traj.agent.skills == []
    assert traj.agent.subagents == []
    assert traj.agent.model is not None and traj.agent.model.supported_modalities == []
    assert traj.agent.mcp_servers[0].args == []
    assert traj.agent.mcp_servers[0].tools == []
    assert traj.environments[0].sandbox is not None
    assert traj.environments[0].sandbox.writable_roots == []

    # Wire output omits cleared empty optional arrays.
    dumped = [json.loads(line) for line in atif.dumps(out).decode("utf-8").splitlines() if line]
    assert "tags" not in dumped[1]["session"]
    traj_json = dumped[2]["trajectory"]
    assert "tags" not in traj_json
    assert "tools" not in traj_json["agent"]
    assert "skills" not in traj_json["agent"]
    assert "subagents" not in traj_json["agent"]
    assert "supported_modalities" not in traj_json["agent"]["model"]
    assert "args" not in traj_json["agent"]["mcp_servers"][0]
    assert "tools" not in traj_json["agent"]["mcp_servers"][0]
    assert "writable_roots" not in traj_json["environments"][0]["sandbox"]


def test_reasoning_summarized_folding_and_non_folding() -> None:
    """Unsigned reasoning folds iff ``bool(summarized)`` matches and neither is signed/redacted."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(
                source="agent",
                content=[
                    ContentPartEvent(reasoning=ReasoningContent(text="a")),
                    ContentPartEvent(reasoning=ReasoningContent(text="b", summarized=False)),
                    ContentPartEvent(reasoning=ReasoningContent(text="c", summarized=True)),
                    ContentPartEvent(reasoning=ReasoningContent(text="d", summarized=True)),
                    ContentPartEvent(reasoning=ReasoningContent(text="e")),
                ],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    parts = out.trajectories[0].steps[0].content
    assert [p.reasoning.text for p in parts if p.reasoning is not None] == ["ab", "cd", "e"]


def test_r2_metadata_only_sticky_errored_and_canonical_variant_switch() -> None:
    """``R2`` metadata-only update preserves ``end_time``, ``errored`` stays sticky."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(action_id="c1")],
                actions=[
                    ActionEvent(
                        action_id="c1",
                        name="tool",
                        errored=True,
                        canonical=CanonicalAction(
                            mcp=CanonicalMcpProvenance(server_name="srv", tool_name="t"),
                            shell_command=CanonicalShellCommand(command="ls"),
                        ),
                    )
                ],
                stop_reason="tools",
            ),
        ),
        # Metadata-only R2 update (no output, no end_time): must NOT advance end_time;
        # `errored=False` must NOT clear sticky `errored=True`; variant switches to `file_read`.
        _ev(
            "ev-2",
            "2026-10-30T10:00:09Z",
            action=ActionEvent(
                action_id="c1",
                errored=False,
                approval=ApprovalInfo(decision="approved", authority="user"),
                canonical=CanonicalAction(file_read=CanonicalFileRead(path="README.md")),
            ),
        ),
        # Next agent event must open Step 2 via R10 (R2 transitioned current_step to OBSERVED).
        _ev(
            "ev-3",
            "2026-10-30T10:00:10Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="next")],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    assert len(out.trajectories[0].steps) == 2
    step1 = out.trajectories[0].steps[0]
    assert step1.end_time == "2026-10-30T10:00:01Z"
    act = step1.actions[0]
    assert act.end_time is None
    assert act.errored is True
    assert act.approval is not None and act.approval.decision == "approved"
    assert act.canonical is not None
    assert act.canonical.type == "file_read"
    assert act.canonical.shell_command is None
    assert act.canonical.file_read is not None and act.canonical.file_read.path == "README.md"
    assert act.canonical.mcp is not None and act.canonical.mcp.server_name == "srv"


def test_r5_out_of_order_response_id_and_r7_r8_transitions() -> None:
    """Out-of-order ``R5`` merges into matching earlier step without altering active FSM state."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            response_id="resp-1",
            step=StepEvent(source="agent", content=[ContentPartEvent(text="A")]),
        ),
        # Different response_id -> R8 opens Step 2.
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            response_id="resp-2",
            step=StepEvent(source="agent", content=[ContentPartEvent(text="B")]),
        ),
        # Out-of-order event for resp-1 -> R5 merges directly into Step 1, leaving Step 2 active!
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            response_id="resp-1",
            step=StepEvent(source="agent", content=[ContentPartEvent(text="!")]),
        ),
        # Unset response_id while Step 2 has no stop_reason -> R7 coalesces into Step 2!
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="?")],
                stop_reason="completed",
            ),
        ),
        # Unset response_id after Step 2 set stop_reason -> R8 opens Step 3!
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="C")],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    steps = out.trajectories[0].steps
    assert [s.message_text for s in steps] == ["A!", "B?", "C"]
    assert steps[0].event_ids == ["ev-1", "ev-3"]
    assert steps[1].event_ids == ["ev-2", "ev-4"]
    assert steps[2].event_ids == ["ev-5"]


def test_r7_coalesced_action_upsert_fixture() -> None:
    """Coalesced ``step.actions[]`` upsert by ``action_id`` preserves fields and ``event_ids``."""
    fixture = CONFORMANCE_EVENTS_VALID_DIR / "r7-coalesced-action-upsert" / "input.atif-e.jsonl"
    if not fixture.is_file():
        pytest.skip("conformance/ absent outside checkout")
    ev_doc = atif.load(fixture, format="v2_events")
    assert isinstance(ev_doc, AtifEventsDocument)
    findings: list[Finding] = []
    out = consolidate(ev_doc, on_finding=findings.append)
    assert [f.rule_id for f in findings] == ["consolidation-missing-agent-name"]
    assert len(out.trajectories[0].steps) == 1
    act = out.trajectories[0].steps[0].actions[0]
    assert act.action_id == "c1"
    assert act.name == "Bash"
    assert act.arguments == {"command": "echo hi"}
    assert act.event_ids == ["ev-1", "ev-2"]


def test_multi_action_omitted_clear_replace_and_deep_nesting() -> None:
    """Verify ``multi.actions`` unkeyed replacement, preserve-on-None, empty clear, and nesting."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            action=ActionEvent(
                action_id="m1",
                name="batch",
                canonical=CanonicalAction(
                    multi=CanonicalMultiAction(
                        actions=[
                            CanonicalAction(
                                shell_command=CanonicalShellCommand(command="a", cwd="/old")
                            )
                        ]
                    )
                ),
            ),
        ),
        # Same-length non-null `actions` replaces prior array completely (no positional merge).
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            action=ActionEvent(
                action_id="m1",
                canonical=CanonicalAction(
                    multi=CanonicalMultiAction(
                        actions=[
                            CanonicalAction(
                                shell_command=CanonicalShellCommand(command="b", exit_code=0)
                            )
                        ]
                    )
                ),
            ),
        ),
        # Omitted `actions` keeps existing nested actions intact.
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            action=ActionEvent(
                action_id="m1",
                canonical=CanonicalAction(reason="keep", multi=CanonicalMultiAction()),
            ),
        ),
        # Explicit empty `actions: []` clears nested actions.
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            action=ActionEvent(
                action_id="m2",
                name="batch2",
                canonical=CanonicalAction(
                    multi=CanonicalMultiAction(
                        actions=[CanonicalAction(shell_command=CanonicalShellCommand(command="c"))]
                    )
                ),
            ),
        ),
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            action=ActionEvent(
                action_id="m2",
                canonical=CanonicalAction(multi=CanonicalMultiAction(actions=[])),
            ),
        ),
    ]
    out = consolidate(records)
    m1 = out.trajectories[0].steps[0].actions[0]
    assert m1.canonical is not None and m1.canonical.multi is not None
    assert m1.canonical.reason == "keep"
    assert m1.canonical.multi.actions is not None and len(m1.canonical.multi.actions) == 1
    replaced_shell = m1.canonical.multi.actions[0].shell_command
    assert replaced_shell is not None
    assert replaced_shell.command == "b"
    assert replaced_shell.exit_code == 0
    assert replaced_shell.cwd is None
    m2 = out.trajectories[0].steps[1].actions[0]
    assert m2.canonical is not None and m2.canonical.multi is not None
    assert m2.canonical.multi.actions == []

    # 100-level deep nested multi replaces iteratively without RecursionError.
    def _nested_multi(depth: int, *, exit_code: int | None = None) -> CanonicalAction:
        node = CanonicalAction(
            shell_command=CanonicalShellCommand(command="echo", exit_code=exit_code)
        )
        for _ in range(depth):
            node = CanonicalAction(multi=CanonicalMultiAction(actions=[node]))
        return node

    deep_out = consolidate(
        [
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
            ),
            _ev(
                "ev-1",
                "2026-10-30T10:00:01Z",
                action=ActionEvent(action_id="deep", name="d", canonical=_nested_multi(100)),
            ),
            _ev(
                "ev-2",
                "2026-10-30T10:00:02Z",
                action=ActionEvent(action_id="deep", canonical=_nested_multi(100, exit_code=0)),
            ),
        ]
    )
    assert deep_out.trajectories[0].steps[0].actions[0].canonical is not None


# ---------------------------------------------------------------------------
# Phase 1 Edge Cases, Diagnostics, Subagent Branches & Error Handling
# ---------------------------------------------------------------------------


def test_branch_ignored_on_session_and_trajectory_and_invalid_payloads() -> None:
    """Disallowed branch pairings emit warnings and keep payloads; invalid payloads are skipped."""
    records: list[AtifRecord] = [
        _ev(
            "sev-1",
            "2026-10-30T10:00:00Z",
            trajectory_id=None,
            session_id="s1",
            branch=EventBranch(reason="rewind"),
            session=SessionPatch(title="Kept"),
        ),
        # Session event with trajectory_id -> invalid payload.
        _ev(
            "sev-bad",
            "2026-10-30T10:00:00Z",
            trajectory_id="traj-1",
            session_id="s1",
            session=SessionPatch(title="Bad"),
        ),
        # Multiple mutually exclusive payloads -> invalid payload.
        _ev(
            "ev-multi-payload",
            "2026-10-30T10:00:00Z",
            session_id="s1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="x")]),
            action=ActionEvent(action_id="a1", name="Bash"),
        ),
        # Empty event_id -> invalid payload.
        _ev(
            "",
            "2026-10-30T10:00:00Z",
            session_id="s1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="empty eid")]),
        ),
        # Empty session_id -> invalid payload.
        _ev(
            "ev-empty-sid",
            "2026-10-30T10:00:00Z",
            session_id="",
            step=StepEvent(source="user", content=[ContentPartEvent(text="empty sid")]),
        ),
        # Empty action_id -> invalid payload.
        _ev(
            "ev-empty-aid",
            "2026-10-30T10:00:00Z",
            session_id="s1",
            action=ActionEvent(action_id="", name="Bash"),
        ),
        # Branch paired with trajectory -> warning, branch ignored, payload kept.
        _ev(
            "ev-0",
            "2026-10-30T10:00:01Z",
            session_id="s1",
            branch=EventBranch(after_event_id="nonexistent"),
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="kept-agent")),
        ),
    ]
    findings: list[Finding] = []
    out = consolidate(records, on_finding=findings.append)
    assert out.sessions[0].session.title == "Kept"
    assert out.trajectories[0].trajectory.agent.name == "kept-agent"
    # Zero-step trajectory falls back to event timestamp for start_time / end_time.
    assert out.trajectories[0].trajectory.step_count == 0
    assert out.trajectories[0].trajectory.start_time == "2026-10-30T10:00:01Z"
    assert out.trajectories[0].trajectory.end_time == "2026-10-30T10:00:01Z"

    counts = {}
    for f in findings:
        counts[f.rule_id] = counts.get(f.rule_id, 0) + 1
    assert counts == {
        "consolidation-branch-ignored": 2,
        "consolidation-invalid-event-payload": 5,
    }


def test_standalone_branch_alias_chain_and_metadata_only_displaced_branch_skipped() -> None:
    """Standalone branch aliases resolve transitively (including root); non-step tips skip."""
    future_ev = EventRecord(
        trajectory_id="traj-1",
        event=TrajectoryEvent.model_validate(
            {
                "event_id": "ev-future-only",
                "timestamp": "2026-10-30T10:00:01Z",
                "future_checkpoint": {"tag": "cp-1"},
            }
        ),
    )
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.1", document_type="events")),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(
                agent=AgentMetadataPatch(name="a"),
                title="shared-meta",
            ),
        ),
        # Non-execution unknown_minor tip displaced before any step -> must be skipped!
        future_ev,
        _ev(
            "ev-rb-1",
            "2026-10-30T10:00:02Z",
            branch=EventBranch(reason="rewind"),
        ),
        # Reference the standalone branch alias `ev-rb-1` directly (resolves to root `None`).
        _ev(
            "ev-1",
            "2026-10-30T10:00:03Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="v1")]),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:04Z",
            branch=EventBranch(after_event_id="ev-rb-1", reason="rewind"),
            step=StepEvent(source="user", content=[ContentPartEvent(text="v2")]),
        ),
    ]
    out = consolidate(records)
    assert [t.trajectory_id for t in out.trajectories] == ["traj-1", "traj-1#rewind-1"]
    # `{ trajectory }` patches accumulate off `prev` so base metadata is inherited by both.
    assert out.trajectories[0].trajectory.title == "shared-meta"
    assert out.trajectories[1].trajectory.title == "shared-meta"
    assert out.trajectories[0].steps[0].message_text == "v2"
    assert out.trajectories[1].steps[0].message_text == "v1"
    assert out.trajectories[1].trajectory.parent_event_id is None


def test_subagent_retry_branch_does_not_inherit_parent_action_id() -> None:
    """A displaced retry branch of a subagent clears the subagent's own ``parent_action_id``."""
    records: list[AtifRecord] = [
        _ev(
            "r-0",
            "2026-10-30T10:00:00Z",
            trajectory_id="root",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="coord")),
        ),
        _ev(
            "r-1",
            "2026-10-30T10:00:01Z",
            trajectory_id="root",
            action=ActionEvent(action_id="spawn-1", name="Spawn"),
        ),
        _ev(
            "s-0",
            "2026-10-30T10:00:02Z",
            trajectory_id="sub-1",
            trajectory=TrajectoryPatch(
                parent_trajectory_id="root",
                parent_reason="subagent",
                parent_action_id="spawn-1",
                agent=AgentMetadataPatch(name="worker"),
            ),
        ),
        _ev(
            "s-1",
            "2026-10-30T10:00:03Z",
            trajectory_id="sub-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="go")]),
        ),
        _ev(
            "s-2",
            "2026-10-30T10:00:04Z",
            trajectory_id="sub-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="bad")],
                stop_reason="cancelled",
            ),
        ),
        _ev(
            "s-3",
            "2026-10-30T10:00:05Z",
            trajectory_id="sub-1",
            branch=EventBranch(after_event_id="s-1"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="good")],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    retry = out.get_trajectory("sub-1#retry-1")
    assert retry is not None
    assert retry.trajectory.parent_trajectory_id == "sub-1"
    assert retry.trajectory.parent_action_id is None
    assert retry.trajectory.parent_event_id == "s-1"
    assert retry.trajectory.parent_step_id == 1
    assert retry.trajectory.ancestor_trajectory_ids == ["root", "sub-1"]
    assert retry.trajectory.trajectory_depth == 2


def test_missing_names_serialize_cleanly_without_null_or_fabrication() -> None:
    """Missing ``agent.name`` and ``action.name`` dump cleanly without ``"name": null``."""
    records: list[AtifRecord] = [
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            trajectory_id="t-bare",
            action=ActionEvent(action_id="a-no-name"),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            trajectory_id="t-partial",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(version="1.0")),
        ),
    ]
    findings: list[Finding] = []
    out = consolidate(records, on_finding=findings.append)
    assert {f.rule_id for f in findings} == {
        "consolidation-missing-agent-name",
        "consolidation-missing-action-name",
    }
    assert all(f.severity == Severity.ERROR for f in findings)

    dumped_text = atif.dumps(out).decode("utf-8")
    assert '"name":null' not in dumped_text
    assert '"agent":null' not in dumped_text
    lines = [json.loads(line) for line in dumped_text.splitlines() if line]
    assert "agent" not in lines[1]["trajectory"]
    assert lines[2]["step"]["actions"] == [{"action_id": "a-no-name", "event_ids": ["ev-1"]}]
    assert lines[3]["trajectory"]["agent"] == {"version": "1.0"}


def test_headerless_origin_rejection_and_truncation_not_implemented() -> None:
    """Verify headerless defaults, ``_origin`` propagation, bad record rejection, & truncation."""
    with pytest.raises(NotImplementedError, match="Phase 3 truncation is reserved for Wave 2"):
        consolidate([], truncation=cast(Any, "anything"))

    sc = StreamConsolidator()
    with pytest.raises(NotImplementedError, match="Phase 3 truncation is reserved for Wave 2"):
        sc.finalize(truncation=cast(Any, {"max_bytes": 1024}))

    with pytest.raises(ValueError, match="document_type='trajectories'"):
        sc.feed(MetaRecord(meta=DocumentMeta(document_type="trajectories")))
    with pytest.raises(ValueError, match="not allowed"):
        sc.feed(SessionRecord(session_id="s1", session=Session()))
    with pytest.raises(ValueError, match="not allowed"):
        sc.feed(
            TrajectoryRecord(
                trajectory_id="t1",
                trajectory=Trajectory(agent=AgentMetadata(name="a")),
            )
        )
    with pytest.raises(ValueError, match="not allowed"):
        sc.feed(StepRecord(trajectory_id="t1", step=Step(step_id=1, source="user")))

    # Headerless events stream defaults schema_version to ATIF-v2.0 and omits create_time.
    out = consolidate(
        [
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
            )
        ]
    )
    assert out.meta.schema_version == "ATIF-v2.0"
    assert out.meta.document_type == "trajectories"
    assert out.meta.create_time is None

    # Preserve AtifEventsDocument._origin on consolidate().
    ev_doc = AtifEventsDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="events"),
        events=[
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
            )
        ],
    )
    ev_doc._origin = Path("/tmp/synthetic.atif-e.jsonl")
    assert consolidate(ev_doc)._origin == Path("/tmp/synthetic.atif-e.jsonl")


# ---------------------------------------------------------------------------
# Round 1 Adversarial Review Regression Tests (B1, N1, N5, & Nits)
# ---------------------------------------------------------------------------


def test_r3_consecutive_compaction_boundaries_do_not_coalesce() -> None:
    """Two consecutive ``system`` compaction boundary events preserve both steps and ranges."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "e1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="turn 1")]),
        ),
        _ev(
            "e2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="reply 1")],
                stop_reason="completed",
            ),
        ),
        # First truncate boundary: e1..e1 (no summary).
        _ev(
            "e3",
            "2026-10-30T10:00:03Z",
            step=StepEvent(
                source="system",
                compaction=CompactionInfo(
                    boundary="truncate",
                    event_id_start="e1",
                    event_id_end="e1",
                ),
            ),
        ),
        # Second truncate boundary: e2..e2 (no summary) -> MUST NOT coalesce into e3!
        _ev(
            "e4",
            "2026-10-30T10:00:04Z",
            step=StepEvent(
                source="system",
                compaction=CompactionInfo(
                    boundary="truncate",
                    event_id_start="e2",
                    event_id_end="e2",
                ),
            ),
        ),
        # Distinct boundary carrying its own range AND summary -> MUST NOT coalesce into e4!
        _ev(
            "e5",
            "2026-10-30T10:00:05Z",
            step=StepEvent(
                source="system",
                compaction=CompactionInfo(
                    boundary="replace",
                    event_id_start="e1",
                    event_id_end="e2",
                    summary="new range summary",
                ),
            ),
        ),
        # Boundary without summary followed immediately by summary-only follow-up -> coalesces!
        _ev(
            "e6",
            "2026-10-30T10:00:06Z",
            step=StepEvent(
                source="system",
                compaction=CompactionInfo(
                    boundary="replace",
                    event_id_start="e1",
                    event_id_end="e2",
                ),
            ),
        ),
        _ev(
            "e7",
            "2026-10-30T10:00:07Z",
            step=StepEvent(
                source="system",
                compaction=CompactionInfo(summary="follow-up summary", tokens_after=120),
            ),
        ),
    ]
    out = consolidate(records)
    steps = out.trajectories[0].steps
    assert len(steps) == 6
    assert steps[2].event_ids == ["e3"]
    assert steps[2].compaction is not None
    assert (steps[2].compaction.event_id_start, steps[2].compaction.event_id_end) == ("e1", "e1")
    assert (steps[2].compaction.step_id_start, steps[2].compaction.step_id_end) == (1, 1)

    assert steps[3].event_ids == ["e4"]
    assert steps[3].compaction is not None
    assert (steps[3].compaction.event_id_start, steps[3].compaction.event_id_end) == ("e2", "e2")
    assert (steps[3].compaction.step_id_start, steps[3].compaction.step_id_end) == (2, 2)

    assert steps[4].event_ids == ["e5"]
    assert steps[4].compaction is not None
    assert steps[4].compaction.summary == "new range summary"

    assert steps[5].event_ids == ["e6", "e7"]
    assert steps[5].compaction is not None
    assert (steps[5].compaction.step_id_start, steps[5].compaction.step_id_end) == (1, 2)
    assert steps[5].compaction.summary == "follow-up summary"
    assert steps[5].compaction.tokens_after == 120


def test_delta_splice_when_branch_targets_non_step_minor_event_and_rejects_trajectory_target() -> (
    None
):
    """Forking at a post-Step-2 non-step ``ATIF-v2.1`` event sets ``parent_step_id=2``; targeting
    a ``{trajectory}`` patch event warns with ``consolidation-unknown-branch-target``."""
    non_step_minor = EventRecord(
        trajectory_id="traj-1",
        event=TrajectoryEvent.model_validate(
            {
                "event_id": "ev-3",
                "timestamp": "2026-10-30T10:00:03Z",
                "future_checkpoint": {"tags": ["checkpoint"]},
            }
        ),
    )
    # Case A: Displaced child produces 0 emitted steps (no-op R9 on user-only prefix).
    records_zero: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.1", document_type="events")),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="u1")]),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="u2")]),
        ),
        non_step_minor,
        # No-op R9 (no prior agent step) -> suffix has a step event so branch is kept, 0 new steps.
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            step=StepEvent(source="agent", metrics=StepMetrics(input_tokens=1, output_tokens=1)),
        ),
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            branch=EventBranch(after_event_id="ev-3", reason="rewind"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="trunk reply")],
                stop_reason="completed",
            ),
        ),
    ]
    delta_zero = consolidate(records_zero, self_contained=False)
    sc_zero = consolidate(records_zero, self_contained=True)
    child_zero = delta_zero.get_trajectory("traj-1#rewind-1")
    assert child_zero is not None
    assert child_zero.trajectory.parent_event_id == "ev-3"
    assert child_zero.trajectory.parent_step_id == 2
    assert child_zero.trajectory.parent_steps_excluded is True
    assert child_zero.trajectory.step_count == 0
    # Zero-step child fallback timestamps come from suffix event `ev-4`, not prefix `ev-0..ev-3`.
    assert child_zero.trajectory.start_time == "2026-10-30T10:00:04Z"
    assert child_zero.trajectory.end_time == "2026-10-30T10:00:04Z"

    spliced_zero = TreeIndex.from_document(delta_zero).resolve_delta_steps("traj-1#rewind-1")
    sc_child_zero = sc_zero.get_trajectory("traj-1#rewind-1")
    assert sc_child_zero is not None
    assert len(spliced_zero) == 2
    assert [_strip_step_provenance(s) for s in spliced_zero] == [
        _strip_step_provenance(s) for s in sc_child_zero.steps
    ]

    # Case B: Displaced child produces a non-empty step after the non-step fork anchor.
    records_nonempty: list[AtifRecord] = [
        *records_zero[:5],
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="branch reply")],
                stop_reason="cancelled",
            ),
        ),
        records_zero[6],
    ]
    delta_ne = consolidate(records_nonempty, self_contained=False)
    sc_ne = consolidate(records_nonempty, self_contained=True)
    child_ne = delta_ne.get_trajectory("traj-1#rewind-1")
    assert child_ne is not None
    assert child_ne.trajectory.parent_step_id == 2
    assert child_ne.trajectory.first_step_id == 3
    spliced_ne = TreeIndex.from_document(delta_ne).resolve_delta_steps("traj-1#rewind-1")
    sc_child_ne = sc_ne.get_trajectory("traj-1#rewind-1")
    assert sc_child_ne is not None
    assert [_strip_step_provenance(s) for s in spliced_ne] == [
        _strip_step_provenance(s) for s in sc_child_ne.steps
    ]

    # Case C: Targeting a `{trajectory}` patch event warns and appends linearly.
    traj_target_findings: list[Finding] = []
    traj_target_out = consolidate(
        [
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
            ),
            _ev(
                "ev-1",
                "2026-10-30T10:00:01Z",
                step=StepEvent(source="user", content=[ContentPartEvent(text="u1")]),
            ),
            _ev(
                "ev-2",
                "2026-10-30T10:00:02Z",
                branch=EventBranch(after_event_id="ev-0", reason="rewind"),
                step=StepEvent(source="user", content=[ContentPartEvent(text="u2")]),
            ),
        ],
        on_finding=traj_target_findings.append,
    )
    assert [f.rule_id for f in traj_target_findings] == ["consolidation-unknown-branch-target"]
    assert [t.trajectory_id for t in traj_target_out.trajectories] == ["traj-1"]
    assert len(traj_target_out.trajectories[0].steps) == 2


def test_noop_branch_targeting_current_head_creates_no_spurious_split() -> None:
    """``after_event_id == head`` records no displaced tip, avoiding spurious nested branches."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="u1")]),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="a1")],
                stop_reason="completed",
            ),
        ),
        # No-op branch: `after_event_id` is already the active head (`ev-2`).
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            branch=EventBranch(after_event_id="ev-2", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="a2")],
                stop_reason="completed",
            ),
        ),
        # Later rewind back to `ev-1` should displace `[ev-2, ev-3]` as ONE branch, not two!
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            branch=EventBranch(after_event_id="ev-1", reason="rewind"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="winner")],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    assert [t.trajectory_id for t in out.trajectories] == ["traj-1", "traj-1#rewind-1"]
    rewind = out.get_trajectory("traj-1#rewind-1")
    assert rewind is not None
    assert [s.message_text for s in rewind.steps] == ["a1", "a2"]


def test_displaced_child_ignores_trunk_outcome_fields_and_derives_own() -> None:
    """``{trajectory}`` outcome fields (``status``, ``error``, ``final_metrics``) are trunk-only."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(
                agent=AgentMetadataPatch(name="a"),
                status="running",
                error=ErrorInfo(code="TRANSIENT", message="pre-fork transient error"),
                final_metrics=FinalMetrics(total_steps=99, total_input_tokens=9999),
            ),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="go")]),
        ),
        # Retry 1: derives `cancelled` and 50 tokens from its own step.
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="cancelled try")],
                stop_reason="cancelled",
                metrics=StepMetrics(input_tokens=50, output_tokens=5),
            ),
        ),
        # Retry 2: mid-stream `{trajectory}` outcome patch stays trunk-only; retry 2 still derives.
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            branch=EventBranch(after_event_id="ev-1"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="cancelled try 2")],
                stop_reason="cancelled",
            ),
        ),
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            trajectory=TrajectoryPatch(
                status="failed",
                error=ErrorInfo(code="BUDGET", message="exceeded"),
                final_metrics=FinalMetrics(total_steps=2, total_input_tokens=77),
                tags=["shared-tag"],
            ),
        ),
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            branch=EventBranch(after_event_id="ev-1"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="done")],
                stop_reason="completed",
            ),
        ),
    ]
    out = consolidate(records)
    trunk = out.get_trajectory("traj-1")
    assert trunk is not None
    assert trunk.trajectory.status == "failed"
    assert trunk.trajectory.error == ErrorInfo(code="BUDGET", message="exceeded")
    assert trunk.trajectory.final_metrics is not None
    assert trunk.trajectory.final_metrics.total_input_tokens == 77
    assert trunk.trajectory.tags == ["shared-tag"]

    retry1 = out.get_trajectory("traj-1#retry-1")
    assert retry1 is not None
    assert retry1.trajectory.status == "cancelled"
    assert retry1.trajectory.error is None
    assert retry1.trajectory.tags == ["shared-tag"]
    assert retry1.trajectory.final_metrics is not None
    assert retry1.trajectory.final_metrics.total_steps == 1
    assert retry1.trajectory.final_metrics.total_input_tokens == 50

    retry2 = out.get_trajectory("traj-1#retry-2")
    assert retry2 is not None
    assert retry2.trajectory.status == "cancelled"
    assert retry2.trajectory.error is None
    assert retry2.trajectory.tags == ["shared-tag"]
    assert retry2.trajectory.final_metrics is None


def test_r9_new_response_id_and_observed_citations_or_error_open_new_step() -> None:
    """Verify ``R9`` new ``response_id`` registration and ``R10`` for ``citations``/``error``."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(action_id="c1")],
                actions=[ActionEvent(action_id="c1", name="Bash")],
            ),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            action=ActionEvent(action_id="c1", output=[ContentPartEvent(text="ok")]),
        ),
        # R9 with a new response_id attaches to Step 1 and adopts response_id.
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            response_id="late-resp",
            step=StepEvent(
                source="agent",
                metrics=StepMetrics(input_tokens=10, output_tokens=2),
            ),
        ),
        # OBSERVED event carrying citations only -> not R9; opens Step 2 via R10.
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            step=StepEvent(
                source="agent",
                citations=[Citation(uri="https://example.com")],
                stop_reason="completed",
            ),
        ),
        # Subsequent R5 referencing `late-resp` routes back to Step 1.
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            response_id="late-resp",
            step=StepEvent(source="agent", stop_reason="tools"),
        ),
    ]
    out = consolidate(records)
    steps = out.trajectories[0].steps
    assert len(steps) == 2
    assert steps[0].event_ids == ["ev-1", "ev-3", "ev-5"]
    assert steps[0].metrics is not None and steps[0].metrics.response_id == "late-resp"
    assert steps[0].stop_reason == "tools"
    assert steps[1].event_ids == ["ev-4"]
    assert len(steps[1].citations) == 1


def test_repeated_meta_compatible_silent_and_conflicting_schema_version_emits_finding() -> None:
    """Repeated compatible ``meta`` stays silent; conflicting ``schema_version`` reports ERROR."""
    base_records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="events")),
        MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="events")),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
    ]
    compat_findings: list[Finding] = []
    consolidate(base_records, on_finding=compat_findings.append)
    assert compat_findings == []

    conflict_sc = StreamConsolidator()
    conflict_sc.feed_all(
        [
            MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="events")),
            MetaRecord(meta=DocumentMeta(schema_version="ATIF-v2.1", document_type="events")),
            _ev(
                "ev-0",
                "2026-10-30T10:00:00Z",
                trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
            ),
        ]
    )
    out = conflict_sc.finalize()
    assert out.meta.schema_version == "ATIF-v2.0"
    assert len(conflict_sc.findings) == 1
    assert conflict_sc.findings[0].rule_id == "consolidation-invalid-event-payload"
    assert conflict_sc.findings[0].severity == Severity.ERROR
    assert conflict_sc.findings[0].line == 2
    assert conflict_sc.findings[0].field_path == "meta.schema_version"
    # Repeatable finalize() does not duplicate the conflicting-meta finding.
    conflict_sc.finalize()
    assert len(conflict_sc.findings) == 1


def test_fork_checkpoint_reuse_retry_heavy_benchmark_and_late_parent_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry-heavy DAG reuses fork checkpoints (O(N) event visits) without losing late updates."""
    import atif.consolidation as cons_mod

    # 1. 800 shared user steps + 20 one-step retries branching after ev-800 -> O(N) visits.
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="bench")),
        ),
    ]
    for i in range(1, 801):
        records.append(
            _ev(
                f"ev-{i}",
                f"2026-10-30T10:{i // 60:02d}:{i % 60:02d}Z",
                step=StepEvent(source="user", content=[ContentPartEvent(text=f"turn {i}")]),
            )
        )
    for r in range(1, 21):
        records.append(
            _ev(
                f"retry-{r}",
                "2026-10-30T10:30:00Z",
                branch=EventBranch(after_event_id="ev-800", reason="retry") if r > 1 else None,
                step=StepEvent(
                    source="agent",
                    content=[ContentPartEvent(text=f"attempt {r}")],
                    stop_reason="cancelled",
                ),
            )
        )
    records.append(
        _ev(
            "final",
            "2026-10-30T10:31:00Z",
            branch=EventBranch(after_event_id="ev-800", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="done")],
                stop_reason="completed",
            ),
        )
    )

    visit_count = 0
    orig_fold_single = cons_mod._fold_single_event

    def _counting_fold_single(*args: Any, **kwargs: Any) -> Any:
        nonlocal visit_count
        visit_count += 1
        return orig_fold_single(*args, **kwargs)

    monkeypatch.setattr(cons_mod, "_fold_single_event", _counting_fold_single)
    doc = consolidate(records)
    # 800 shared + 20 retries + 1 final = 821 events visited ONCE (`ev-0` `{trajectory}` is
    # accumulated off-prev in Phase 1, not folded in Phase 2 — never 16,842!).
    assert visit_count == 821
    assert len(doc.trajectories) == 21
    assert atif.validate_document(doc) == []

    trunk = doc.get_trajectory("traj-1")
    assert trunk is not None and len(trunk.steps) == 801
    for r in range(1, 21):
        child = doc.get_trajectory(f"traj-1#retry-{r}")
        assert child is not None
        assert child.trajectory.parent_steps_excluded is True
        assert child.trajectory.parent_step_id == 800
        assert child.trajectory.first_step_id == 801
        assert len(child.steps) == 1
        assert child.steps[0].message_text == f"attempt {r}"

    # 2. Late parent update AFTER the fork must NOT leak into child's checkpoint or cause
    #    Delta trimming to drop the diverged step!
    late_update_records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="demo")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="run")]),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(action_id="a1")],
                actions=[ActionEvent(action_id="a1", name="Bash")],
                stop_reason="tools",
            ),
        ),
        # Displaced branch forks after ev-2 and takes a different step 3 without a1 output.
        _ev(
            "ev-3-old",
            "2026-10-30T10:00:03Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="abandoned")],
                stop_reason="cancelled",
            ),
        ),
        # Trunk branches back to ev-2, then receives a LATE R2 action output updating Step 2!
        _ev(
            "ev-3-branch",
            "2026-10-30T10:00:04Z",
            branch=EventBranch(after_event_id="ev-2", reason="retry"),
        ),
        _ev(
            "ev-4-late-r2",
            "2026-10-30T10:00:05Z",
            action=ActionEvent(action_id="a1", output=[ContentPartEvent(text="late output")]),
        ),
        _ev(
            "ev-5-final",
            "2026-10-30T10:00:06Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="trunk final")],
                stop_reason="completed",
            ),
        ),
    ]
    late_doc = consolidate(late_update_records)
    assert atif.validate_document(late_doc) == []
    late_trunk = late_doc.get_trajectory("traj-1")
    late_child = late_doc.get_trajectory("traj-1#retry-1")
    assert late_trunk is not None and late_child is not None
    # Trunk's Step 2 has the late R2 output; child's Step 2 MUST NOT have it and MUST be emitted
    # (first_step_id=2, original_trajectory_id="traj-1") because it diverged from trunk's Step 2.
    assert late_trunk.steps[1].actions[0].output[0].text == "late output"
    assert late_child.trajectory.first_step_id == 2
    assert late_child.trajectory.parent_steps_excluded is True
    assert late_child.steps[0].step_id == 2
    assert late_child.steps[0].original_trajectory_id == "traj-1"
    assert late_child.steps[0].actions[0].output == []


def test_explicit_worker_retargets_to_displaced_owner_of_spawning_action() -> None:
    """Worker spawned before a rewind re-targets parent_trajectory_id to main#retry-1."""
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "m-0",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="orchestrator")),
        ),
        _ev(
            "m-1",
            "2026-10-30T10:00:01Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="delegate work")]),
        ),
        # Step 2 on main spawns worker via spawn-1.
        _ev(
            "m-2",
            "2026-10-30T10:00:02Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(action_id="spawn-1")],
                actions=[ActionEvent(action_id="spawn-1", name="spawn_worker")],
                stop_reason="tools",
            ),
        ),
        # Explicit worker declares parent_trajectory_id="main" and parent_action_id="spawn-1".
        _ev(
            "w-0",
            "2026-10-30T10:00:03Z",
            trajectory_id="worker",
            session_id="sess-1",
            trajectory=TrajectoryPatch(
                parent_trajectory_id="main",
                parent_reason="subagent",
                parent_action_id="spawn-1",
                agent=AgentMetadataPatch(name="sub-worker"),
            ),
        ),
        _ev(
            "w-1",
            "2026-10-30T10:00:04Z",
            trajectory_id="worker",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="worker done")],
                stop_reason="completed",
            ),
        ),
        # Main rewinds past step 2 (displacing m-2 + spawn-1 into main#retry-1).
        _ev(
            "m-3",
            "2026-10-30T10:00:05Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="m-1", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="handled directly without worker")],
                stop_reason="completed",
            ),
        ),
    ]

    for self_contained in (False, True):
        doc = consolidate(records, self_contained=self_contained)
        assert atif.validate_document(doc) == []
        assert atif.validate_bytes(atif.dumps(doc)) == []

        retry = doc.get_trajectory("main#retry-1")
        worker = doc.get_trajectory("worker")
        assert retry is not None and worker is not None
        assert worker.trajectory.parent_trajectory_id == "main#retry-1"
        assert worker.trajectory.parent_action_id == "spawn-1"
        assert worker.trajectory.parent_step_id == 2
        assert worker.trajectory.ancestor_trajectory_ids == ["main", "main#retry-1"]
        assert worker.trajectory.trajectory_depth == 2
        assert retry.trajectory.child_trajectory_ids == ["worker"]


def test_consolidation_omits_create_time_unless_explicitly_supplied() -> None:
    """Output meta.create_time is None by default and never copied from input events meta."""
    records: list[AtifRecord] = [
        MetaRecord(
            meta=DocumentMeta(
                schema_version="ATIF-v2.0",
                document_type="events",
                create_time="2026-10-30T18:00:00Z",
            )
        ),
        _ev(
            "ev-0",
            "2026-10-30T18:00:01Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="demo")),
        ),
    ]

    default_out = consolidate(records)
    assert default_out.meta.create_time is None
    assert atif.validate_document(default_out) == []

    explicit_out = consolidate(records, create_time="2026-10-30T18:00:07Z")
    assert explicit_out.meta.create_time == "2026-10-30T18:00:07Z"
    assert atif.validate_document(explicit_out) == []


def test_explicit_event_linked_worker_retargets_to_displaced_branch() -> None:
    """Event-linked worker retargets to main#retry-1 when its spawn event is displaced."""
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "e0",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="orchestrator")),
        ),
        _ev(
            "e1",
            "2026-10-30T10:00:01Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="do task")]),
        ),
        # Step 2 on main is displaced when main later rewinds to e1.
        _ev(
            "e2",
            "2026-10-30T10:00:02Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="spawning event-linked worker")],
                stop_reason="completed",
            ),
        ),
        # Event-linked worker omits parent_action_id and sets only parent_event_id="e2".
        _ev(
            "w-0",
            "2026-10-30T10:00:03Z",
            trajectory_id="worker",
            session_id="sess-1",
            trajectory=TrajectoryPatch(
                parent_trajectory_id="main",
                parent_reason="subagent",
                parent_event_id="e2",
                agent=AgentMetadataPatch(name="sub-worker"),
            ),
        ),
        _ev(
            "w-1",
            "2026-10-30T10:00:04Z",
            trajectory_id="worker",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="worker finished")],
                stop_reason="completed",
            ),
        ),
        # Pre-fork event-linked worker (parent_event_id="e1") MUST remain on main step 1.
        _ev(
            "p-0",
            "2026-10-30T10:00:04Z",
            trajectory_id="prefork-worker",
            session_id="sess-1",
            trajectory=TrajectoryPatch(
                parent_trajectory_id="main",
                parent_reason="subagent",
                parent_event_id="e1",
                agent=AgentMetadataPatch(name="prefork-sub"),
            ),
        ),
        _ev(
            "p-1",
            "2026-10-30T10:00:04Z",
            trajectory_id="prefork-worker",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="prefork finished")],
                stop_reason="completed",
            ),
        ),
        # Main rewinds to e1, moving e2 onto step 2 of main#retry-1.
        _ev(
            "e3",
            "2026-10-30T10:00:05Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="e1", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="retried directly")],
                stop_reason="completed",
            ),
        ),
    ]

    for self_contained in (False, True):
        doc = consolidate(records, self_contained=self_contained)
        assert atif.validate_document(doc) == []
        assert atif.validate_bytes(atif.dumps(doc)) == []

        retry = doc.get_trajectory("main#retry-1")
        worker = doc.get_trajectory("worker")
        prefork_worker = doc.get_trajectory("prefork-worker")
        assert retry is not None and worker is not None and prefork_worker is not None

        assert worker.trajectory.parent_trajectory_id == "main#retry-1"
        assert worker.trajectory.parent_action_id is None
        assert worker.trajectory.parent_event_id == "e2"
        assert worker.trajectory.parent_step_id == 2
        assert worker.trajectory.ancestor_trajectory_ids == ["main", "main#retry-1"]
        assert worker.trajectory.trajectory_depth == 2
        assert retry.trajectory.child_trajectory_ids == ["worker"]

        assert prefork_worker.trajectory.parent_trajectory_id == "main"
        assert prefork_worker.trajectory.parent_step_id == 1
        assert prefork_worker.trajectory.ancestor_trajectory_ids == ["main"]
        assert prefork_worker.trajectory.trajectory_depth == 1


def test_principal_and_error_info_merge_and_sticky_action_errored() -> None:
    """``Principal``/``ErrorInfo`` merge cleanly; ``Action.error`` implies sticky ``errored``."""
    records: list[AtifRecord] = [
        EventRecord(
            session_id="sess-1",
            event=TrajectoryEvent(
                event_id="s-0",
                timestamp="2026-10-30T10:00:00Z",
                session=SessionPatch(
                    principal=Principal(identifier="alice", extensions={"com.example.a": {"v": 1}})
                ),
            ),
        ),
        EventRecord(
            session_id="sess-1",
            event=TrajectoryEvent(
                event_id="s-1",
                timestamp="2026-10-30T10:00:00Z",
                session=SessionPatch(principal=Principal(extensions={"com.example.b": {"v": 2}})),
            ),
        ),
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            session_id="sess-1",
            trajectory=TrajectoryPatch(
                agent=AgentMetadataPatch(name="a"),
                principal=Principal(identifier="svc-bot"),
                error=ErrorInfo(code="E_INIT"),
            ),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(type="action", action_id="act-1")],
                actions=[ActionEvent(action_id="act-1", name="Bash")],
                error=ErrorInfo(code="E_STEP"),
            ),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            session_id="sess-1",
            action=ActionEvent(action_id="act-1", error=ErrorInfo(code="E_CMD")),
        ),
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            session_id="sess-1",
            action=ActionEvent(
                action_id="act-1",
                errored=False,
                error=ErrorInfo(message="command failed"),
            ),
        ),
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            session_id="sess-1",
            trajectory=TrajectoryPatch(error=ErrorInfo(message="fatal")),
        ),
    ]
    out = consolidate(records)
    assert atif.validate_document(out) == []
    assert out.sessions[0].session.principal == Principal(
        identifier="alice",
        extensions={"com.example.a": {"v": 1}, "com.example.b": {"v": 2}},
    )
    traj = out.trajectories[0]
    assert traj.trajectory.principal == Principal(identifier="svc-bot")
    assert traj.trajectory.error == ErrorInfo(code="E_INIT", message="fatal")
    step = traj.steps[0]
    assert step.error == ErrorInfo(code="E_STEP")
    act = step.actions[0]
    assert act.errored is True
    assert act.error == ErrorInfo(code="E_CMD", message="command failed")


def test_late_action_routes_to_owning_nested_displaced_branch() -> None:
    """In nested branch-off-a-branch, a late ``{action}`` routes to the exact owning branch."""
    records: list[AtifRecord] = [
        _ev(
            "ev-0",
            "2026-10-30T10:00:00Z",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="a")),
        ),
        _ev(
            "ev-1",
            "2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="start")]),
        ),
        _ev(
            "ev-2",
            "2026-10-30T10:00:02Z",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(type="action", action_id="a1")],
                actions=[ActionEvent(action_id="a1", name="Bash")],
                stop_reason="tools",
            ),
        ),
        _ev(
            "ev-3",
            "2026-10-30T10:00:03Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="follow-up on branch 1")]),
        ),
        # Branch 1 off `ev-2` displaces `ev-3` (which owns `ev-2` once `ev-1` is rewound below).
        _ev(
            "ev-4",
            "2026-10-30T10:00:04Z",
            branch=EventBranch(after_event_id="ev-2", reason="rewind"),
            step=StepEvent(
                source="user", content=[ContentPartEvent(text="alt follow-up on grandchild")]
            ),
        ),
        # Branch 2 off `ev-1` displaces `ev-4` onto grandchild; trunk only keeps `[ev-1, ev-5]`.
        _ev(
            "ev-5",
            "2026-10-30T10:00:05Z",
            branch=EventBranch(after_event_id="ev-1", reason="rewind"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="clean trunk")],
                stop_reason="completed",
            ),
        ),
        # Late `{action}` for `a1` (declared in `ev-2`) must route to `traj-1#rewind-1`.
        _ev(
            "ev-6",
            "2026-10-30T10:00:06Z",
            action=ActionEvent(
                action_id="a1",
                output=[ContentPartEvent(type="text", text="late result")],
            ),
        ),
    ]
    out = consolidate(records)
    assert atif.validate_document(out) == []
    trunk = out.get_trajectory("traj-1")
    branch1 = out.get_trajectory("traj-1#rewind-1")
    grandchild = out.get_trajectory("traj-1#rewind-1#rewind-1")
    assert trunk is not None and branch1 is not None and grandchild is not None
    assert [s.step_id for s in trunk.steps] == [1, 2]
    assert trunk.steps[1].message_text == "clean trunk"
    # `branch1` owns `ev-2` and receives `ev-6` on `a1`.
    b1_step2 = next(s for s in branch1.steps if s.step_id == 2)
    assert b1_step2.actions[0].event_ids == ["ev-2", "ev-6"]
    assert b1_step2.actions[0].output[0].text == "late result"
    # `grandchild` forked at `ev-2` before `ev-6`, so its Step 2 stays fork-consistent (no `ev-6`).
    gc_step2 = next(s for s in grandchild.steps if s.step_id == 2)
    assert gc_step2.actions[0].event_ids == ["ev-2"]
    assert gc_step2.actions[0].output == []


def test_late_action_on_displaced_branch_with_retargeted_subagent() -> None:
    """Late ``{action}`` on displaced spawning action routes to retry while worker retargets too."""
    records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "m-0",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="orchestrator")),
        ),
        _ev(
            "m-1",
            "2026-10-30T10:00:01Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="delegate")]),
        ),
        _ev(
            "m-2",
            "2026-10-30T10:00:02Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(action_id="spawn-1")],
                actions=[ActionEvent(action_id="spawn-1", name="spawn_worker")],
                stop_reason="tools",
            ),
        ),
        _ev(
            "w-0",
            "2026-10-30T10:00:03Z",
            trajectory_id="worker",
            session_id="sess-1",
            trajectory=TrajectoryPatch(
                parent_trajectory_id="main",
                parent_reason="subagent",
                parent_action_id="spawn-1",
                agent=AgentMetadataPatch(name="sub-worker"),
            ),
        ),
        _ev(
            "w-1",
            "2026-10-30T10:00:04Z",
            trajectory_id="worker",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="worker done")],
                stop_reason="completed",
            ),
        ),
        # Main rewinds past m-2, displacing spawn-1 into main#retry-1.
        _ev(
            "m-3",
            "2026-10-30T10:00:05Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="m-1", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="retried directly")],
                stop_reason="completed",
            ),
        ),
        # Late `{action}` for displaced spawn-1 arrives AFTER the rewind!
        _ev(
            "m-4",
            "2026-10-30T10:00:06Z",
            trajectory_id="main",
            session_id="sess-1",
            action=ActionEvent(
                action_id="spawn-1",
                output=[ContentPartEvent(type="text", text="worker returned")],
                error=ErrorInfo(code="ABORTED", message="superseded"),
            ),
        ),
    ]
    doc = consolidate(records)
    assert atif.validate_document(doc) == []
    main = doc.get_trajectory("main")
    retry = doc.get_trajectory("main#retry-1")
    worker = doc.get_trajectory("worker")
    assert main is not None and retry is not None and worker is not None
    assert [s.step_id for s in main.steps] == [1, 2]
    assert retry.steps[0].actions[0].event_ids == ["m-2", "m-4"]
    assert retry.steps[0].actions[0].errored is True
    assert retry.steps[0].actions[0].error == ErrorInfo(code="ABORTED", message="superseded")
    assert worker.trajectory.parent_trajectory_id == "main#retry-1"
    assert worker.trajectory.parent_step_id == 2
    assert retry.trajectory.child_trajectory_ids == ["worker"]


@pytest.mark.parametrize("self_contained", [False, True])
def test_worker_parent_event_id_on_non_step_patch_and_branch_alias(self_contained: bool) -> None:
    """Non-step parent_event_id ({trajectory} patch or branch alias) resolves parent_step_id."""

    def _worker(tid: str, parent_eid: str, ts: str) -> list[AtifRecord]:
        return [
            _ev(
                f"{tid}-0",
                ts,
                trajectory_id=tid,
                session_id="sess-1",
                trajectory=TrajectoryPatch(
                    parent_trajectory_id="main",
                    parent_reason="subagent",
                    parent_event_id=parent_eid,
                    agent=AgentMetadataPatch(name=f"agent-{tid}"),
                ),
            ),
            _ev(
                f"{tid}-1",
                ts,
                trajectory_id=tid,
                session_id="sess-1",
                step=StepEvent(
                    source="agent",
                    content=[ContentPartEvent(text="done")],
                    stop_reason="completed",
                ),
            ),
        ]

    # 1-3. Trunk trajectory patch, standalone branch alias (and chained alias), pre-step patch,
    #      and root branch alias.
    linear_records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "e0",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="orchestrator")),
        ),
        _ev(
            "b-root",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(reason="rewind"),
        ),
        _ev(
            "e0-after-root",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(tags=["pre-step"]),
        ),
        _ev(
            "e1",
            "2026-10-30T10:00:01Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="start")]),
        ),
        _ev(
            "e2",
            "2026-10-30T10:00:02Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="step two")],
                stop_reason="completed",
            ),
        ),
        _ev(
            "e3-patch",
            "2026-10-30T10:00:03Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(tags=["mid-run"]),
        ),
        _ev(
            "b1",
            "2026-10-30T10:00:04Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="e2", reason="rewind"),
        ),
        _ev(
            "b2",
            "2026-10-30T10:00:05Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="b1", reason="rewind"),
        ),
        *_worker("w-pre", "e0", "2026-10-30T10:00:06Z"),
        *_worker("w-root", "b-root", "2026-10-30T10:00:06Z"),
        *_worker("w-root-patch", "e0-after-root", "2026-10-30T10:00:06Z"),
        *_worker("w-patch", "e3-patch", "2026-10-30T10:00:06Z"),
        *_worker("w-alias", "b1", "2026-10-30T10:00:06Z"),
        *_worker("w-alias-chain", "b2", "2026-10-30T10:00:06Z"),
    ]
    doc = consolidate(linear_records, self_contained=self_contained)
    assert atif.validate_document(doc) == []
    for wid, expected_eid, expected_step in [
        ("w-pre", "e0", None),
        ("w-root", "b-root", None),
        ("w-root-patch", "e0-after-root", None),
        ("w-patch", "e3-patch", 2),
        ("w-alias", "b1", 2),
        ("w-alias-chain", "b2", 2),
    ]:
        tws = doc.get_trajectory(wid)
        assert tws is not None
        assert tws.trajectory.parent_trajectory_id == "main"
        assert tws.trajectory.parent_event_id == expected_eid
        assert tws.trajectory.parent_step_id == expected_step

    # 4. Displaced branch: {trajectory} patch and standalone branch alias anchored on displaced e2
    #    retarget to main#retry-1 and resolve parent_step_id == 2 while keeping parent_event_id.
    displaced_records: list[AtifRecord] = [
        MetaRecord(meta=DocumentMeta(document_type="events")),
        _ev(
            "e0",
            "2026-10-30T10:00:00Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(agent=AgentMetadataPatch(name="orchestrator")),
        ),
        _ev(
            "e1",
            "2026-10-30T10:00:01Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(source="user", content=[ContentPartEvent(text="start")]),
        ),
        _ev(
            "e2",
            "2026-10-30T10:00:02Z",
            trajectory_id="main",
            session_id="sess-1",
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="attempt 1")],
                stop_reason="completed",
            ),
        ),
        _ev(
            "e3-patch",
            "2026-10-30T10:00:03Z",
            trajectory_id="main",
            session_id="sess-1",
            trajectory=TrajectoryPatch(tags=["attempt-1"]),
        ),
        _ev(
            "e3-alias",
            "2026-10-30T10:00:03Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="e2", reason="rewind"),
        ),
        *_worker("w-disp-patch", "e3-patch", "2026-10-30T10:00:04Z"),
        *_worker("w-disp-alias", "e3-alias", "2026-10-30T10:00:04Z"),
        _ev(
            "e4",
            "2026-10-30T10:00:05Z",
            trajectory_id="main",
            session_id="sess-1",
            branch=EventBranch(after_event_id="e1", reason="retry"),
            step=StepEvent(
                source="agent",
                content=[ContentPartEvent(text="attempt 2")],
                stop_reason="completed",
            ),
        ),
    ]
    disp_doc = consolidate(displaced_records, self_contained=self_contained)
    assert atif.validate_document(disp_doc) == []
    retry = disp_doc.get_trajectory("main#retry-1")
    assert retry is not None
    assert sorted(retry.trajectory.child_trajectory_ids) == ["w-disp-alias", "w-disp-patch"]
    for wid, expected_eid in [("w-disp-patch", "e3-patch"), ("w-disp-alias", "e3-alias")]:
        tws = disp_doc.get_trajectory(wid)
        assert tws is not None
        assert tws.trajectory.parent_trajectory_id == "main#retry-1"
        assert tws.trajectory.parent_event_id == expected_eid
        assert tws.trajectory.parent_step_id == 2
        assert "parent_step_id" in tws.trajectory.model_fields_set


@pytest.mark.parametrize("self_contained", [False, True])
def test_consolidate_rewind_to_late_displaced_action_fixture(self_contained: bool) -> None:
    """Shared rewind-to-late-displaced-action-result fixture consolidates and validates cleanly."""
    fixture = (
        Path(__file__).resolve().parents[4]
        / "conformance/v2/events/valid/rewind-to-late-displaced-action-result/input.atif-e.jsonl"
    )
    ev_doc = atif.load(fixture)
    assert isinstance(ev_doc, AtifEventsDocument)
    assert atif.validate(fixture) == []
    out = consolidate(ev_doc, self_contained=self_contained)
    assert atif.validate_document(out) == []
    main = out.get_trajectory("traj-1")
    rewind = out.get_trajectory("traj-1#rewind-1")
    assert main is not None and rewind is not None
    assert [s.step_id for s in main.steps] == [1, 2]
    assert [a.action_id for a in main.steps[1].actions] == ["a"]
    assert main.steps[1].actions[0].event_ids == ["e2", "e4"]
    assert any(p.type == "action" and p.action_id == "a" for p in main.steps[1].content)

"""Unit and property tests for standalone Phase 3 hydration (``atif.hydration``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel

import atif
from atif.hydration import MAX_CANONICAL_DEPTH, TreeIndex, hydrate, hydrate_trajectory
from atif.v2.canonical_actions import (
    CanonicalAction,
    CanonicalFileRead,
    CanonicalMcpProvenance,
    CanonicalMultiAction,
    CanonicalShellCommand,
    CanonicalSubagent,
)
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.models import (
    Action,
    AgentMetadata,
    CompactionInfo,
    ContentPart,
    DocumentMeta,
    FinalMetrics,
    GranularTokenUsage,
    MediaSource,
    ModelMetadata,
    ReasoningContent,
    Session,
    Step,
    StepMetrics,
    Trajectory,
)
from atif.v2.records import ExtensionRecord, SessionRecord, UnknownRecord

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFORMANCE_DIR = REPO_ROOT / "conformance"
EXAMPLES_DIR = REPO_ROOT / "spec" / "v2.0" / "examples"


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
                        # `_record_order` intentionally holds refs to the document's own records.
                        continue
                    if pk == "_step_envelopes":
                        for env_key, (_, _, env_extra) in pv.items():
                            if env_extra:
                                stack.append((env_extra, f"{path}._step_envelopes[{env_key}]"))
                        continue
                    stack.append((pv, f"{path}.{pk}"))
    return found


def _make_doc(
    trajectories: list[TrajectoryWithSteps],
    *,
    sessions: list[SessionRecord] | None = None,
    extensions: list[ExtensionRecord] | None = None,
    unknown_records: list[UnknownRecord] | None = None,
    schema_version: str = "ATIF-v2.0",
    create_time: str | None = "2026-10-30T12:00:00Z",
) -> AtifTrajectoriesDocument:
    return AtifTrajectoriesDocument(
        meta=DocumentMeta(
            schema_version=schema_version,
            document_type="trajectories",
            create_time=create_time,
        ),
        sessions=sessions or [],
        trajectories=trajectories,
        extensions=extensions or [],
        unknown_records=unknown_records or [],
    )


def _all_corpus_trajectory_files() -> list[Path]:
    files: list[Path] = []
    if EXAMPLES_DIR.is_dir():
        files.extend(sorted(EXAMPLES_DIR.glob("*.atif.jsonl")))
    for rel in (
        "v2/hydration",
        "v2/trajectories/valid",
        "v2/consolidation",
    ):
        base = CONFORMANCE_DIR / rel
        if base.is_dir():
            for path in sorted(base.rglob("*.atif.jsonl")):
                case_json = path.parent / "case.json"
                if rel == "v2/consolidation" and case_json.is_file():
                    meta = json.loads(case_json.read_text(encoding="utf-8"))
                    if meta.get("allow_invalid_output") is True:
                        continue
                files.append(path)
    return files


_CORPUS_FILES = _all_corpus_trajectory_files()


@pytest.mark.skipif(not _CORPUS_FILES, reason="repo conformance/spec fixtures absent")
@pytest.mark.parametrize("recompute", [False, True])
@pytest.mark.parametrize("fixture_path", _CORPUS_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_hydrate_is_idempotent_across_all_repo_trajectories(
    fixture_path: Path, recompute: bool
) -> None:
    """``hydrate(hydrate(x)) == hydrate(x)`` holds for both ``recompute`` modes across fixtures."""
    doc = atif.load(fixture_path, format="v2_trajectories")
    assert isinstance(doc, AtifTrajectoriesDocument)

    first = hydrate(doc, recompute=recompute)
    second = hydrate(first, recompute=recompute)

    assert second == first
    assert atif.dumps(second) == atif.dumps(first)


def test_hydrate_purity_and_zero_shared_mutable_subobjects() -> None:
    """Output shares zero mutable objects with input, across trajectories, or with manifest."""
    shared_ext: dict[str, dict[str, Any]] = {"com.example.shared": {"nested": [1, 2, {"a": "b"}]}}
    shared_model = ModelMetadata(name="claude-sonnet-4-5", parameters={"temp": 0.2})
    shared_step = Step(
        step_id=1,
        source="agent",
        start_time="2026-10-30T12:00:01Z",
        end_time="2026-10-30T12:00:02Z",
        content=[ContentPart(type="text", text="hello", extensions=shared_ext)],
        actions=[
            Action(
                action_id="a1",
                name="run",
                arguments={"flags": ["-v"]},
                extensions=shared_ext,
            )
        ],
        stop_reason="completed",
        metrics=StepMetrics(input_tokens=10, output_tokens=5, cost_usd=0.01),
    )

    t1 = TrajectoryWithSteps(
        session_id="sess-1",
        trajectory_id="t1",
        trajectory=Trajectory(
            agent=AgentMetadata(name="agent-a", model=shared_model),
            extensions=shared_ext,
            custom_extra={"items": [1, 2]},
        ),
        steps=[shared_step],
    )
    t2 = TrajectoryWithSteps(
        session_id="sess-1",
        trajectory_id="t2",
        trajectory=Trajectory(
            parent_trajectory_id="t1",
            agent=AgentMetadata(name="agent-a", model=shared_model),
            extensions=shared_ext,
        ),
        steps=[shared_step],
    )
    sess = SessionRecord(
        session_id="sess-1",
        session=Session(title="s", tags=["tag-1"], extensions=shared_ext),
    )
    doc = _make_doc([t1, t2], sessions=[sess])
    before_bytes = atif.dumps(doc)

    hydrated = hydrate(doc)

    # Input untouched.
    assert atif.dumps(doc) == before_bytes
    assert doc.meta.manifest is None
    assert doc.trajectories[0].trajectory.step_count is None

    in_ids = {obj_id for obj_id, _ in _collect_mutable_ids(doc)}
    out_entries = _collect_mutable_ids(hydrated)
    out_ids = [obj_id for obj_id, _ in out_entries]

    # Zero mutable objects shared between input and output.
    assert in_ids.isdisjoint(out_ids)

    # Zero mutable objects aliased anywhere inside output (trajectories, steps, or manifest).
    seen: dict[int, str] = {}
    for obj_id, path in out_entries:
        assert obj_id not in seen, f"Aliased mutable object between {seen[obj_id]} and {path}"
        seen[obj_id] = path

    # Mutating output never leaks back to input or manifest.
    hydrated.sessions[0].session.tags.append("mutated")
    t0_ext = hydrated.trajectories[0].trajectory.extensions
    assert t0_ext is not None
    t0_ext["com.example.shared"]["nested"].append(99)
    a0_args = hydrated.trajectories[0].steps[0].actions[0].arguments
    assert a0_args is not None
    a0_args["flags"].append("--x")
    assert atif.dumps(doc) == before_bytes
    assert hydrated.meta.manifest is not None
    assert hydrated.meta.manifest.sessions[0].session.tags == ["tag-1"]


def test_hydrate_trajectory_purity_and_zero_aliasing() -> None:
    """Standalone ``hydrate_trajectory`` never mutates or aliases caller inputs."""
    shared_args: dict[str, Any] = {"nested": ["x"]}
    entry = TrajectoryWithSteps(
        trajectory_id="solo",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                actions=[
                    Action(action_id="a1", name="t1", arguments=shared_args),
                    Action(action_id="a2", name="t2", arguments=shared_args),
                ],
                stop_reason="completed",
            )
        ],
    )
    out = hydrate_trajectory(entry)
    assert entry.trajectory.step_count is None
    assert out.trajectory.step_count == 1
    assert out.trajectory.ancestor_trajectory_ids == []
    assert out.trajectory.trajectory_depth == 0

    in_ids = {obj_id for obj_id, _ in _collect_mutable_ids(entry)}
    out_entries = _collect_mutable_ids(out)
    assert in_ids.isdisjoint(obj_id for obj_id, _ in out_entries)
    assert len({obj_id for obj_id, _ in out_entries}) == len(out_entries)


def test_parent_trajectory_id_cycles_terminate_and_preserve_ancestry() -> None:
    """Self-loop, 2/3-cycles, and cycle descendants terminate without fabricating lineage."""
    specs = [
        ("self", "self", 7, ["keep-self"], 9, ["keep-child"]),
        ("a2", "b2", 1, ["keep-a2"], 2, ["b2"]),
        ("b2", "a2", 2, None, None, ["a2"]),
        ("a3", "c3", None, ["keep-a3"], 3, []),
        ("b3", "a3", None, None, None, []),
        ("c3", "b3", None, None, None, []),
        ("desc", "a2", 5, ["keep-desc"], 4, []),
    ]
    entries = []
    for tid, pid, pstep, anc, depth, children in specs:
        traj = Trajectory(
            parent_trajectory_id=pid,
            parent_step_id=pstep,
            ancestor_trajectory_ids=anc,
            trajectory_depth=depth,
            agent=AgentMetadata(name="demo"),
        )
        if children:
            traj.child_trajectory_ids = list(children)
        entries.append(
            TrajectoryWithSteps(
                trajectory_id=tid,
                trajectory=traj,
                steps=[Step(step_id=1, source="agent", stop_reason="completed")],
            )
        )

    doc = _make_doc(entries)
    tree = TreeIndex.from_document(doc)
    for tid, *_ in specs:
        assert tree.has_cycle(tid) is True
        assert tree.ancestors_of(tid) is None
        assert tree.depth_of(tid) is None

    hydrated = hydrate(doc)
    for tid, _, pstep, anc, depth, children in specs:
        got = hydrated.get_trajectory(tid)
        assert got is not None
        assert got.trajectory.parent_step_id == pstep
        assert got.trajectory.ancestor_trajectory_ids == anc
        assert got.trajectory.trajectory_depth == depth
        assert got.trajectory.child_trajectory_ids == children
        assert got.trajectory.step_count == 1
        assert got.trajectory.first_step_id == 1
        assert got.trajectory.status == "completed"


def test_deep_canonical_multi_nesting_500_levels_no_recursion_error() -> None:
    """Iterative cloning and depth-64 canonical walking handle 500-level ``multi`` trees.

    Valid wire files cap ``CanonicalMultiAction`` nesting at 64; Pydantic serialization
    (``dumps()``) and recursive ``BaseModel.__eq__`` remain bounded by Pydantic's recursion limit.
    """
    leaf = CanonicalAction(shell_command=CanonicalShellCommand(command="echo deep"))
    cur = leaf
    depth_count = 500
    for _ in range(depth_count):
        cur = CanonicalAction(multi=CanonicalMultiAction(actions=[cur]))

    root_entry = TrajectoryWithSteps(
        trajectory_id="deep",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                actions=[Action(action_id="a1", name="batch", canonical=cur)],
                stop_reason="completed",
            )
        ],
    )
    delta_child = TrajectoryWithSteps(
        trajectory_id="deep-delta",
        trajectory=Trajectory(
            parent_trajectory_id="deep",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=2, source="agent", stop_reason="completed")],
    )
    doc = _make_doc([root_entry, delta_child])

    hydrated = hydrate(doc)
    assert root_entry.steps[0].actions[0].canonical is not None
    assert root_entry.steps[0].actions[0].canonical.type is None

    in_node: CanonicalAction | None = cur
    out_node: CanonicalAction | None = hydrated.trajectories[0].steps[0].actions[0].canonical
    for level in range(depth_count + 1):
        assert in_node is not None and out_node is not None
        assert out_node is not in_node
        if level <= MAX_CANONICAL_DEPTH:
            assert out_node.type == "multi"
        else:
            assert out_node.type is None
        if level < depth_count:
            assert in_node.multi is not None and in_node.multi.actions
            assert out_node.multi is not None and out_node.multi.actions
            assert out_node.multi is not in_node.multi
            in_node = in_node.multi.actions[0]
            out_node = out_node.multi.actions[0]

    # TreeIndex.resolve_delta_steps also clones 500-level steps iteratively without RecursionError.
    resolved = TreeIndex.from_document(hydrated).resolve_delta_steps("deep-delta")
    assert [s.step_id for s in resolved] == [1, 2]
    hydrated_canon = hydrated.trajectories[0].steps[0].actions[0].canonical
    assert resolved[0].actions[0].canonical is not hydrated_canon


def test_content_part_and_canonical_action_type_inference() -> None:
    """Infers missing/mismatched ``type`` while preserving unknown ``ATIF-v2.x`` parts/variants."""
    parts = [
        ContentPart.model_construct(type=None, text="hello"),
        ContentPart(type="text", reasoning=ReasoningContent(text="think")),
        ContentPart.model_construct(type=None, data={"k": 1}),
        ContentPart.model_construct(
            type=None, source=MediaSource(media_type="IMAGE/PNG", uri="a.png")
        ),
        ContentPart.model_construct(
            type=None, source=MediaSource(media_type="audio/mpeg", uri="a.mp3")
        ),
        ContentPart.model_construct(
            type=None, source=MediaSource(media_type="video/webm", uri="a.webm")
        ),
        ContentPart.model_construct(
            type=None, source=MediaSource(media_type="application/pdf", uri="a.pdf")
        ),
        ContentPart.model_construct(
            type=None, source=MediaSource(media_type="text/markdown", uri="a.md")
        ),
        ContentPart.model_construct(type=None, action_id="a1"),
        # Unknown ATIF-v2.1 part with zero known payload keys -> preserve type verbatim.
        ContentPart(type="hologram", hologram={"url": "https://example.com/h"}),
        # Ambiguous multi-payload part -> preserve existing type untouched.
        ContentPart(type="custom", text="x", data={"y": 2}),
    ]
    out_part = ContentPart.model_construct(
        type=None, source=MediaSource(media_type="image/webp", uri="out.webp")
    )

    actions = [
        Action(
            action_id="a1",
            name="shell",
            output=[out_part],
            canonical=CanonicalAction(
                type="file_read",  # stale mismatch
                shell_command=CanonicalShellCommand(command="ls"),
            ),
        ),
        Action(
            action_id="a2",
            name="mcp_semantic",
            canonical=CanonicalAction(
                mcp=CanonicalMcpProvenance(server_name="fs", tool_name="read"),
                file_read=CanonicalFileRead(path="README.md"),
            ),
        ),
        Action(
            action_id="a3",
            name="mcp_standalone",
            canonical=CanonicalAction(
                type="shell_command",  # stale mismatch
                mcp=CanonicalMcpProvenance(server_name="gh", tool_name="list"),
            ),
        ),
        Action(
            action_id="a4",
            name="nested_multi",
            canonical=CanonicalAction(
                multi=CanonicalMultiAction(
                    actions=[
                        CanonicalAction(
                            mcp=CanonicalMcpProvenance(server_name="gh", tool_name="ping")
                        ),
                        CanonicalAction(shell_command=CanonicalShellCommand(command="true")),
                    ]
                )
            ),
        ),
        Action(
            action_id="a5",
            name="future_v21_variant",
            canonical=CanonicalAction(
                type="browser_click",
                mcp=CanonicalMcpProvenance(server_name="pw", tool_name="click"),
                browser_click={"selector": "#ok"},
            ),
        ),
        Action(
            action_id="a6",
            name="ambiguous_two_variants",
            canonical=CanonicalAction(
                type="keep_ambiguous",
                file_read=CanonicalFileRead(path="a"),
                shell_command=CanonicalShellCommand(command="b"),
            ),
        ),
    ]

    entry = TrajectoryWithSteps(
        trajectory_id="t1",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", content=parts, actions=actions)],
    )
    hydrated = hydrate_trajectory(entry)
    got_parts = hydrated.steps[0].content
    assert [p.type for p in got_parts] == [
        "text",
        "reasoning",
        "data",
        "image",
        "audio",
        "video",
        "document",
        "document",
        "action",
        "hologram",
        "custom",
    ]
    assert hydrated.steps[0].actions[0].output[0].type == "image"

    got_actions = hydrated.steps[0].actions
    assert got_actions[0].canonical is not None and got_actions[0].canonical.type == "shell_command"
    assert got_actions[1].canonical is not None and got_actions[1].canonical.type == "file_read"
    assert got_actions[2].canonical is not None and got_actions[2].canonical.type == "mcp_tool"
    assert got_actions[3].canonical is not None and got_actions[3].canonical.type == "multi"
    assert got_actions[3].canonical.multi is not None
    assert got_actions[3].canonical.multi.actions is not None
    assert [c.type for c in got_actions[3].canonical.multi.actions] == [
        "mcp_tool",
        "shell_command",
    ]
    assert got_actions[4].canonical is not None
    assert got_actions[4].canonical.type == "browser_click"
    assert got_actions[5].canonical is not None
    assert got_actions[5].canonical.type == "keep_ambiguous"


def test_left_fold_float_addition_differs_from_python_compensated_sum() -> None:
    """Float rollups use plain left-fold ``total += x``, not Python 3.12's compensated ``sum()``."""
    values = [0.1] * 10
    assert sum(values) == 1.0
    expected = 0.0
    for v in values:
        expected += v
    assert expected == 0.9999999999999999
    assert expected != sum(values)

    steps = [
        Step(
            step_id=idx,
            source="agent",
            stop_reason="completed",
            metrics=StepMetrics(
                input_tokens=10,
                output_tokens=1,
                cost_usd=0.1,
                cost_source="reported",
                granular=[
                    GranularTokenUsage(
                        model_name="m",
                        modality="text",
                        input_tokens=10,
                        output_tokens=1,
                        cost_usd=0.1,
                    )
                ],
            ),
        )
        for idx in range(1, 11)
    ]
    entry = TrajectoryWithSteps(
        trajectory_id="t-float",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=steps,
    )
    hydrated = hydrate_trajectory(entry)
    fm = hydrated.trajectory.final_metrics
    assert fm is not None
    assert fm.total_cost_usd == expected
    assert fm.total_cost_usd != 1.0
    assert fm.granular[0].cost_usd == expected
    assert fm.granular[0].cost_usd != 1.0


def test_non_renumbering_sparse_steps_empty_steps_and_delta_prefix_compaction() -> None:
    """Sparse/offset ``step_id``s are never renumbered; empty steps clear ``first_step_id``."""
    sparse = TrajectoryWithSteps(
        trajectory_id="sparse",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(step_id=10, event_ids=["e10"], source="user"),
            Step(step_id=20, event_ids=["e20"], source="agent"),
            Step(step_id=35, event_ids=["e35"], source="agent", stop_reason="completed"),
        ],
    )
    empty = TrajectoryWithSteps(
        trajectory_id="empty",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            step_count=99,
            first_step_id=1,
            start_time="2026-10-30T10:00:00Z",
            end_time="2026-10-30T10:00:01Z",
        ),
        steps=[],
    )
    delta_with_compaction = TrajectoryWithSteps(
        trajectory_id="delta-comp",
        trajectory=Trajectory(
            parent_trajectory_id="sparse",
            parent_event_id="e20",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[
            Step(
                step_id=25,
                event_ids=["e25"],
                source="system",
                compaction=CompactionInfo(
                    trigger="limit",
                    boundary="replace",
                    event_id_start="e10",
                    event_id_end="e25",
                ),
            )
        ],
    )
    doc = _make_doc([sparse, empty, delta_with_compaction])
    for recompute in (False, True):
        out = hydrate(doc, recompute=recompute)
        out_sparse = out.get_trajectory("sparse")
        assert out_sparse is not None
        assert [s.step_id for s in out_sparse.steps] == [10, 20, 35]
        assert out_sparse.trajectory.step_count == 3
        assert out_sparse.trajectory.first_step_id == 10

        out_empty = out.get_trajectory("empty")
        assert out_empty is not None
        assert out_empty.trajectory.step_count == 0
        assert out_empty.trajectory.first_step_id is None
        assert out_empty.trajectory.status == "running"
        # Pre-set event-derived timestamps on 0-step trajectory survive even recompute=True.
        assert out_empty.trajectory.start_time == "2026-10-30T10:00:00Z"
        assert out_empty.trajectory.end_time == "2026-10-30T10:00:01Z"

        out_delta = out.get_trajectory("delta-comp")
        assert out_delta is not None
        assert out_delta.trajectory.parent_step_id == 20
        assert out_delta.trajectory.first_step_id == 25
        comp = out_delta.steps[0].compaction
        assert comp is not None
        assert comp.step_id_start == 10
        assert comp.step_id_end == 25


def test_atif_v2_1_forward_compat_unknown_fields_records_and_interleaved_order() -> None:
    """Preserves ``ATIF-v2.1`` ``model_extra``, envelope extras, ``UnknownRecord``, and order."""
    raw_lines = [
        json.dumps(
            {
                "type": "meta",
                "meta_env_x": 1,
                "meta": {
                    "schema_version": "ATIF-v2.1",
                    "document_type": "trajectories",
                    "create_time": "2026-10-30T12:00:00Z",
                    "meta_x": "keep",
                },
            }
        ),
        json.dumps(
            {
                "type": "session",
                "sess_env_x": 2,
                "session_id": "s1",
                "session": {"title": "v2.1", "sess_x": True},
            }
        ),
        json.dumps({"type": "future_checkpoint", "checkpoint_id": "cp-1"}),
        json.dumps(
            {
                "type": "trajectory",
                "traj_env_x": 3,
                "session_id": "s1",
                "trajectory_id": "t1",
                "trajectory": {
                    "traj_x": "v",
                    "agent": {"name": "a", "agent_x": [1, 2]},
                    "final_metrics": {"total_steps": 1, "fm_x": "kept"},
                },
            }
        ),
        json.dumps(
            {
                "type": "extension",
                "session_id": "s1",
                "trajectory_id": "t1",
                "extension": {"namespace": "com.example.mid", "data": {"mid": True}},
            }
        ),
        # Step intentionally omits envelope `session_id` to verify `_step_envelopes` preservation.
        json.dumps(
            {
                "type": "step",
                "step_env_x": 4,
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "step_x": {"nested": "ok"},
                    "content": [{"type": "text", "text": "hi", "part_x": 7}],
                    "actions": [
                        {
                            "action_id": "a1",
                            "name": "tool",
                            "act_x": 8,
                            "canonical": {"type": "future_op", "future_op": {"z": 9}},
                        }
                    ],
                    "stop_reason": "completed",
                    "metrics": {"input_tokens": 5, "output_tokens": 2, "m_x": 10},
                },
            }
        ),
    ]
    doc = atif.loads("\n".join(raw_lines) + "\n", format="v2_trajectories", unknown="preserve")
    assert isinstance(doc, AtifTrajectoriesDocument)

    hydrated = hydrate(doc)
    dumped = [json.loads(line) for line in atif.dumps(hydrated).decode("utf-8").splitlines()]
    assert [rec["type"] for rec in dumped] == [
        "meta",
        "session",
        "future_checkpoint",
        "trajectory",
        "extension",
        "step",
    ]
    assert dumped[0]["meta_env_x"] == 1
    assert dumped[0]["meta"]["schema_version"] == "ATIF-v2.1"
    assert dumped[0]["meta"]["meta_x"] == "keep"
    assert dumped[0]["meta"]["manifest"]["sessions"][0]["sess_env_x"] == 2
    assert dumped[0]["meta"]["manifest"]["sessions"][0]["session"]["sess_x"] is True
    assert dumped[1]["sess_env_x"] == 2
    assert dumped[1]["session"]["sess_x"] is True
    assert dumped[2] == {"type": "future_checkpoint", "checkpoint_id": "cp-1"}
    assert dumped[3]["traj_env_x"] == 3
    assert dumped[3]["trajectory"]["traj_x"] == "v"
    assert dumped[3]["trajectory"]["agent"]["agent_x"] == [1, 2]
    assert dumped[3]["trajectory"]["final_metrics"]["fm_x"] == "kept"
    assert dumped[4]["extension"]["namespace"] == "com.example.mid"
    assert "session_id" not in dumped[5]
    assert dumped[5]["step_env_x"] == 4
    assert dumped[5]["step"]["step_x"] == {"nested": "ok"}
    assert dumped[5]["step"]["content"][0]["part_x"] == 7
    assert dumped[5]["step"]["actions"][0]["act_x"] == 8
    assert dumped[5]["step"]["actions"][0]["canonical"] == {
        "type": "future_op",
        "future_op": {"z": 9},
    }
    assert dumped[5]["step"]["metrics"]["m_x"] == 10

    # Also verify `_record_order` remapping after deleting and appending an extension on `doc`.
    doc.extensions.pop()
    doc.extensions.append(
        ExtensionRecord(extension={"namespace": "com.example.tail", "data": {"tail": 1}})  # type: ignore[arg-type]
    )
    reordered = [json.loads(line) for line in atif.dumps(hydrate(doc)).decode("utf-8").splitlines()]
    assert [rec["type"] for rec in reordered] == [
        "meta",
        "session",
        "future_checkpoint",
        "trajectory",
        "step",
        "extension",
    ]
    assert reordered[-1]["extension"]["namespace"] == "com.example.tail"


@pytest.mark.parametrize(
    ("stop_reason", "expected_status"),
    [
        ("completed", "completed"),
        ("cancelled", "cancelled"),
        ("context_limit", "context_limit"),
        ("max_tokens", "failed"),
        ("errored", "failed"),
        ("timed_out", "failed"),
        ("refused", "failed"),
        ("tools", "running"),
        (None, "running"),
        ("custom_reason", "running"),
    ],
)
def test_status_derivation_matrix(stop_reason: str | None, expected_status: str) -> None:
    """Covers every branch of SPEC Phase 3.6 status derivation."""
    entry = TrajectoryWithSteps(
        trajectory_id="t",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", stop_reason=stop_reason)],
    )
    assert hydrate_trajectory(entry).trajectory.status == expected_status


def test_total_llm_calls_rules_and_subagent_usage_exclusion() -> None:
    """Counts metrics/content/stop_reason, v1 ``llm_call_count``, and ``Action.metrics`` only."""
    steps = [
        # user step without metrics -> 0
        Step(step_id=1, source="user", content=[ContentPart(type="text", text="hi")]),
        # system compaction step with metrics -> 1
        Step(step_id=2, source="system", metrics=StepMetrics(input_tokens=10, output_tokens=5)),
        # agent step without metrics, with text content -> 1
        Step(step_id=3, source="agent", content=[ContentPart(type="text", text="thinking")]),
        # agent step without metrics, action marker only, WITH stop_reason -> 1
        Step(
            step_id=4,
            source="agent",
            content=[ContentPart(type="action", action_id="a1")],
            actions=[
                Action(
                    action_id="a1",
                    name="spawn",
                    canonical=CanonicalAction(
                        type="subagent",
                        subagent=CanonicalSubagent(
                            trajectory_id="sub-1",
                            usage=FinalMetrics(total_input_tokens=9999, total_llm_calls=50),
                        ),
                    ),
                )
            ],
            stop_reason="tools",
        ),
        # bare-action agent step: no metrics, no stop_reason, action marker only -> 0
        Step(
            step_id=5,
            source="agent",
            content=[ContentPart(type="action", action_id="a2")],
            actions=[Action(action_id="a2", name="deterministic_hook")],
        ),
        # preserved v1 llm_call_count == 0 -> 0 (plus 1 internal Action.metrics -> 1)
        Step(
            step_id=6,
            source="agent",
            content=[ContentPart(type="text", text="dispatch")],
            actions=[
                Action(
                    action_id="a3",
                    name="internal_llm",
                    metrics=StepMetrics(input_tokens=20, output_tokens=4),
                )
            ],
            extensions={"com.harborframework.v1": {"llm_call_count": 0}},
        ),
        # preserved v1 llm_call_count == 3 -> 3
        Step(
            step_id=7,
            source="agent",
            extensions={"com.harborframework.v1": {"llm_call_count": 3}},
        ),
        # malformed v1 llm_call_count (bool / negative) -> ignored, falls back to native rule (1)
        Step(
            step_id=8,
            source="agent",
            stop_reason="completed",
            extensions={"com.harborframework.v1": {"llm_call_count": True}},
        ),
    ]
    entry = TrajectoryWithSteps(
        trajectory_id="t-calls",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=steps,
    )
    fm = hydrate_trajectory(entry).trajectory.final_metrics
    assert fm is not None
    assert fm.total_steps == 8
    assert fm.total_input_tokens == 30  # 10 + 20; subagent usage (9999) NOT included
    assert fm.total_output_tokens == 9
    # 0 + 1 + 1 + 1 + 0 + (0 + 1) + 3 + 1 = 8
    assert fm.total_llm_calls == 8


def test_timestamp_preservation_offsets_nanoseconds_and_chronology_inversion() -> None:
    """Preserves original timestamp strings verbatim and omits negative ``total_duration_ms``."""
    entry = TrajectoryWithSteps(
        trajectory_id="t-ts",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="user",
                # 10:00:04.000000000Z in +02:00 offset
                start_time="2026-10-30T12:00:04+02:00",
                end_time="2026-10-30T10:00:04Z",
            ),
            Step(
                step_id=2,
                source="agent",
                start_time="2026-10-30T10:00:04.500Z",
                end_time="2026-10-30T10:00:04.500Z",
                actions=[
                    Action(
                        action_id="a1",
                        name="slow",
                        end_time="2026-10-30T10:00:04.123456789Z",
                    ),
                    Action(
                        action_id="a2",
                        name="latest",
                        end_time="2026-10-30T10:00:04.987654321Z",
                    ),
                ],
                stop_reason="completed",
                metrics=StepMetrics(input_tokens=1, output_tokens=1),
            ),
        ],
    )
    hydrated = hydrate_trajectory(entry)
    assert hydrated.trajectory.start_time == "2026-10-30T12:00:04+02:00"
    assert hydrated.trajectory.end_time == "2026-10-30T10:00:04.987654321Z"
    assert hydrated.trajectory.final_metrics is not None
    assert hydrated.trajectory.final_metrics.total_duration_ms == pytest.approx(987.654321)

    inverted = TrajectoryWithSteps(
        trajectory_id="t-inv",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            start_time="2026-10-30T10:00:10Z",
            end_time="2026-10-30T10:00:05Z",
        ),
        steps=[
            Step(
                step_id=1,
                source="agent",
                metrics=StepMetrics(input_tokens=1, output_tokens=1),
            )
        ],
    )
    inv_out = hydrate_trajectory(inverted)
    assert inv_out.trajectory.final_metrics is not None
    assert inv_out.trajectory.final_metrics.total_duration_ms is None


def test_multi_session_no_fabricated_sessions_and_empty_doc_manifest() -> None:
    """Hydrates existing sessions independently, never fabricates new SessionRecords."""
    s1 = SessionRecord(session_id="s1", session=Session(title="One"))
    s2 = SessionRecord(session_id="s2", session=Session(title="Two"))
    t_s1 = TrajectoryWithSteps(
        session_id="s1",
        trajectory_id="t1",
        trajectory=Trajectory(agent=AgentMetadata(name="a")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                start_time="2026-10-30T10:00:00Z",
                end_time="2026-10-30T10:00:01Z",
                metrics=StepMetrics(input_tokens=100, output_tokens=10),
            )
        ],
    )
    t_s2 = TrajectoryWithSteps(
        session_id="s2",
        trajectory_id="t2",
        trajectory=Trajectory(agent=AgentMetadata(name="b")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                start_time="2026-10-30T11:00:00Z",
                end_time="2026-10-30T11:00:02Z",
                metrics=StepMetrics(input_tokens=200, output_tokens=20),
            )
        ],
    )
    t_unregistered = TrajectoryWithSteps(
        session_id="s-missing",
        trajectory_id="t3",
        trajectory=Trajectory(agent=AgentMetadata(name="c")),
        steps=[Step(step_id=1, source="user")],
    )
    t_standalone = TrajectoryWithSteps(
        trajectory_id="t4",
        trajectory=Trajectory(agent=AgentMetadata(name="d")),
        steps=[Step(step_id=1, source="user")],
    )
    hydrated = hydrate(_make_doc([t_s1, t_s2, t_unregistered, t_standalone], sessions=[s1, s2]))
    assert [s.session_id for s in hydrated.sessions] == ["s1", "s2"]
    assert hydrated.sessions[0].session.final_metrics is not None
    assert hydrated.sessions[0].session.final_metrics.total_input_tokens == 100
    assert hydrated.sessions[1].session.final_metrics is not None
    assert hydrated.sessions[1].session.final_metrics.total_input_tokens == 200

    empty_doc = hydrate(_make_doc([]))
    assert empty_doc.meta.manifest is None


def test_child_trajectory_ids_chronological_sort_and_empty_omission() -> None:
    """Orders ``child_trajectory_ids`` chronologically (ties by doc order, untimed last)."""
    root = TrajectoryWithSteps(
        trajectory_id="root",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="user")],
    )
    c_untimed = TrajectoryWithSteps(
        trajectory_id="c-untimed",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent")],
    )
    c_late = TrajectoryWithSteps(
        trajectory_id="c-late",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", start_time="2026-10-30T12:00:05Z")],
    )
    c_early_1 = TrajectoryWithSteps(
        trajectory_id="c-early-1",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", start_time="2026-10-30T12:00:01Z")],
    )
    c_early_2 = TrajectoryWithSteps(
        trajectory_id="c-early-2",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", start_time="2026-10-30T12:00:01Z")],
    )
    hydrated = hydrate(_make_doc([root, c_untimed, c_late, c_early_1, c_early_2]))
    out_root = hydrated.get_trajectory("root")
    assert out_root is not None
    assert out_root.trajectory.child_trajectory_ids == [
        "c-early-1",
        "c-early-2",
        "c-late",
        "c-untimed",
    ]

    leaf_entry = hydrated.get_trajectory("c-late")
    assert leaf_entry is not None
    leaf_dict = leaf_entry.trajectory.to_json_dict()
    assert "child_trajectory_ids" not in leaf_dict


def test_tree_index_api_delta_resolution_and_type_errors() -> None:
    """Exercises ``TreeIndex`` accessors, multi-hop ``resolve_delta_steps``, and error paths."""
    root = TrajectoryWithSteps(
        trajectory_id="root",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(step_id=1, source="user", content=[ContentPart(type="text", text="s1")]),
            Step(step_id=2, source="agent", content=[ContentPart(type="text", text="s2")]),
        ],
    )
    dup_root = TrajectoryWithSteps(
        trajectory_id="root",
        trajectory=Trajectory(agent=AgentMetadata(name="duplicate")),
        steps=[],
    )
    child = TrajectoryWithSteps(
        trajectory_id="child",
        trajectory=Trajectory(
            parent_trajectory_id="root",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=3, source="agent", content=[ContentPart(type="text", text="s3")])],
    )
    grandchild_empty = TrajectoryWithSteps(
        trajectory_id="grandchild-empty",
        trajectory=Trajectory(
            parent_trajectory_id="child",
            parent_step_id=2,
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[],
    )
    broken_delta = TrajectoryWithSteps(
        trajectory_id="broken",
        trajectory=Trajectory(
            parent_trajectory_id="missing",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=2, source="agent")],
    )
    cycle_a = TrajectoryWithSteps(
        trajectory_id="cyc-a",
        trajectory=Trajectory(
            parent_trajectory_id="cyc-b",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=2, source="agent")],
    )
    cycle_b = TrajectoryWithSteps(
        trajectory_id="cyc-b",
        trajectory=Trajectory(
            parent_trajectory_id="cyc-a",
            parent_steps_excluded=True,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=2, source="agent")],
    )

    tree = TreeIndex([root, dup_root, child, grandchild_empty, broken_delta, cycle_a, cycle_b])
    assert len(tree) == 6
    assert len(tree.trajectories) == 6
    assert "root" in tree
    assert 123 not in tree
    assert tree.get("root") is root
    assert tree.get("nope") is None
    assert [r.trajectory_id for r in tree.roots] == ["root"]
    assert tree.parent_of("root") is None
    assert tree.parent_of("nope") is None
    assert tree.parent_of("broken") is None
    assert tree.parent_of("child") is root
    assert [c.trajectory_id for c in tree.children_of("root")] == ["child"]
    assert tree.ancestors_of("grandchild-empty") == ["root", "child"]
    assert tree.depth_of("grandchild-empty") == 2
    assert tree.ancestors_of("broken") is None
    assert tree.depth_of("broken") is None
    assert tree.ancestors_of("nope") is None

    resolved_child = tree.resolve_delta_steps("child")
    assert [s.step_id for s in resolved_child] == [1, 2, 3]
    resolved_child[0].content[0].text = "mutated"
    assert root.steps[0].content[0].text == "s1"

    resolved_empty = tree.resolve_delta_steps("grandchild-empty")
    assert [s.step_id for s in resolved_empty] == [1, 2]

    # Out-of-tree entry hydrated against an existing TreeIndex resolves ancestry & parent_step_id.
    extra_child = TrajectoryWithSteps(
        trajectory_id="extra-child",
        trajectory=Trajectory(parent_trajectory_id="child", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    hydrated_extra = hydrate_trajectory(extra_child, tree=tree)
    assert hydrated_extra.trajectory.ancestor_trajectory_ids == ["root", "child"]
    assert hydrated_extra.trajectory.trajectory_depth == 2

    with pytest.raises(ValueError, match="max_depth"):
        tree.resolve_delta_steps("child", max_depth=0)
    with pytest.raises(KeyError, match="not found"):
        tree.resolve_delta_steps("nope")
    with pytest.raises(KeyError, match="Delta parent"):
        tree.resolve_delta_steps("broken")
    with pytest.raises(ValueError, match="Cycle"):
        tree.resolve_delta_steps("cyc-a")
    with pytest.raises(ValueError, match="max_depth"):
        tree.resolve_delta_steps("grandchild-empty", max_depth=2)

    with pytest.raises(TypeError, match="AtifTrajectoriesDocument"):
        hydrate(cast(Any, "not-a-doc"))
    with pytest.raises(TypeError, match="TrajectoryWithSteps"):
        hydrate_trajectory(cast(Any, "not-an-entry"))


def test_interleaved_zero_step_delta_parent_hydrates_in_one_pass_and_is_idempotent() -> None:
    """B1 regression: child appearing before zero-step Delta parent resolves on pass 1."""
    q_root = TrajectoryWithSteps(
        trajectory_id="Q",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(step_id=1, event_ids=["e1"], source="user"),
            Step(step_id=2, event_ids=["e2"], source="agent", stop_reason="completed"),
        ],
    )
    # X appears BEFORE its parent P, which is a 0-step Delta child of Q.
    x_child = TrajectoryWithSteps(
        trajectory_id="X",
        trajectory=Trajectory(
            parent_trajectory_id="P",
            parent_event_id="e1",
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=1, event_ids=["e3"], source="agent", stop_reason="completed")],
    )
    p_delta = TrajectoryWithSteps(
        trajectory_id="P",
        trajectory=Trajectory(
            parent_trajectory_id="Q",
            parent_steps_excluded=True,
            parent_event_id="e2",
            agent=AgentMetadata(name="demo"),
        ),
        steps=[],
    )
    doc = _make_doc([q_root, x_child, p_delta])
    raw_bytes = atif.dumps(doc)
    assert atif.validate_bytes(raw_bytes, format="v2_trajectories") == []

    h1 = hydrate(doc)
    h2 = hydrate(h1)

    got_p = h1.get_trajectory("P")
    got_x = h1.get_trajectory("X")
    assert got_p is not None and got_p.trajectory.parent_step_id == 2
    assert got_x is not None and got_x.trajectory.parent_step_id == 1
    assert h1 == h2
    assert atif.dumps(h1) == atif.dumps(h2)
    assert atif.validate_bytes(atif.dumps(h1), format="v2_trajectories") == []

    # Also verify reverse-ordered Delta compaction referencing omitted ancestor events via P.
    x_comp = TrajectoryWithSteps(
        trajectory_id="X-comp",
        trajectory=Trajectory(
            parent_trajectory_id="P",
            parent_steps_excluded=True,
            parent_event_id="e2",
            agent=AgentMetadata(name="demo"),
        ),
        steps=[
            Step(
                step_id=3,
                event_ids=["e4"],
                source="system",
                compaction=CompactionInfo(
                    trigger="limit",
                    boundary="replace",
                    event_id_start="e1",
                    event_id_end="e4",
                ),
            )
        ],
    )
    comp_doc = _make_doc([q_root, x_comp, p_delta])
    ch1 = hydrate(comp_doc)
    ch2 = hydrate(ch1)
    got_xc = ch1.get_trajectory("X-comp")
    assert got_xc is not None
    assert got_xc.trajectory.parent_step_id == 2
    assert got_xc.steps[0].compaction is not None
    assert got_xc.steps[0].compaction.step_id_start == 1
    assert got_xc.steps[0].compaction.step_id_end == 3
    assert ch1 == ch2
    assert atif.dumps(ch1) == atif.dumps(ch2)


def test_preserves_external_child_trajectory_ids_after_sorted_in_file_children() -> None:
    """External ``child_trajectory_ids`` stay deduplicated in order after in-file children."""
    root = TrajectoryWithSteps(
        trajectory_id="root",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            child_trajectory_ids=[
                "ext-2",
                "in-late",
                "ext-1",
                "ext-2",
                "other-root",  # in-file non-child must be dropped
                "root",  # self ID must be dropped
            ],
        ),
        steps=[Step(step_id=1, source="user")],
    )
    other_root = TrajectoryWithSteps(
        trajectory_id="other-root",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            child_trajectory_ids=["ext-only"],
        ),
        steps=[Step(step_id=1, source="user")],
    )
    in_late = TrajectoryWithSteps(
        trajectory_id="in-late",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", start_time="2026-10-30T12:00:05Z")],
    )
    in_early = TrajectoryWithSteps(
        trajectory_id="in-early",
        trajectory=Trajectory(parent_trajectory_id="root", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", start_time="2026-10-30T12:00:01Z")],
    )
    h1 = hydrate(_make_doc([root, other_root, in_late, in_early]))
    got_root = h1.get_trajectory("root")
    got_other = h1.get_trajectory("other-root")
    assert got_root is not None
    assert got_root.trajectory.child_trajectory_ids == ["in-early", "in-late", "ext-2", "ext-1"]
    assert got_other is not None
    assert got_other.trajectory.child_trajectory_ids == ["ext-only"]
    assert hydrate(h1) == h1


def test_extends_partial_in_file_ancestry_from_external_parent_anchor() -> None:
    """Descendants of an external-parent anchor extend its ``ancestor_trajectory_ids``."""
    # Place leaf before mid to verify order independence.
    leaf = TrajectoryWithSteps(
        trajectory_id="leaf",
        trajectory=Trajectory(parent_trajectory_id="mid", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    mid = TrajectoryWithSteps(
        trajectory_id="mid",
        trajectory=Trajectory(
            parent_trajectory_id="ext",
            ancestor_trajectory_ids=["ext"],
            trajectory_depth=9,  # anchor's own pre-existing depth stays verbatim
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    grandleaf = TrajectoryWithSteps(
        trajectory_id="grandleaf",
        trajectory=Trajectory(parent_trajectory_id="leaf", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    # Anchor without ancestor_trajectory_ids (None) -> descendants preserve existing values.
    unanchored = TrajectoryWithSteps(
        trajectory_id="unanchored",
        trajectory=Trajectory(parent_trajectory_id="ext-none", agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    unanchored_leaf = TrajectoryWithSteps(
        trajectory_id="unanchored-leaf",
        trajectory=Trajectory(
            parent_trajectory_id="unanchored",
            ancestor_trajectory_ids=["keep-me"],
            trajectory_depth=4,
            agent=AgentMetadata(name="demo"),
        ),
        steps=[Step(step_id=1, source="agent", stop_reason="completed")],
    )
    hydrated = hydrate(_make_doc([leaf, mid, grandleaf, unanchored, unanchored_leaf]))
    got_mid = hydrated.get_trajectory("mid")
    got_leaf = hydrated.get_trajectory("leaf")
    got_grandleaf = hydrated.get_trajectory("grandleaf")
    got_un_leaf = hydrated.get_trajectory("unanchored-leaf")
    assert got_mid is not None
    assert got_mid.trajectory.ancestor_trajectory_ids == ["ext"]
    assert got_mid.trajectory.trajectory_depth == 9
    assert got_leaf is not None
    assert got_leaf.trajectory.ancestor_trajectory_ids == ["ext", "mid"]
    assert got_leaf.trajectory.trajectory_depth == 2
    assert got_grandleaf is not None
    assert got_grandleaf.trajectory.ancestor_trajectory_ids == ["ext", "mid", "leaf"]
    assert got_grandleaf.trajectory.trajectory_depth == 3
    assert got_un_leaf is not None
    assert got_un_leaf.trajectory.ancestor_trajectory_ids == ["keep-me"]
    assert got_un_leaf.trajectory.trajectory_depth == 4


def test_recompute_true_preserves_explicit_final_metrics_without_step_metrics() -> None:
    """``recompute=True`` keeps existing ``final_metrics`` when no metric-bearing steps exist."""
    preset = FinalMetrics(total_input_tokens=500, total_output_tokens=120, total_steps=1)
    sess = SessionRecord(
        session_id="s1",
        session=Session(
            title="migrated",
            start_time="2026-10-30T08:00:00Z",
            end_time="2026-10-30T08:01:00Z",
            final_metrics=preset,
        ),
    )
    entry = TrajectoryWithSteps(
        session_id="s1",
        trajectory_id="t1",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            start_time="2026-10-30T08:00:00Z",
            end_time="2026-10-30T08:01:00Z",
            final_metrics=preset,
        ),
        steps=[Step(step_id=1, source="user", content=[ContentPart(type="text", text="hi")])],
    )
    out = hydrate(_make_doc([entry], sessions=[sess]), recompute=True)
    assert out.trajectories[0].trajectory.final_metrics == preset
    assert out.sessions[0].session.final_metrics == preset


def test_preserves_forward_compat_unknown_types_and_document_mime_types() -> None:
    """Never overwrites unknown ``type`` discriminators or explicit ``type="document"``."""
    parts = [
        # Unknown type with model_extra alongside known fallback text payload.
        ContentPart(type="hologram", text="alt", hologram={"url": "https://example.com/h"}),
        # Unknown future media type using `source` without extra keys.
        ContentPart(
            type="model3d",
            source=MediaSource(media_type="model/gltf+json", uri="mesh.glb"),
        ),
        # Valid explicit `document` with image/* MIME type (e.g. SVG diagram).
        ContentPart(
            type="document",
            source=MediaSource(media_type="image/svg+xml", uri="diagram.svg"),
        ),
        # Empty string discriminator is treated as missing and inferred.
        ContentPart.model_construct(type="", text="inferred"),
    ]
    actions = [
        Action(
            action_id="a-unknown",
            name="click",
            canonical=CanonicalAction(
                type="browser_click",
                browser_click={"selector": "#ok"},
                file_read=CanonicalFileRead(path="fallback.py"),
            ),
        ),
        Action(
            action_id="a-empty",
            name="sh",
            canonical=CanonicalAction(
                type="",
                shell_command=CanonicalShellCommand(command="echo ok"),
            ),
        ),
    ]
    entry = TrajectoryWithSteps(
        trajectory_id="t-compat",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[Step(step_id=1, source="agent", content=parts, actions=actions)],
    )
    out = hydrate_trajectory(entry)
    assert [p.type for p in out.steps[0].content] == ["hologram", "model3d", "document", "text"]
    assert out.steps[0].actions[0].canonical is not None
    assert out.steps[0].actions[0].canonical.type == "browser_click"
    assert out.steps[0].actions[1].canonical is not None
    assert out.steps[0].actions[1].canonical.type == "shell_command"


def test_tree_index_memoizes_1000_node_chain() -> None:
    """1,000-node parent chain resolves ``has_cycle``, ``depth_of``, and ``ancestors_of`` fast."""
    count = 1000
    entries = [
        TrajectoryWithSteps(
            trajectory_id=f"t-{i}",
            trajectory=Trajectory(
                parent_trajectory_id=f"t-{i - 1}" if i > 0 else None,
                agent=AgentMetadata(name="demo"),
            ),
            steps=[],
        )
        for i in range(count)
    ]
    tree = TreeIndex(list(reversed(entries)))
    for i in range(count):
        tid = f"t-{i}"
        assert tree.has_cycle(tid) is False
        assert tree.depth_of(tid) == i
    leaf_ancestors = tree.ancestors_of(f"t-{count - 1}")
    assert leaf_ancestors is not None
    assert len(leaf_ancestors) == count - 1
    assert leaf_ancestors[0] == "t-0"
    assert leaf_ancestors[-1] == f"t-{count - 2}"
    # Mutating returned list does not corrupt TreeIndex's internal cache.
    leaf_ancestors.append("corrupted")
    assert len(tree.ancestors_of(f"t-{count - 1}") or []) == count - 1


def test_document_equality_ignores_origin_and_matches_canonical_emission_order() -> None:
    """Loaded docs equal identically constructed in-memory docs and ignore ``_origin``."""
    built = _make_doc(
        [
            TrajectoryWithSteps(
                session_id="s1",
                trajectory_id="t1",
                trajectory=Trajectory(agent=AgentMetadata(name="demo")),
                steps=[
                    Step(step_id=1, source="user", content=[ContentPart(type="text", text="a")])
                ],
            )
        ],
        sessions=[SessionRecord(session_id="s1", session=Session(title="S"))],
        extensions=[
            ExtensionRecord(extension={"namespace": "com.example.x", "data": {"k": 1}})  # type: ignore[arg-type]
        ],
    )
    loaded = atif.loads(atif.dumps(built), format="v2_trajectories")
    assert isinstance(loaded, AtifTrajectoriesDocument)
    loaded._origin = Path("a.atif.jsonl")
    built._origin = Path("b.atif.jsonl")

    assert atif.dumps(loaded) == atif.dumps(built)
    assert loaded == built
    assert built == loaded

    # Appended tail extension on a loaded doc matches freshly reloaded doc.
    tail_ext = ExtensionRecord(extension={"namespace": "com.example.tail", "data": {"n": 2}})  # type: ignore[arg-type]
    loaded.extensions.append(tail_ext)
    reloaded = atif.loads(atif.dumps(loaded), format="v2_trajectories")
    assert isinstance(reloaded, AtifTrajectoriesDocument)
    assert loaded == reloaded

    # Genuine interleaved emission order still compares unequal to canonical order.
    interleaved_lines = [
        json.dumps(
            {
                "type": "meta",
                "meta": {
                    "schema_version": "ATIF-v2.0",
                    "document_type": "trajectories",
                    "create_time": "2026-10-30T12:00:00Z",
                },
            }
        ),
        json.dumps({"type": "session", "session_id": "s1", "session": {"title": "S"}}),
        json.dumps(
            {
                "type": "trajectory",
                "session_id": "s1",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "demo"}},
            }
        ),
        json.dumps(
            {
                "type": "extension",
                "extension": {"namespace": "com.example.x", "data": {"k": 1}},
            }
        ),
        json.dumps(
            {
                "type": "step",
                "session_id": "s1",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "user",
                    "content": [{"type": "text", "text": "a"}],
                },
            }
        ),
    ]
    interleaved = atif.loads("\n".join(interleaved_lines) + "\n", format="v2_trajectories")
    assert isinstance(interleaved, AtifTrajectoriesDocument)
    assert interleaved != built


def test_partial_step_token_rollup_and_orphan_subset_validation() -> None:
    """Valid partial per-step token reporting rolls up; orphan subset tokens fail validation."""
    session = SessionRecord(session_id="s1", session=Session(title="partial-tokens"))
    t1 = TrajectoryWithSteps(
        session_id="s1",
        trajectory_id="t1",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                metrics=StepMetrics(
                    input_tokens=2,
                    output_tokens=2,
                    granular=[
                        GranularTokenUsage(
                            model_name="m1",
                            modality="text",
                            input_tokens=2,
                            output_tokens=2,
                        )
                    ],
                ),
            ),
            Step(
                step_id=2,
                source="agent",
                metrics=StepMetrics(
                    input_tokens=5,
                    cache_read_tokens=5,
                    output_tokens=5,
                    reasoning_tokens=5,
                    granular=[
                        GranularTokenUsage(
                            model_name="m1",
                            modality="text",
                            input_tokens=5,
                            cache_read_tokens=5,
                            output_tokens=5,
                            reasoning_tokens=5,
                        )
                    ],
                ),
            ),
        ],
    )
    # Cross-trajectory partial reporting at the Session level:
    # t2 reports only input/output tokens, while t3 reports inclusive cache_write + reasoning.
    t2 = TrajectoryWithSteps(
        session_id="s2",
        trajectory_id="t2",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                metrics=StepMetrics(input_tokens=10, output_tokens=4),
            )
        ],
    )
    t3 = TrajectoryWithSteps(
        session_id="s2",
        trajectory_id="t3",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                metrics=StepMetrics(
                    input_tokens=20,
                    cache_write_tokens=20,
                    output_tokens=7,
                    reasoning_tokens=7,
                ),
            )
        ],
    )
    session2 = SessionRecord(session_id="s2", session=Session(title="cross-traj-partial"))

    hydrated = hydrate(_make_doc([t1, t2, t3], sessions=[session, session2]))

    # Hydrated document passes strict validation across trajectory, session, granular, and manifest.
    assert atif.validate_document(hydrated) == []
    assert atif.validate_bytes(atif.dumps(hydrated)) == []

    # Plain addition sums all reported inclusive and subset counters accurately.
    out_t1 = hydrated.get_trajectory("t1")
    assert out_t1 is not None and out_t1.trajectory.final_metrics is not None
    fm1 = out_t1.trajectory.final_metrics
    assert fm1.total_input_tokens == 7
    assert fm1.total_output_tokens == 7
    assert fm1.total_cache_read_tokens == 5
    assert fm1.total_reasoning_tokens == 5
    assert len(fm1.granular) == 1
    assert fm1.granular[0].input_tokens == 7
    assert fm1.granular[0].output_tokens == 7
    assert fm1.granular[0].cache_read_tokens == 5
    assert fm1.granular[0].reasoning_tokens == 5

    s1_fm = hydrated.sessions[0].session.final_metrics
    assert s1_fm is not None
    assert s1_fm.total_input_tokens == 7
    assert s1_fm.total_output_tokens == 7
    assert s1_fm.total_cache_read_tokens == 5
    assert s1_fm.total_reasoning_tokens == 5

    s2_fm = hydrated.sessions[1].session.final_metrics
    assert s2_fm is not None
    assert s2_fm.total_input_tokens == 30
    assert s2_fm.total_output_tokens == 11
    assert s2_fm.total_cache_write_tokens == 20
    assert s2_fm.total_reasoning_tokens == 7

    # Hydration remains idempotent.
    assert hydrate(hydrated) == hydrated

    # Orphan subset tokens without enclosing input_tokens/output_tokens fail strict validation.
    orphan = TrajectoryWithSteps(
        trajectory_id="t-orphan",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                metrics=StepMetrics(cache_read_tokens=5, reasoning_tokens=3),
            )
        ],
    )
    orphan_findings = atif.validate_bytes(atif.dumps(_make_doc([orphan])))
    assert {f.rule_id for f in orphan_findings} >= {"non-inclusive-tokens"}


def test_total_cost_usd_omitted_when_counted_llm_step_omits_metrics() -> None:
    """All-or-nothing ``total_cost_usd`` omits cost when any counted LLM step omits ``metrics``."""
    # Trajectory with 1 priced agent step + 1 uninstrumented agent step (no metrics):
    # total_llm_calls == 2, so emitting 0.01 would misreport a partial cost as a total.
    t_unmetered = TrajectoryWithSteps(
        session_id="s-partial",
        trajectory_id="t-unmetered",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="user",
                content=[ContentPart(type="text", text="go")],
            ),
            Step(
                step_id=2,
                source="agent",
                content=[ContentPart(type="text", text="turn 1")],
                stop_reason="tools",
                metrics=StepMetrics(
                    input_tokens=100,
                    output_tokens=20,
                    cost_usd=0.01,
                    cost_source="reported",
                ),
            ),
            Step(
                step_id=3,
                source="agent",
                content=[ContentPart(type="text", text="turn 2 without metrics")],
                stop_reason="completed",
            ),
        ],
    )

    # Non-LLM steps (user, action-marker-only agent step without stop_reason, or explicit
    # v1 llm_call_count == 0) do NOT block total_cost_usd.
    t_complete = TrajectoryWithSteps(
        session_id="s-complete",
        trajectory_id="t-complete",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="user",
                content=[ContentPart(type="text", text="go")],
            ),
            Step(
                step_id=2,
                source="agent",
                content=[ContentPart(type="action", action_id="a1")],
                actions=[Action(action_id="a1", name="noop")],
            ),
            Step(
                step_id=3,
                source="agent",
                content=[ContentPart(type="text", text="zero-call v1 shim")],
                extensions={"com.harborframework.v1": {"llm_call_count": 0}},
            ),
            Step(
                step_id=4,
                source="agent",
                content=[ContentPart(type="text", text="done")],
                stop_reason="completed",
                metrics=StepMetrics(
                    input_tokens=100,
                    output_tokens=20,
                    cost_usd=0.01,
                    cost_source="reported",
                ),
            ),
        ],
    )

    # Cross-trajectory session rollup: t_priced alone has full cost, but sibling t_no_metrics
    # has an unmetered LLM call so Session.final_metrics MUST omit total_cost_usd.
    t_priced = TrajectoryWithSteps(
        session_id="s-cross",
        trajectory_id="t-priced",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                content=[ContentPart(type="text", text="priced")],
                stop_reason="completed",
                metrics=StepMetrics(
                    input_tokens=50,
                    output_tokens=10,
                    cost_usd=0.005,
                    cost_source="reported",
                ),
            )
        ],
    )
    t_no_metrics = TrajectoryWithSteps(
        session_id="s-cross",
        trajectory_id="t-no-metrics",
        trajectory=Trajectory(agent=AgentMetadata(name="demo")),
        steps=[
            Step(
                step_id=1,
                source="agent",
                content=[ContentPart(type="text", text="uninstrumented")],
                stop_reason="completed",
            )
        ],
    )

    # Explicit Trajectory.final_metrics is preserved under recompute=False.
    t_explicit = TrajectoryWithSteps(
        trajectory_id="t-explicit",
        trajectory=Trajectory(
            agent=AgentMetadata(name="demo"),
            final_metrics=FinalMetrics(
                total_cost_usd=0.05,
                cost_source="reported",
                total_steps=2,
                total_llm_calls=2,
            ),
        ),
        steps=[
            Step(
                step_id=1,
                source="agent",
                content=[ContentPart(type="text", text="turn 1")],
                metrics=StepMetrics(input_tokens=10, output_tokens=5, cost_usd=0.01),
            ),
            Step(
                step_id=2,
                source="agent",
                content=[ContentPart(type="text", text="turn 2")],
                stop_reason="completed",
            ),
        ],
    )

    doc = _make_doc(
        [t_unmetered, t_complete, t_priced, t_no_metrics, t_explicit],
        sessions=[
            SessionRecord(session_id="s-partial", session=Session()),
            SessionRecord(session_id="s-complete", session=Session()),
            SessionRecord(session_id="s-cross", session=Session()),
        ],
    )
    hydrated = hydrate(doc)

    out_unmetered = hydrated.get_trajectory("t-unmetered")
    assert out_unmetered is not None and out_unmetered.trajectory.final_metrics is not None
    assert out_unmetered.trajectory.final_metrics.total_llm_calls == 2
    assert out_unmetered.trajectory.final_metrics.total_cost_usd is None
    assert out_unmetered.trajectory.final_metrics.cost_source is None

    out_complete = hydrated.get_trajectory("t-complete")
    assert out_complete is not None and out_complete.trajectory.final_metrics is not None
    assert out_complete.trajectory.final_metrics.total_llm_calls == 1
    assert out_complete.trajectory.final_metrics.total_cost_usd == 0.01
    assert out_complete.trajectory.final_metrics.cost_source == "reported"

    out_priced = hydrated.get_trajectory("t-priced")
    assert out_priced is not None and out_priced.trajectory.final_metrics is not None
    assert out_priced.trajectory.final_metrics.total_cost_usd == 0.005
    assert out_priced.trajectory.final_metrics.cost_source == "reported"

    s_cross = next(s for s in hydrated.sessions if s.session_id == "s-cross")
    assert s_cross.session.final_metrics is not None
    assert s_cross.session.final_metrics.total_llm_calls == 2
    assert s_cross.session.final_metrics.total_cost_usd is None
    assert s_cross.session.final_metrics.cost_source is None

    out_explicit = hydrated.get_trajectory("t-explicit")
    assert out_explicit is not None and out_explicit.trajectory.final_metrics is not None
    assert out_explicit.trajectory.final_metrics.total_cost_usd == 0.05
    assert out_explicit.trajectory.final_metrics.cost_source == "reported"

    # Under recompute=True, derived rollup omits partial cost.
    recomputed = hydrate(doc, recompute=True)
    rec_explicit = recomputed.get_trajectory("t-explicit")
    assert rec_explicit is not None and rec_explicit.trajectory.final_metrics is not None
    assert rec_explicit.trajectory.final_metrics.total_cost_usd is None
    assert rec_explicit.trajectory.final_metrics.cost_source is None

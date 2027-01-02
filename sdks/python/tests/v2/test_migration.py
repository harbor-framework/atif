"""Unit, security-sandboxing, ``load_trajectories()``, and Harbor corpus tests for migration."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

import atif
from atif.errors import MigrationError
from atif.findings import Finding, Severity, has_errors
from atif.migration import _AUDIO_MEDIA_TYPE_ALIASES, _normalize_timestamp_to_utc
from atif.v1 import (
    Agent as V1Agent,
)
from atif.v1 import (
    AudioSource as V1AudioSource,
)
from atif.v1 import (
    ContentPart as V1ContentPart,
)
from atif.v1 import (
    FinalMetrics as V1FinalMetrics,
)
from atif.v1 import (
    ImageSource as V1ImageSource,
)
from atif.v1 import (
    Metrics as V1Metrics,
)
from atif.v1 import (
    Observation as V1Observation,
)
from atif.v1 import (
    ObservationResult as V1ObservationResult,
)
from atif.v1 import (
    Step as V1Step,
)
from atif.v1 import (
    SubagentTrajectoryRef as V1SubagentTrajectoryRef,
)
from atif.v1 import (
    ToolCall as V1ToolCall,
)
from atif.v1 import (
    Trajectory as V1Trajectory,
)
from atif.v2.canonical_actions import CanonicalAction, CanonicalShellCommand, CanonicalSubagent
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.models import (
    Action,
    AgentMetadata,
    Citation,
    CompactionInfo,
    ContentPart,
    DocumentMeta,
    EnvironmentDefinition,
    ExtensionPayload,
    FinalMetrics,
    MediaSource,
    ModelMetadata,
    ReasoningContent,
    Session,
    Step,
    StepMetrics,
    ToolDefinition,
    Trajectory,
)
from atif.v2.records import ExtensionRecord, SessionRecord, UnknownRecord

_V1_OPAQUE_KEYS: frozenset[str] = frozenset({"extra", "arguments", "tool_definitions"})


def _normalize_v1(node: Any, *, _opaque: bool = False) -> Any:
    if _opaque or not isinstance(node, (dict, list)):
        return node
    if isinstance(node, list):
        return [_normalize_v1(item, _opaque=False) for item in node]
    out: dict[str, Any] = {}
    for key, val in node.items():
        if val is None or (key == "is_copied_context" and val is False):
            continue
        if key in _V1_OPAQUE_KEYS:
            out[key] = val
        elif key == "timestamp" and isinstance(val, str):
            norm_ts, _ = _normalize_timestamp_to_utc(val)
            out[key] = norm_ts
        elif key == "media_type" and isinstance(val, str):
            lowered = val.strip().lower()
            out[key] = _AUDIO_MEDIA_TYPE_ALIASES.get(lowered, lowered)
        else:
            out[key] = _normalize_v1(val, _opaque=False)
    return out


def _json_equal(left: Any, right: Any) -> bool:
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return bool(left == right)


def _minimal_v1(
    *,
    schema_version: Any = "ATIF-v1.8",
    session_id: str | None = "sess-1",
    trajectory_id: str | None = None,
    steps: list[V1Step] | None = None,
    **kwargs: Any,
) -> V1Trajectory:
    return V1Trajectory(
        schema_version=schema_version,
        session_id=session_id,
        trajectory_id=trajectory_id,
        agent=kwargs.pop("agent", V1Agent(name="agent", version="1.0.0")),
        steps=steps or [V1Step(step_id=1, source="user", message="hi")],
        **kwargs,
    )


def test_root_identifier_resolution_and_missing_id_error() -> None:
    """Root trajectory requires ``trajectory_id`` override, ``trajectory_id``, or ``session_id``."""
    no_ids = _minimal_v1(session_id=None, trajectory_id=None)
    with pytest.raises(MigrationError, match="omits both trajectory_id and session_id"):
        atif.upgrade_v1(no_ids)

    with pytest.raises(MigrationError, match="non-empty string"):
        atif.upgrade_v1(no_ids, trajectory_id="")

    with pytest.raises(MigrationError, match="non-empty string"):
        atif.upgrade_v1(_minimal_v1(), parent_trajectory_id="")

    upgraded = atif.upgrade_v1(no_ids, trajectory_id="explicit-root")
    assert upgraded.trajectories[0].trajectory_id == "explicit-root"
    assert upgraded.trajectories[0].session_id is None
    assert upgraded.sessions == []
    assert not has_errors(atif.validate_document(upgraded))

    rt = atif.downgrade_to_v1(upgraded)
    assert len(rt) == 1
    assert rt[0].trajectory_id is None
    assert rt[0].session_id is None

    # Both session_id and trajectory_id present -> preserve both; explicit override restores orig.
    both = _minimal_v1(session_id="s-both", trajectory_id="t-both")
    up_both = atif.upgrade_v1(both, trajectory_id="override-id")
    assert up_both.trajectories[0].trajectory_id == "override-id"
    assert up_both.trajectories[0].session_id == "s-both"
    rt_both = atif.downgrade_to_v1(up_both)
    assert rt_both[0].trajectory_id == "t-both"
    assert rt_both[0].session_id == "s-both"


def test_promote_by_copy_never_mutates_caller_input() -> None:
    """``upgrade_v1`` deep-copies all v1 dicts so mutating the result never mutates input."""
    v1_t = _minimal_v1(
        agent=V1Agent(
            name="coder",
            version="1.0",
            extra={"instructions": "be neat", "nested": {"count": 1}},
        ),
        steps=[
            V1Step(
                step_id=1,
                source="agent",
                message="calling",
                tool_calls=[
                    V1ToolCall(
                        tool_call_id="c1",
                        function_name="fn",
                        arguments={"items": [1, 2]},
                        extra={"tc_k": {"v": 1}},
                    )
                ],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            source_call_id="c1",
                            content="ok",
                            extra={"obs_k": {"v": 2}},
                        )
                    ]
                ),
                extra={"step_k": {"v": 3}},
            )
        ],
        extra={"root_k": {"v": 4}},
    )
    snapshot = json.dumps(v1_t.to_json_dict(), sort_keys=True)
    doc = atif.upgrade_v1(v1_t)

    # Mutate upgraded doc payloads heavily.
    traj_ext = doc.trajectories[0].trajectory.extensions
    assert traj_ext is not None
    traj_ext["com.harborframework.v1"]["extra"]["root_k"]["v"] = 999
    act = doc.trajectories[0].steps[0].actions[0]
    assert act.arguments is not None
    act.arguments["items"].append(3)

    assert json.dumps(v1_t.to_json_dict(), sort_keys=True) == snapshot


def test_media_root_sandboxing_and_sha256_digests(tmp_path: Path) -> None:
    """``media_root`` computes SHA-256 digests and blocks traversal, abs paths, and escapes."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    img_dir = media_root / "images"
    img_dir.mkdir()
    payload = b"\x89PNG\r\n\x1a\nfake-png-bytes"
    img_file = img_dir / "shot.png"
    img_file.write_bytes(payload)
    expected_digest = f"urn:sha256:{hashlib.sha256(payload).hexdigest()}"

    # Valid relative file + missing relative file + remote/inline URIs.
    v1_ok = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="images/shot.png"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="images/missing.png"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(
                            media_type="image/jpeg", path="https://example.com/a.jpg"
                        ),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/webp", path="gs://bucket/b.webp"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/gif", path="s3://bucket/c.gif"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(
                            media_type="image/png", path="data:image/png;base64,AA=="
                        ),
                    ),
                ],
            )
        ]
    )
    doc = atif.upgrade_v1(v1_ok, media_root=media_root)
    assert not has_errors(atif.validate_document(doc))
    parts = doc.trajectories[0].steps[0].content
    assert parts[0].source is not None
    assert parts[0].source.digest == expected_digest
    assert parts[0].source.size_bytes == len(payload)
    assert parts[1].source is not None and parts[1].source.digest is None
    for idx in (2, 3, 4, 5):
        src = parts[idx].source
        assert src is not None and src.digest is None

    # Create an outside file and symlinks trying to escape media_root.
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"SECRET")
    escape_link = media_root / "escape.png"
    escape_link.symlink_to(outside)
    dangling_escape = media_root / "dangling.png"
    dangling_escape.symlink_to(tmp_path / "does-not-exist-outside.png")
    escape_dir = media_root / "escape_dir"
    escape_dir.symlink_to(tmp_path)

    for bad_path in (
        str(outside),
        "/etc/passwd",
        "../secret.png",
        "images/../../secret.png",
        "escape.png",
        "dangling.png",
        "escape_dir/secret.png",
        f"file://{outside}",
        "images/bad\x00.png",
        ".",
        "C:\\Windows\\win.ini",
    ):
        bad_v1 = _minimal_v1(
            steps=[
                V1Step(
                    step_id=1,
                    source="user",
                    message=[
                        V1ContentPart(
                            type="image",
                            source=V1ImageSource(media_type="image/png", path=bad_path),
                        )
                    ],
                )
            ]
        )
        with pytest.raises(MigrationError):
            atif.upgrade_v1(bad_v1, media_root=media_root)


def test_metrics_extra_precedence_bool_rejection_and_inclusive_guard() -> None:
    """Alias precedence picks first non-negative int (never bool) and guards token inclusivity."""
    findings: list[Finding] = []
    v1_t = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="agent",
                message="step 1",
                metrics=V1Metrics(
                    prompt_tokens=100,
                    completion_tokens=40,
                    cached_tokens=20,
                    extra={
                        "cache_write_tokens": False,  # bool rejected!
                        "cache_write_input_tokens": -5,  # negative rejected!
                        "cache_creation_input_tokens": 30,  # picked!
                        "cache_creation_tokens": 10,  # lower precedence
                        "reasoning_tokens": True,  # bool rejected!
                        "reasoning_output_tokens": 15,  # picked!
                        "thoughts": 5,
                    },
                ),
            )
        ],
        final_metrics=V1FinalMetrics(
            total_prompt_tokens=100,
            total_completion_tokens=40,
            total_cached_tokens=80,
            extra={
                "total_cache_write_tokens": 50,  # 80 + 50 > 100 -> unpromoted!
                "total_reasoning_tokens": 60,  # 60 > 40 -> unpromoted!
            },
        ),
    )
    doc = atif.upgrade_v1(v1_t, on_finding=findings.append)
    assert not has_errors(atif.validate_document(doc))
    step_m = doc.trajectories[0].steps[0].metrics
    assert step_m is not None
    assert step_m.cache_write_tokens == 30
    assert step_m.reasoning_tokens == 15

    fm = doc.trajectories[0].trajectory.final_metrics
    assert fm is not None
    assert fm.total_cache_write_tokens is None
    assert fm.total_reasoning_tokens is None
    assert [f.rule_id for f in findings] == [
        "migration-unpromoted-metric-alias",
        "migration-unpromoted-metric-alias",
    ]


def test_upgrade_with_normalizer_and_unvalidated_audio_alias() -> None:
    """Optional ``normalizer`` enriches upgraded actions without clobbering subagent overlays."""

    class _ShellNorm:
        def normalize(self, action: Action) -> CanonicalAction | None:
            if action.name == "bash":
                return CanonicalAction(
                    shell_command=CanonicalShellCommand(
                        command=(action.arguments or {}).get("cmd", "")
                    )
                )
            return None

    # Construct an AudioSource bypassing v1's field validator to test upgrade-time alias folding.
    raw_audio = V1AudioSource.model_construct(
        media_type="audio/x-wav",
        path="clip.wav",
        duration_sec=2.0,
    )
    raw_part = V1ContentPart.model_construct(type="audio", text=None, source=raw_audio)
    v1_t = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[raw_part],
            ),
            V1Step(
                step_id=2,
                source="agent",
                message="",
                tool_calls=[
                    V1ToolCall(tool_call_id="b1", function_name="bash", arguments={"cmd": "pwd"})
                ],
            ),
        ]
    )
    doc = atif.upgrade_v1(v1_t, normalizer=_ShellNorm())
    assert not has_errors(atif.validate_document(doc))
    audio_part = doc.trajectories[0].steps[0].content[0]
    assert audio_part.source is not None and audio_part.source.media_type == "audio/wav"
    assert audio_part.extensions is not None
    assert audio_part.extensions["com.harborframework.v1"]["original_media_type"] == "audio/x-wav"

    act = doc.trajectories[0].steps[1].actions[0]
    assert act.canonical is not None and act.canonical.type == "shell_command"

    # Downgrading emits migration-lossy-downgrade because shell_command canonical is v2-only.
    down_findings: list[Finding] = []
    rt = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert any(f.rule_id == "migration-lossy-downgrade" for f in down_findings)
    V1Trajectory.model_validate(rt[0].model_dump(mode="python"))


def test_external_subagent_cycle_and_bad_resolver_return() -> None:
    """External subagent cycles emit ``migration-continuation-cycle``; bad resolver raises."""
    sub = _minimal_v1(
        trajectory_id="ext-sub",
        session_id="sess-sub",
        steps=[
            V1Step(
                step_id=1,
                source="agent",
                message="recurse",
                tool_calls=[V1ToolCall(tool_call_id="r1", function_name="sub", arguments={})],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            source_call_id="r1",
                            subagent_trajectory_ref=[
                                V1SubagentTrajectoryRef(trajectory_path="self.json")
                            ],
                        )
                    ]
                ),
            )
        ],
    )
    findings: list[Finding] = []
    doc = atif.upgrade_v1(
        sub, resolver=lambda ref: sub if ref == "self.json" else None, on_finding=findings.append
    )
    assert not has_errors(atif.validate_document(doc))
    assert {f.rule_id for f in findings} == {"migration-continuation-cycle"}

    bad_resolver: Any = lambda _ref: "not-a-trajectory"  # noqa: E731
    with pytest.raises(MigrationError, match="must return atif.v1.Trajectory or None"):
        atif.upgrade_v1(sub, resolver=bad_resolver)


def test_empty_collections_and_step_extra_end_time_roundtrip() -> None:
    """Explicit empty collections and ``step.extra.end_time`` round-trip losslessly."""
    v1_t = _minimal_v1(
        agent=V1Agent(name="empty-agent", version="1.0", tool_definitions=[]),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T12:00:00Z",
                source="user",
                message=[V1ContentPart(type="text", text="array-wrapped text")],
                extra={"end_time": "2026-10-30T12:00:05Z"},
            ),
            V1Step(
                step_id=2,
                timestamp="2026-10-30T12:00:06Z",
                source="agent",
                message=[],
                tool_calls=[],
                observation=V1Observation(results=[]),
            ),
            V1Step(
                step_id=3,
                timestamp="2026-10-30T12:00:07Z",
                source="agent",
                message="empty result",
                tool_calls=[
                    V1ToolCall(tool_call_id="e1", function_name="ping", arguments={}),
                    V1ToolCall(tool_call_id="e2", function_name="pong", arguments={}),
                ],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(source_call_id="e1"),
                        V1ObservationResult(source_call_id="e2", content=[]),
                    ]
                ),
            ),
        ],
    )
    doc = atif.upgrade_v1(v1_t)
    assert doc.trajectories[0].steps[0].end_time == "2026-10-30T12:00:05Z"
    assert not has_errors(atif.validate_document(doc))

    down_findings: list[Finding] = []
    rt = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert rt[0].to_json_dict() == v1_t.to_json_dict()


def test_downgrade_to_v1_native_v2_lossy_constructs_and_errors() -> None:
    """Every downgraded native v2 trajectory validates as ``v1.Trajectory`` and reports loss."""
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        sessions=[SessionRecord(session_id="s1", session=Session(title="Session Title"))],
        trajectories=[
            TrajectoryWithSteps(
                session_id="s1",
                trajectory_id="root-1",
                trajectory=Trajectory(
                    title="Root",
                    tags=["tag-a"],
                    agent=AgentMetadata(
                        name="native-agent",
                        # version omitted intentionally -> substituted with "unknown"
                        system_instructions="be helpful",
                        tools=[ToolDefinition(name="search", title="Web Search")],
                    ),
                    environments=[
                        EnvironmentDefinition(name="env1", cwd="/a"),
                        EnvironmentDefinition(name="env2", cwd="/b"),
                    ],
                    final_metrics=FinalMetrics(
                        total_input_tokens=10,
                        total_output_tokens=5,
                        total_llm_calls=1,
                        total_duration_ms=500.0,
                    ),
                ),
                steps=[
                    Step(
                        step_id=10,  # non-1-based step_id
                        source="system",
                        start_time="2026-12-31T23:59:60Z",  # RFC 3339 leap second
                        model=ModelMetadata(name="sys-model"),
                        metrics=StepMetrics(input_tokens=5, output_tokens=2),
                        compaction=CompactionInfo(trigger="manual", boundary="replace"),
                        content=[
                            ContentPart(type="text", text="sys "),
                            ContentPart(
                                type="reasoning",
                                reasoning=ReasoningContent(text="hidden", summarized=True),
                            ),
                            ContentPart(
                                type="video",
                                source=MediaSource(media_type="video/mp4", uri="clip.mp4"),
                            ),
                            ContentPart(
                                type="document",
                                source=MediaSource(media_type="application/pdf", uri="doc.pdf"),
                            ),
                            ContentPart(
                                type="image",
                                source=MediaSource(media_type="image/svg+xml", uri="vec.svg"),
                            ),
                            ContentPart(
                                type="audio",
                                source=MediaSource(media_type="audio/opus", uri="clip.opus"),
                            ),
                        ],
                        actions=[
                            Action(
                                action_id="sys-act",
                                name="sys_tool",
                                output=[ContentPart(type="text", text="sys out")],
                            )
                        ],
                    ),
                    Step(
                        step_id=11,
                        source="agent",
                        start_time="2026-12-31T23:59:59+02:00",
                        model=ModelMetadata(
                            name="m1",
                            reasoning_effort="high",
                            reasoning_budget=2048.0,
                        ),
                        citations=[Citation(uri="https://example.com", title="Ref")],
                        stop_reason="completed",
                        content=[ContentPart(type="text", text="answer")],
                        metrics=StepMetrics(input_tokens=10, output_tokens=5, duration_ms=120.0),
                        extensions={"com.harborframework.v1": {"llm_call_count": 0}},
                    ),
                ],
            ),
            TrajectoryWithSteps(
                session_id="s1",
                trajectory_id="root-1#retry-1",
                trajectory=Trajectory(
                    parent_trajectory_id="root-1",
                    parent_reason="retry",
                    parent_step_id=10,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="native-agent"),
                ),
                steps=[],
            ),
            TrajectoryWithSteps(
                session_id="s1",
                trajectory_id="empty-root",
                trajectory=Trajectory(agent=AgentMetadata(name="empty-agent")),
                steps=[],
            ),
        ],
        extensions=[
            ExtensionRecord(
                trajectory_id="root-1",
                extension=ExtensionPayload(namespace="com.example.x", data={"a": 1}),
            )
        ],
    )

    findings: list[Finding] = []
    downgraded = atif.downgrade_to_v1(doc, on_finding=findings.append)
    assert len(downgraded) == 2  # root-1 and empty-root; #retry-1 reported as dropped
    assert all(f.rule_id == "migration-lossy-downgrade" for f in findings)
    assert all(f.severity == Severity.WARNING for f in findings)
    assert len(findings) >= 8

    for t in downgraded:
        V1Trajectory.model_validate(t.model_dump(mode="python"))
        assert not has_errors(atif.validate_bytes(atif.dumps(t), format="v1_trajectory"))

    root_v1 = downgraded[0]
    assert root_v1.agent.version == "unknown"
    assert [s.step_id for s in root_v1.steps] == [1, 2]
    assert root_v1.steps[0].timestamp == "2026-12-31T23:59:59Z"
    assert root_v1.steps[0].metrics is None
    assert root_v1.steps[0].tool_calls is None
    assert root_v1.steps[0].model_name is None
    assert root_v1.steps[0].reasoning_content is None
    assert root_v1.steps[1].reasoning_effort == "high"
    assert root_v1.steps[1].extra == {"reasoning_budget": 2048.0}
    assert root_v1.steps[1].llm_call_count is None  # cleared because metrics present

    # Empty root got placeholder step.
    assert len(downgraded[1].steps) == 1
    assert downgraded[1].steps[0].source == "system"

    # Explicit downgrade of a gapped Delta child (parent lacks steps 1..9) raises MigrationError
    # rather than silently dropping the inherited prefix.
    delta_findings: list[Finding] = []
    with pytest.raises(MigrationError, match="Cannot downgrade Delta Mode trajectory"):
        atif.downgrade_to_v1(doc, trajectory_id="root-1#retry-1", on_finding=delta_findings.append)
    assert not any("Resolved Delta Mode prefix" in f.message for f in delta_findings)

    # Unknown trajectory_id raises MigrationError.
    with pytest.raises(MigrationError, match="not found"):
        atif.downgrade_to_v1(doc, trajectory_id="does-not-exist")


def test_load_trajectories_across_v1_v2_events_v2_trajectories_and_gzip(tmp_path: Path) -> None:
    """``load_trajectories()`` auto-detects and returns ``AtifTrajectoriesDocument``."""
    v1_path = tmp_path / "traj.json"
    v1_gz_path = tmp_path / "traj.json.gz"
    v1_obj = _minimal_v1(session_id="s-load")
    v1_bytes = atif.dumps(v1_obj)
    v1_path.write_bytes(v1_bytes)
    v1_gz_path.write_bytes(gzip.compress(v1_bytes, mtime=0))

    doc_from_v1 = atif.load_trajectories(v1_path)
    assert isinstance(doc_from_v1, AtifTrajectoriesDocument)
    assert doc_from_v1._origin == v1_path
    assert doc_from_v1.trajectories[0].trajectory_id == "s-load"
    assert not has_errors(atif.validate_document(doc_from_v1))

    doc_from_v1_gz = atif.load_trajectories(v1_gz_path)
    assert doc_from_v1_gz.trajectories[0].trajectory_id == "s-load"
    assert doc_from_v1_gz._origin == v1_gz_path

    # v2 trajectories path & stream
    v2_traj_path = tmp_path / "out.atif.jsonl"
    atif.dump(doc_from_v1, v2_traj_path)
    doc_from_v2 = atif.load_trajectories(v2_traj_path)
    assert isinstance(doc_from_v2, AtifTrajectoriesDocument)
    assert doc_from_v2._origin == v2_traj_path

    # v2 events .gz path
    v2_ev_bytes = (
        b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        b'{"type":"event","trajectory_id":"ev-1","event":{"event_id":"e1",'
        b'"timestamp":"2026-10-30T12:00:00Z","trajectory":{"agent":{"name":"ev-agent"}}}}\n'
        b'{"type":"event","trajectory_id":"ev-1","event":{"event_id":"e2",'
        b'"timestamp":"2026-10-30T12:00:01Z","step":{"source":"user","content":[{"text":"yo"}]}}}\n'
    )
    v2_ev_gz = tmp_path / "stream.atif-e.jsonl.gz"
    v2_ev_gz.write_bytes(gzip.compress(v2_ev_bytes, mtime=0))
    doc_from_ev = atif.load_trajectories(v2_ev_gz)
    assert isinstance(doc_from_ev, AtifTrajectoriesDocument)
    assert doc_from_ev._origin == v2_ev_gz
    assert doc_from_ev.trajectories[0].trajectory_id == "ev-1"
    assert len(doc_from_ev.trajectories[0].steps) == 1

    # In-memory BytesIO stream
    doc_stream = atif.load_trajectories(io.BytesIO(v1_bytes))
    assert doc_stream._origin is None
    assert doc_stream.trajectories[0].trajectory_id == "s-load"


@pytest.mark.parametrize(
    ("raw_ts", "expected_utc", "expect_naive"),
    [
        ("2026-10-30T12:00", "2026-10-30T12:00:00Z", True),
        ("2026-10-30T12", "2026-10-30T12:00:00Z", True),
        ("20261030T120000", "2026-10-30T12:00:00Z", True),
        ("2026-10-30T12:00:00+05", "2026-10-30T07:00:00Z", False),
        ("2026-10-30T12:00:00,5Z", "2026-10-30T12:00:00.5Z", False),
        ("2026-10-30T12:00:00 +05:00", "2026-10-30T07:00:00Z", False),
    ],
)
def test_archival_v1_iso8601_timestamps_and_roundtrip(
    raw_ts: str, expected_utc: str, expect_naive: bool
) -> None:
    """All archival ISO 8601 forms accepted by ``atif.v1.Step`` upgrade and round-trip cleanly."""
    v1_t = _minimal_v1(
        steps=[V1Step(step_id=1, timestamp=raw_ts, source="user", message="ts probe")]
    )
    findings: list[Finding] = []
    doc = atif.upgrade_v1(v1_t, on_finding=findings.append)
    assert not has_errors(atif.validate_document(doc))
    step = doc.trajectories[0].steps[0]
    assert step.start_time == expected_utc
    assert step.end_time == expected_utc
    if expect_naive:
        assert [f.rule_id for f in findings] == ["migration-naive-timestamp"]
    else:
        assert findings == []
    assert step.extensions is not None
    assert step.extensions["com.harborframework.v1"]["original_timestamp"] == raw_ts

    rt = atif.downgrade_to_v1(doc)
    assert rt[0].steps[0].timestamp == expected_utc
    assert _json_equal(
        _normalize_v1(rt[0].to_json_dict()),
        _normalize_v1(v1_t.to_json_dict()),
    )


@pytest.mark.parametrize(
    "overflow_ts",
    [
        "0001-01-01T00:30:00+01:00",
        "9999-12-31T23:30:00-01:00",
    ],
)
def test_timestamp_utc_overflow_raises_migration_error(overflow_ts: str) -> None:
    """Boundary dates that overflow ``datetime.astimezone(UTC)`` raise ``MigrationError``."""
    v1_t = _minimal_v1(
        steps=[V1Step(step_id=1, timestamp=overflow_ts, source="user", message="edge")]
    )
    with pytest.raises(MigrationError, match="timestamp"):
        atif.upgrade_v1(v1_t)


def test_depth_and_continuation_segment_bounds_raise_migration_error() -> None:
    """Deep subagent chains and unbounded continuation resolvers fail with ``MigrationError``."""
    # 1. 1,100-deep v2 subagent lineage in downgrade_to_v1()
    deep_trajs: list[TrajectoryWithSteps] = []
    for idx in range(1100):
        deep_trajs.append(
            TrajectoryWithSteps(
                session_id="s-deep",
                trajectory_id=f"t-{idx}",
                trajectory=Trajectory(
                    parent_trajectory_id=f"t-{idx - 1}" if idx > 0 else None,
                    parent_reason="subagent" if idx > 0 else None,
                    agent=AgentMetadata(name="deep", version="1.0"),
                ),
                steps=[
                    Step(step_id=1, source="user", content=[ContentPart(type="text", text="hi")])
                ],
            )
        )
    deep_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        trajectories=deep_trajs,
    )
    with pytest.raises(MigrationError, match="MAX_SUBAGENT_DEPTH"):
        atif.downgrade_to_v1(deep_doc)

    # 2. 1,500-deep non-cyclic external subagent chain via resolver in upgrade_v1()
    def _deep_sub_node(level: int) -> V1Trajectory:
        if level >= 1500:
            return _minimal_v1(trajectory_id=f"sub-{level}", session_id="s-sub")
        return _minimal_v1(
            trajectory_id=f"sub-{level}",
            session_id="s-sub",
            steps=[
                V1Step(
                    step_id=1,
                    source="agent",
                    message="spawn",
                    tool_calls=[V1ToolCall(tool_call_id="c1", function_name="sub", arguments={})],
                    observation=V1Observation(
                        results=[
                            V1ObservationResult(
                                source_call_id="c1",
                                subagent_trajectory_ref=[
                                    V1SubagentTrajectoryRef(trajectory_path=f"sub-{level + 1}.json")
                                ],
                            )
                        ]
                    ),
                )
            ],
        )

    def _deep_sub_resolver(ref: str) -> V1Trajectory | None:
        num = int(ref.removeprefix("sub-").removesuffix(".json"))
        return _deep_sub_node(num)

    with pytest.raises(MigrationError, match="MAX_SUBAGENT_DEPTH"):
        atif.upgrade_v1(_deep_sub_node(0), resolver=_deep_sub_resolver)

    # 3. Infinite fresh-ref continuation chain resolver
    counter = 0

    def _infinite_cont_resolver(_ref: str) -> V1Trajectory:
        nonlocal counter
        counter += 1
        return _minimal_v1(
            trajectory_id=f"cont-{counter}",
            session_id="s-cont",
            continued_trajectory_ref=f"cont-{counter + 1}.json",
        )

    head = _minimal_v1(
        trajectory_id="cont-0",
        session_id="s-cont",
        continued_trajectory_ref="cont-1.json",
    )
    with pytest.raises(MigrationError, match="MAX_CONTINUATION_SEGMENTS"):
        atif.upgrade_v1(head, resolver=_infinite_cont_resolver)


def test_downgrade_bumps_schema_version_and_drops_dangling_native_subagent_refs() -> None:
    """Downgraded v1 docs bump ``schema_version`` for newer features and drop dangling refs."""
    # v1.0 origin mutated in v2 to carry an audio part -> must bump to ATIF-v1.8.
    base_v1 = _minimal_v1(schema_version="ATIF-v1.0", session_id="s-bump")
    upgraded = atif.upgrade_v1(base_v1)
    upgraded.trajectories[0].steps[0].content.append(
        ContentPart(
            type="audio",
            source=MediaSource(media_type="audio/mpeg", uri="clip.mp3", duration_sec=1.0),
        )
    )
    bump_findings: list[Finding] = []
    rt_audio = atif.downgrade_to_v1(upgraded, on_finding=bump_findings.append)
    assert rt_audio[0].schema_version == "ATIF-v1.8"
    assert any(
        f.rule_id == "migration-lossy-downgrade" and f.field_path == "schema_version"
        for f in bump_findings
    )
    assert not has_errors(atif.validate_bytes(atif.dumps(rt_audio[0]), format="v1_trajectory"))

    # v1.0 origin with omitted session_id -> bumps to ATIF-v1.7 and passes strict v1 validation.
    no_sid_doc = atif.upgrade_v1(_minimal_v1(schema_version="ATIF-v1.0", session_id="s-temp"))
    no_sid_doc.trajectories[0].session_id = None
    rt_v17 = atif.downgrade_to_v1(no_sid_doc)
    assert rt_v17[0].schema_version == "ATIF-v1.7"
    assert not has_errors(atif.validate_bytes(atif.dumps(rt_v17[0]), format="v1_trajectory"))

    # Native v2 doc with both a dangling CanonicalSubagent and a real embedded child subagent.
    native_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                session_id="s-native",
                trajectory_id="root",
                trajectory=Trajectory(agent=AgentMetadata(name="orch", version="1.0")),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        content=[
                            ContentPart(type="action", action_id="a-dangling"),
                            ContentPart(type="action", action_id="a-real"),
                        ],
                        actions=[
                            Action(
                                action_id="a-dangling",
                                name="spawn_missing",
                                canonical=CanonicalAction(
                                    type="subagent",
                                    subagent=CanonicalSubagent(trajectory_id="does-not-exist"),
                                ),
                            ),
                            Action(
                                action_id="a-real",
                                name="spawn_real",
                                canonical=CanonicalAction(
                                    type="subagent",
                                    subagent=CanonicalSubagent(trajectory_id="child-ok"),
                                ),
                            ),
                        ],
                    )
                ],
            ),
            TrajectoryWithSteps(
                session_id="s-native",
                trajectory_id="child-ok",
                trajectory=Trajectory(
                    parent_trajectory_id="root",
                    parent_reason="subagent",
                    parent_action_id="a-real",
                    agent=AgentMetadata(name="worker", version="1.0"),
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        content=[ContentPart(type="text", text="done")],
                    )
                ],
            ),
        ],
    )
    native_findings: list[Finding] = []
    rt_native = atif.downgrade_to_v1(native_doc, on_finding=native_findings.append)
    assert len(rt_native) == 1
    assert any("dangling" in f.message for f in native_findings)
    # Only the valid embedded child ref survives; strict v1 validation reports 0 errors!
    obs = rt_native[0].steps[0].observation
    assert obs is not None and len(obs.results) == 1
    assert obs.results[0].source_call_id == "a-real"
    assert not has_errors(atif.validate_bytes(atif.dumps(rt_native[0]), format="v1_trajectory"))


def test_v15_tool_definitions_roundtrips_losslessly_without_version_bump() -> None:
    """Valid ``ATIF-v1.5`` with ``agent.tool_definitions`` stays ``ATIF-v1.5`` with 0 findings."""
    v15 = V1Trajectory(
        schema_version="ATIF-v1.5",
        session_id="s-v15",
        agent=V1Agent(
            name="demo",
            version="1.0",
            tool_definitions=[
                {
                    "type": "function",
                    "function": {"name": "search", "description": "Search docs"},
                }
            ],
        ),
        steps=[V1Step(step_id=1, source="user", message="hi")],
    )
    assert not has_errors(atif.validate_bytes(atif.dumps(v15), format="v1_trajectory"))
    up_findings: list[Finding] = []
    doc = atif.upgrade_v1(v15, on_finding=up_findings.append)
    assert up_findings == []
    assert not has_errors(atif.validate_document(doc))

    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert len(restored) == 1
    assert restored[0].schema_version == "ATIF-v1.5"
    assert not has_errors(atif.validate_bytes(atif.dumps(restored[0]), format="v1_trajectory"))
    assert _json_equal(_normalize_v1(restored[0].to_json_dict()), _normalize_v1(v15.to_json_dict()))


def test_v16_optional_fields_preserve_version_while_newer_gates_bump() -> None:
    """``ATIF-v1.6`` optional fields do not force bumps; added audio/child features still bump."""
    v16 = V1Trajectory(
        schema_version="ATIF-v1.6",
        session_id="s-v16",
        trajectory_id="t-v16",
        agent=V1Agent(name="demo", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                source="agent",
                message="calling tool",
                llm_call_count=2,
                tool_calls=[
                    V1ToolCall(
                        tool_call_id="c1",
                        function_name="run",
                        arguments={"x": 1},
                        extra={"tc_meta": True},
                    )
                ],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            source_call_id="c1",
                            content="ok",
                            extra={"obs_meta": True},
                        )
                    ]
                ),
            )
        ],
    )
    assert not has_errors(atif.validate_bytes(atif.dumps(v16), format="v1_trajectory"))
    up_findings: list[Finding] = []
    doc = atif.upgrade_v1(v16, on_finding=up_findings.append)
    assert up_findings == []
    down_findings: list[Finding] = []
    rt = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert rt[0].schema_version == "ATIF-v1.6"
    assert not has_errors(atif.validate_bytes(atif.dumps(rt[0]), format="v1_trajectory"))
    assert _json_equal(_normalize_v1(rt[0].to_json_dict()), _normalize_v1(v16.to_json_dict()))

    # v1.6 mutated in v2 to add an audio part -> must bump to ATIF-v1.8.
    audio_doc = atif.upgrade_v1(_minimal_v1(schema_version="ATIF-v1.6", session_id="s-v16-aud"))
    audio_doc.trajectories[0].steps[0].content.append(
        ContentPart(
            type="audio",
            source=MediaSource(media_type="audio/mpeg", uri="clip.mp3", duration_sec=1.0),
        )
    )
    aud_findings: list[Finding] = []
    rt_aud = atif.downgrade_to_v1(audio_doc, on_finding=aud_findings.append)
    assert rt_aud[0].schema_version == "ATIF-v1.8"
    assert any(
        f.rule_id == "migration-lossy-downgrade" and f.field_path == "schema_version"
        for f in aud_findings
    )
    assert not has_errors(atif.validate_bytes(atif.dumps(rt_aud[0]), format="v1_trajectory"))

    # v1.0 mutated in v2 to attach a native embedded child subagent -> must bump to ATIF-v1.7.
    v10_doc = atif.upgrade_v1(
        _minimal_v1(schema_version="ATIF-v1.0", session_id="s-v10-child"),
        trajectory_id="root-v10",
    )
    v10_doc.trajectories.append(
        TrajectoryWithSteps(
            session_id="s-v10-child",
            trajectory_id="child-v10",
            trajectory=Trajectory(
                parent_trajectory_id="root-v10",
                parent_reason="subagent",
                agent=AgentMetadata(name="worker", version="1.0"),
            ),
            steps=[
                Step(
                    step_id=1,
                    source="agent",
                    content=[ContentPart(type="text", text="child done")],
                )
            ],
        )
    )
    child_findings: list[Finding] = []
    rt_child = atif.downgrade_to_v1(v10_doc, on_finding=child_findings.append)
    assert rt_child[0].schema_version == "ATIF-v1.7"
    assert any(
        f.rule_id == "migration-lossy-downgrade" and f.field_path == "schema_version"
        for f in child_findings
    )
    assert not has_errors(atif.validate_bytes(atif.dumps(rt_child[0]), format="v1_trajectory"))


def test_downgrade_emits_lossy_warning_for_v2x_unknown_records_and_model_extras() -> None:
    """Dropping ``ATIF-v2.x`` ``unknown_records`` and ``model_extra`` emits warnings."""
    step = Step(
        step_id=1,
        source="agent",
        content=[
            ContentPart(type="text", text="hi", future_part="p"),  # type: ignore[call-arg]
            ContentPart(type="action", action_id="a1"),
        ],
        actions=[Action(action_id="a1", name="fn", future_action="a")],  # type: ignore[call-arg]
        metrics=StepMetrics(input_tokens=1, output_tokens=1, future_metrics=1),  # type: ignore[call-arg]
        future_step="s",  # type: ignore[call-arg]
    )
    entry = TrajectoryWithSteps(
        session_id="s1",
        trajectory_id="t1",
        trajectory=Trajectory(
            agent=AgentMetadata(name="ag", version="1.0", future_agent="ag"),  # type: ignore[call-arg]
            future_traj="t",  # type: ignore[call-arg]
        ),
        steps=[step],
    )
    entry._record_extra = {"traj_env_extra": 1}
    entry._register_step_envelope(step, session_id="s1", extra={"step_env_extra": 2})
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(
            schema_version="ATIF-v2.1",
            document_type="trajectories",
            future_meta="m",  # type: ignore[call-arg]
        ),
        sessions=[
            SessionRecord(
                session_id="s1",
                session=Session(future_session="sess"),  # type: ignore[call-arg]
                sess_env_extra=True,  # type: ignore[call-arg]
            )
        ],
        trajectories=[entry],
        unknown_records=[UnknownRecord(type="future_checkpoint", x=1)],  # type: ignore[call-arg]
    )
    doc._meta_extra = {"meta_env_extra": 3}

    findings: list[Finding] = []
    rt = atif.downgrade_to_v1(doc, on_finding=findings.append)
    assert len(rt) == 1
    assert all(f.rule_id == "migration-lossy-downgrade" for f in findings)
    joined = "\n".join(f.message for f in findings)
    for token in (
        "unrecognized ATIF-v2.x record",
        "meta_env_extra",
        "future_meta",
        "sess_env_extra",
        "future_session",
        "traj_env_extra",
        "step_env_extra",
        "future_traj",
        "future_agent",
        "future_step",
        "future_part",
        "future_action",
        "future_metrics",
    ):
        assert token in joined, f"Missing lossy warning for {token!r} in:\n{joined}"


def test_media_root_fifo_intermediate_symlink_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sandboxed ``media_root`` skips FIFOs without blocking, blocks symlinks, and caps bytes."""
    import atif.migration as migration_mod

    media_root = tmp_path / "media"
    media_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"SECRET")

    # 1. FIFO must not block and produces (digest=None, size_bytes=None).
    fifo_path = media_root / "pipe.png"
    os.mkfifo(fifo_path)
    v1_fifo = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="pipe.png"),
                    )
                ],
            )
        ]
    )
    doc_fifo = atif.upgrade_v1(v1_fifo, media_root=media_root)
    fifo_src = doc_fifo.trajectories[0].steps[0].content[0].source
    assert fifo_src is not None
    assert fifo_src.digest is None
    assert fifo_src.size_bytes is None

    # 2. Intermediate symlink directory is rejected via dir_fd + O_NOFOLLOW.
    (media_root / "link_dir").symlink_to(outside)
    v1_link_dir = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="link_dir/secret.png"),
                    )
                ],
            )
        ]
    )
    with pytest.raises(MigrationError, match="Symlink component"):
        atif.upgrade_v1(v1_link_dir, media_root=media_root)

    # 3. File exceeding MAX_MEDIA_BYTES raises MigrationError.
    big_file = media_root / "big.png"
    big_file.write_bytes(b"x" * 64)
    monkeypatch.setattr(migration_mod, "MAX_MEDIA_BYTES", 16)
    v1_big = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="big.png"),
                    )
                ],
            )
        ]
    )
    with pytest.raises(MigrationError, match="MAX_MEDIA_BYTES"):
        atif.upgrade_v1(v1_big, media_root=media_root)


def test_empty_continued_trajectory_ref_emits_unresolved_warning() -> None:
    """Empty ``continued_trajectory_ref=''`` emits ``migration-unresolved-external-ref``."""
    v1_t = _minimal_v1(continued_trajectory_ref="")
    findings: list[Finding] = []
    doc = atif.upgrade_v1(v1_t, on_finding=findings.append)
    assert not has_errors(atif.validate_document(doc))
    assert [f.rule_id for f in findings] == ["migration-unresolved-external-ref"]
    assert findings[0].severity == Severity.WARNING
    rt = atif.downgrade_to_v1(doc)
    assert rt[0].continued_trajectory_ref == ""


_HARBOR_CORPUS_ENV = os.environ.get("ATIF_HARBOR_CORPUS_DIR")


@pytest.mark.skipif(
    not _HARBOR_CORPUS_ENV or not Path(_HARBOR_CORPUS_ENV).is_dir(),
    reason="Set ATIF_HARBOR_CORPUS_DIR to a harbor-fc76b3a checkout to run corpus round-trip tests",
)
def test_harbor_fc76b3a_corpus_roundtrip() -> None:
    """All 12 checked-in Harbor v1 trajectories upgrade with 0 errors and round-trip losslessly."""
    corpus_root = Path(_HARBOR_CORPUS_ENV or "")
    corpus_files: list[Path] = []
    for path in sorted(corpus_root.rglob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if (
            isinstance(raw, dict)
            and isinstance(raw.get("schema_version"), str)
            and raw["schema_version"].startswith("ATIF-v1")
        ):
            corpus_files.append(path)

    assert len(corpus_files) == 12, f"Expected 12 Harbor v1 files, found {len(corpus_files)}"

    for path in corpus_files:
        raw_input = json.loads(path.read_text(encoding="utf-8"))
        v1_traj = atif.load(path, format="v1_trajectory")
        assert isinstance(v1_traj, V1Trajectory)

        doc = atif.upgrade_v1(v1_traj)
        assert not has_errors(atif.validate_document(doc)), path.name
        assert not has_errors(atif.validate_bytes(atif.dumps(doc), format="v2_trajectories")), (
            path.name
        )

        down_findings: list[Finding] = []
        restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
        assert down_findings == [], f"{path.name}: {down_findings}"
        assert len(restored) == 1
        V1Trajectory.model_validate(restored[0].model_dump(mode="python"))
        assert _json_equal(
            _normalize_v1(restored[0].to_json_dict()),
            _normalize_v1(raw_input),
        ), f"Round-trip mismatch for {path.relative_to(corpus_root)}"

    # Also test the resolved forward continuation chain + external summarization subagents.
    terminus_dir = corpus_root / "tests" / "golden" / "terminus_2"
    seg0_path = terminus_dir / "hello-world-context-summarization-linear-history.trajectory.json"
    seg1_path = (
        terminus_dir / "hello-world-context-summarization-linear-history.trajectory.cont-1.json"
    )
    seg0 = atif.load(seg0_path, format="v1_trajectory")
    seg1 = atif.load(seg1_path, format="v1_trajectory")
    assert isinstance(seg0, V1Trajectory)
    assert isinstance(seg1, V1Trajectory)

    def _resolve_harbor(ref: str) -> V1Trajectory | None:
        if ref == "trajectory.cont-1.json":
            return seg1
        candidate = terminus_dir / f"hello-world-context-summarization.{ref}"
        if candidate.is_file():
            loaded = atif.load(candidate, format="v1_trajectory")
            return loaded if isinstance(loaded, V1Trajectory) else None
        return None

    chain_findings: list[Finding] = []
    chain_doc = atif.upgrade_v1(seg0, resolver=_resolve_harbor, on_finding=chain_findings.append)
    assert chain_findings == []
    assert not has_errors(atif.validate_document(chain_doc))
    assert len(chain_doc.trajectories) == 4
    assert len(chain_doc.trajectories[0].steps) == 9

    down_chain_findings: list[Finding] = []
    chain_restored = atif.downgrade_to_v1(chain_doc, on_finding=down_chain_findings.append)
    assert down_chain_findings == []
    assert len(chain_restored) == 2
    for seg_rt, seg_orig in zip(chain_restored, (seg0, seg1), strict=True):
        V1Trajectory.model_validate(seg_rt.model_dump(mode="python"))
        assert _json_equal(
            _normalize_v1(seg_rt.to_json_dict()),
            _normalize_v1(seg_orig.to_json_dict()),
        )


def test_downgrade_delta_vs_self_contained_copied_context_and_nested_chains() -> None:
    """Delta downgrade preserves ``is_copied_context=True`` identically to Self-Contained mode."""
    # Construct a 3-level nested branch tree in both Delta Mode and Self-Contained Mode:
    #   main:         [step 1 (user), step 2 (agent)]
    #   main#retry-1: forks after step 1 -> inherits [step 1], native [step 2', step 3']
    #   main#retry-2: forks from main#retry-1 after step 2 -> inherits [step 1, step 2'],
    #                 native [step 3'']
    #   main#empty:   forks from main#retry-1 after step 2 -> inherits [step 1, step 2'],
    #                 native []
    s1 = Step(
        step_id=1,
        source="user",
        start_time="2026-10-30T10:00:00Z",
        content=[ContentPart(type="text", text="shared prompt")],
    )
    s2_main = Step(
        step_id=2,
        source="agent",
        start_time="2026-10-30T10:00:01Z",
        content=[ContentPart(type="text", text="main attempt")],
    )
    s2_r1 = Step(
        step_id=2,
        source="agent",
        start_time="2026-10-30T10:00:02Z",
        content=[ContentPart(type="text", text="retry-1 attempt")],
    )
    s3_r1 = Step(
        step_id=3,
        source="user",
        start_time="2026-10-30T10:00:03Z",
        content=[ContentPart(type="text", text="retry-1 follow-up")],
    )
    s3_r2 = Step(
        step_id=3,
        source="agent",
        start_time="2026-10-30T10:00:04Z",
        content=[ContentPart(type="text", text="retry-2 final")],
    )

    delta_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main",
                trajectory=Trajectory(agent=AgentMetadata(name="agent-a", version="1.0")),
                steps=[s1, s2_main],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#retry-1",
                trajectory=Trajectory(
                    parent_trajectory_id="main",
                    parent_reason="retry",
                    parent_step_id=1,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[s2_r1, s3_r1],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#retry-2",
                trajectory=Trajectory(
                    parent_trajectory_id="main#retry-1",
                    parent_reason="retry",
                    parent_step_id=2,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[s3_r2],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#empty",
                trajectory=Trajectory(
                    parent_trajectory_id="main#retry-1",
                    parent_reason="retry",
                    parent_step_id=2,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[],
            ),
        ],
    )
    self_contained_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main",
                trajectory=Trajectory(agent=AgentMetadata(name="agent-a", version="1.0")),
                steps=[s1, s2_main],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#retry-1",
                trajectory=Trajectory(
                    parent_trajectory_id="main",
                    parent_reason="retry",
                    parent_step_id=1,
                    parent_steps_excluded=False,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    s1.model_copy(update={"original_trajectory_id": "main"}),
                    s2_r1,
                    s3_r1,
                ],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#retry-2",
                trajectory=Trajectory(
                    parent_trajectory_id="main#retry-1",
                    parent_reason="retry",
                    parent_step_id=2,
                    parent_steps_excluded=False,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    s1.model_copy(update={"original_trajectory_id": "main"}),
                    s2_r1.model_copy(update={"original_trajectory_id": "main#retry-1"}),
                    s3_r2,
                ],
            ),
            TrajectoryWithSteps(
                session_id="sess-delta",
                trajectory_id="main#empty",
                trajectory=Trajectory(
                    parent_trajectory_id="main#retry-1",
                    parent_reason="retry",
                    parent_step_id=2,
                    parent_steps_excluded=False,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    s1.model_copy(update={"original_trajectory_id": "main"}),
                    s2_r1.model_copy(update={"original_trajectory_id": "main#retry-1"}),
                ],
            ),
        ],
    )

    assert not has_errors(atif.validate_document(delta_doc))
    assert not has_errors(atif.validate_document(self_contained_doc))

    expected_flags = {
        "main#retry-1": [True, None, None],
        "main#retry-2": [True, True, None],
        "main#empty": [True, True],
    }
    for tid, flags in expected_flags.items():
        delta_v1 = atif.downgrade_to_v1(delta_doc, trajectory_id=tid)[0]
        sc_v1 = atif.downgrade_to_v1(self_contained_doc, trajectory_id=tid)[0]
        assert [s.is_copied_context for s in delta_v1.steps] == flags
        assert [s.is_copied_context for s in sc_v1.steps] == flags
        assert delta_v1.to_json_dict() == sc_v1.to_json_dict()


def test_upgrade_deduplicates_repeated_external_child_trajectory_refs() -> None:
    """Repeated external refs to the same ``child.json`` allocate one worker and keep all obs."""
    child_v1 = V1Trajectory(
        schema_version="ATIF-v1.8",
        session_id="sess-shared",
        trajectory_id="worker-1",
        agent=V1Agent(name="worker", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:01Z",
                source="agent",
                message="done",
                metrics=V1Metrics(prompt_tokens=23, completion_tokens=5, cost_usd=0.40),
            )
        ],
        final_metrics=V1FinalMetrics(
            total_prompt_tokens=23,
            total_completion_tokens=5,
            total_cost_usd=0.40,
            total_steps=1,
        ),
    )
    parent_v1 = V1Trajectory(
        schema_version="ATIF-v1.8",
        session_id="sess-shared",
        trajectory_id="root-1",
        agent=V1Agent(name="orchestrator", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:00Z",
                source="agent",
                message="delegating",
                tool_calls=[
                    V1ToolCall(
                        tool_call_id="call-1",
                        function_name="run_worker",
                        arguments={"task": "x"},
                    )
                ],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            source_call_id="call-1",
                            content="status: started",
                            subagent_trajectory_ref=[
                                V1SubagentTrajectoryRef(
                                    trajectory_id="worker-1",
                                    trajectory_path="child.json",
                                )
                            ],
                        ),
                        V1ObservationResult(
                            source_call_id="call-1",
                            content="status: completed",
                            subagent_trajectory_ref=[
                                V1SubagentTrajectoryRef(
                                    trajectory_id="worker-1",
                                    trajectory_path="child.json",
                                )
                            ],
                        ),
                    ]
                ),
            ),
            V1Step(
                step_id=2,
                timestamp="2026-10-30T10:00:02Z",
                source="agent",
                message="checking same worker without repeating trajectory_id",
                tool_calls=[
                    V1ToolCall(
                        tool_call_id="call-2",
                        function_name="check_worker",
                        arguments={},
                    )
                ],
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            source_call_id="call-2",
                            content="still done",
                            subagent_trajectory_ref=[
                                V1SubagentTrajectoryRef(trajectory_path="child.json")
                            ],
                        )
                    ]
                ),
            ),
        ],
    )

    def _resolve(ref: str) -> V1Trajectory | None:
        # Return a fresh copy on each call, mimicking disk-backed resolvers.
        return child_v1.model_copy(deep=True) if ref == "child.json" else None

    findings: list[Finding] = []
    doc = atif.upgrade_v1(parent_v1, resolver=_resolve, on_finding=findings.append)
    assert findings == []
    assert not has_errors(atif.validate_document(doc))
    assert [t.trajectory_id for t in doc.trajectories] == ["root-1", "worker-1"]
    assert len(doc.sessions) == 1
    fm = doc.sessions[0].session.final_metrics
    assert fm is not None
    assert fm.total_input_tokens == 23
    assert fm.total_output_tokens == 5
    assert fm.total_llm_calls == 3
    # root-1's two agent steps omit metrics, so Session.final_metrics omits partial cost
    # while worker-1 retains its complete cost and is only counted once in the session.
    assert fm.total_cost_usd is None
    worker_fm = doc.trajectories[1].trajectory.final_metrics
    assert worker_fm is not None
    assert worker_fm.total_cost_usd == pytest.approx(0.40)

    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert len(restored) == 1
    assert _json_equal(
        _normalize_v1(restored[0].to_json_dict()),
        _normalize_v1(parent_v1.to_json_dict()),
    )


def test_continuation_chain_allows_shared_trajectory_id_across_files() -> None:
    """Distinct continuation files sharing a logical ``trajectory_id`` concatenate cleanly."""
    first = V1Trajectory(
        schema_version="ATIF-v1.8",
        session_id="sess-cont",
        trajectory_id="t1",
        agent=V1Agent(name="agent-c", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:00Z",
                source="user",
                message="step 1",
            ),
            V1Step(
                step_id=2,
                timestamp="2026-10-30T10:00:01Z",
                source="agent",
                message="step 2",
            ),
        ],
        continued_trajectory_ref="second.json",
    )
    second = V1Trajectory(
        schema_version="ATIF-v1.8",
        session_id="sess-cont",
        trajectory_id="t1",
        agent=V1Agent(name="agent-c", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:02Z",
                source="agent",
                message="step 3 from second file",
            )
        ],
    )

    findings: list[Finding] = []
    doc = atif.upgrade_v1(
        first,
        resolver=lambda ref: second.model_copy(deep=True) if ref == "second.json" else None,
        on_finding=findings.append,
    )
    assert findings == []
    assert not has_errors(atif.validate_document(doc))
    assert len(doc.trajectories) == 1
    assert [s.step_id for s in doc.trajectories[0].steps] == [1, 2, 3]
    assert doc.trajectories[0].steps[2].content[0].text == "step 3 from second file"

    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert len(restored) == 2
    for actual, expected in zip(restored, (first, second), strict=True):
        assert _json_equal(
            _normalize_v1(actual.to_json_dict()),
            _normalize_v1(expected.to_json_dict()),
        )


def test_v1_replace_compaction_populates_summary_from_observation_content() -> None:
    """v1 ``replace`` compaction without subagent ref uses observation text for ``summary``."""
    v1_traj = V1Trajectory(
        schema_version="ATIF-v1.8",
        session_id="sess-comp",
        trajectory_id="traj-comp",
        agent=V1Agent(name="agent-cm", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:00Z",
                source="user",
                message="Initial request",
            ),
            V1Step(
                step_id=2,
                timestamp="2026-10-30T10:00:01Z",
                source="system",
                message="Context compacted",
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            content="Real compacted replacement summary of prior work."
                        )
                    ]
                ),
                extra={"context_management": {"type": "compaction", "boundary": "replace"}},
            ),
            V1Step(
                step_id=3,
                timestamp="2026-10-30T10:00:02Z",
                source="system",
                message="Fallback marker without observation",
                extra={"context_management": {"type": "compaction", "boundary": "replace"}},
            ),
        ],
    )

    findings: list[Finding] = []
    doc = atif.upgrade_v1(v1_traj, on_finding=findings.append)
    assert findings == []
    assert not has_errors(atif.validate_document(doc))

    comp_step = doc.trajectories[0].steps[1]
    assert comp_step.compaction is not None
    assert comp_step.compaction.boundary == "replace"
    assert comp_step.compaction.summary == "Real compacted replacement summary of prior work."
    # Synthetic observation action is still preserved for lossless round-trip export.
    assert len(comp_step.actions) == 1
    assert comp_step.actions[0].extensions is not None
    assert (
        comp_step.actions[0].extensions["com.harborframework.v1"]["synthetic_observation"] is True
    )

    fallback_step = doc.trajectories[0].steps[2]
    assert fallback_step.compaction is not None
    assert fallback_step.compaction.summary == "Fallback marker without observation"

    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert _json_equal(
        _normalize_v1(restored[0].to_json_dict()),
        _normalize_v1(v1_traj.to_json_dict()),
    )


def test_downgrade_timestamp_uses_current_start_time_utc_z_not_stale_original() -> None:
    """Downgrade emits UTC ``Z`` from ``Step.start_time``; ``original_timestamp`` is archival."""
    v1_traj = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T12:00:00+02:00",
                source="user",
                message="hello",
            )
        ]
    )
    doc = atif.upgrade_v1(v1_traj)
    step = doc.trajectories[0].steps[0]
    assert step.start_time == "2026-10-30T10:00:00Z"
    assert step.extensions is not None
    assert (
        step.extensions["com.harborframework.v1"]["original_timestamp"]
        == "2026-10-30T12:00:00+02:00"
    )

    unedited = atif.downgrade_to_v1(doc)
    assert unedited[0].steps[0].timestamp == "2026-10-30T10:00:00Z"

    # Editing v2 Step.start_time MUST take effect on downgrade instead of reverting to 12:00+02:00.
    doc.trajectories[0].steps[0] = step.model_copy(update={"start_time": "2026-10-30T11:00:00Z"})
    edited = atif.downgrade_to_v1(doc)
    assert edited[0].steps[0].timestamp == "2026-10-30T11:00:00Z"


def test_v16_session_id_only_subagent_ref_upgrades_and_roundtrips() -> None:
    """ATIF-v1.6 ``SubagentTrajectoryRef`` with only ``session_id`` upgrades and round-trips."""
    raw = {
        "schema_version": "ATIF-v1.6",
        "session_id": "sess-v16",
        "agent": {"name": "legacy-agent", "version": "1.0.0"},
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-10-30T10:00:00Z",
                "source": "agent",
                "message": "spawned worker",
                "tool_calls": [
                    {
                        "tool_call_id": "tc-1",
                        "function_name": "delegate",
                        "arguments": {},
                    }
                ],
                "observation": {
                    "results": [
                        {
                            "source_call_id": "tc-1",
                            "content": "ok",
                            "subagent_trajectory_ref": [{"session_id": "worker"}],
                        }
                    ]
                },
            }
        ],
    }
    raw_bytes = json.dumps(raw).encode("utf-8")
    assert not has_errors(atif.validate_bytes(raw_bytes, format="v1_trajectory"))
    loaded = atif.loads(raw_bytes, format="v1_trajectory")
    assert isinstance(loaded, V1Trajectory)

    findings: list[Finding] = []
    doc = atif.upgrade_v1(loaded, on_finding=findings.append)
    assert findings == []
    assert not has_errors(atif.validate_document(doc))

    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert down_findings == []
    assert len(restored) == 1
    assert restored[0].schema_version == "ATIF-v1.6"
    assert _json_equal(
        _normalize_v1(restored[0].to_json_dict()),
        _normalize_v1(raw),
    )


def test_downgrade_deep_delta_chain_over_256_hops_and_broken_delta_raises() -> None:
    """Deep (>256 hop) acyclic Delta chains preserve inherited prefix; broken chains raise."""
    shared_step = Step(
        step_id=1,
        source="user",
        start_time="2026-10-30T10:00:00Z",
        content=[ContentPart(type="text", text="shared prompt")],
    )
    trajectories: list[TrajectoryWithSteps] = [
        TrajectoryWithSteps(
            session_id="sess-deep",
            trajectory_id="root",
            trajectory=Trajectory(agent=AgentMetadata(name="agent-a", version="1.0")),
            steps=[
                shared_step,
                Step(
                    step_id=2,
                    source="agent",
                    start_time="2026-10-30T10:00:01Z",
                    content=[ContentPart(type="text", text="root reply")],
                ),
            ],
        )
    ]
    prev_tid = "root"
    for hop in range(1, 257):
        cur_tid = f"retry-{hop}"
        trajectories.append(
            TrajectoryWithSteps(
                session_id="sess-deep",
                trajectory_id=cur_tid,
                trajectory=Trajectory(
                    parent_trajectory_id=prev_tid,
                    parent_reason="retry",
                    parent_step_id=1,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    Step(
                        step_id=2,
                        source="agent",
                        start_time="2026-10-30T10:00:02Z",
                        content=[ContentPart(type="text", text=f"reply-{hop}")],
                    )
                ],
            )
        )
        prev_tid = cur_tid

    deep_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=trajectories,
    )
    assert len(deep_doc.trajectories) == 257

    leaf_findings: list[Finding] = []
    exported_list = atif.downgrade_to_v1(
        deep_doc, trajectory_id=prev_tid, on_finding=leaf_findings.append
    )
    assert len(exported_list) == 1
    leaf_v1 = exported_list[0]
    assert [s.step_id for s in leaf_v1.steps] == [1, 2]
    assert [s.is_copied_context for s in leaf_v1.steps] == [True, None]
    assert leaf_v1.steps[0].message == "shared prompt"
    assert leaf_v1.steps[1].message == "reply-256"
    V1Trajectory.model_validate(leaf_v1.model_dump(mode="python"))
    assert not has_errors(atif.validate_bytes(atif.dumps(leaf_v1), format="v1_trajectory"))

    # Cyclic Delta chain raises MigrationError instead of silently dropping inherited prefix.
    cyclic_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                session_id="s-cyc",
                trajectory_id="a",
                trajectory=Trajectory(
                    parent_trajectory_id="b",
                    parent_reason="retry",
                    parent_step_id=1,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    Step(step_id=2, source="agent", content=[ContentPart(type="text", text="a")])
                ],
            ),
            TrajectoryWithSteps(
                session_id="s-cyc",
                trajectory_id="b",
                trajectory=Trajectory(
                    parent_trajectory_id="a",
                    parent_reason="retry",
                    parent_step_id=1,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    Step(step_id=2, source="agent", content=[ContentPart(type="text", text="b")])
                ],
            ),
        ],
    )
    cyc_findings: list[Finding] = []
    with pytest.raises(MigrationError, match="Cannot downgrade Delta Mode trajectory"):
        atif.downgrade_to_v1(cyclic_doc, trajectory_id="a", on_finding=cyc_findings.append)
    assert not any("Resolved Delta Mode prefix" in f.message for f in cyc_findings)

    # Gapped Delta chain (child starts at step 3 while parent only supplies step 1) raises.
    gapped_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                session_id="s-gap",
                trajectory_id="parent",
                trajectory=Trajectory(agent=AgentMetadata(name="agent-a", version="1.0")),
                steps=[
                    Step(step_id=1, source="user", content=[ContentPart(type="text", text="p")])
                ],
            ),
            TrajectoryWithSteps(
                session_id="s-gap",
                trajectory_id="child",
                trajectory=Trajectory(
                    parent_trajectory_id="parent",
                    parent_reason="retry",
                    parent_step_id=2,
                    parent_steps_excluded=True,
                    agent=AgentMetadata(name="agent-a", version="1.0"),
                ),
                steps=[
                    Step(step_id=3, source="agent", content=[ContentPart(type="text", text="c")])
                ],
            ),
        ],
    )
    with pytest.raises(MigrationError, match="Cannot downgrade Delta Mode trajectory"):
        atif.downgrade_to_v1(gapped_doc, trajectory_id="child")


def test_v16_session_only_ref_bumped_to_v18_by_audio_strips_unrepresentable_ref() -> None:
    """Upgraded v1.6 session_id-only ref + added audio exports valid ATIF-v1.8 with warning."""
    raw = {
        "schema_version": "ATIF-v1.6",
        "session_id": "sess-v16",
        "agent": {"name": "legacy-agent", "version": "1.0.0"},
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-10-30T10:00:00Z",
                "source": "agent",
                "message": "spawned worker",
                "tool_calls": [
                    {
                        "tool_call_id": "tc-1",
                        "function_name": "delegate",
                        "arguments": {},
                    }
                ],
                "observation": {
                    "results": [
                        {
                            "source_call_id": "tc-1",
                            "content": "ok",
                            "subagent_trajectory_ref": [{"session_id": "worker"}],
                        }
                    ]
                },
            }
        ],
    }
    loaded = atif.loads(json.dumps(raw).encode("utf-8"), format="v1_trajectory")
    assert isinstance(loaded, V1Trajectory)
    doc = atif.upgrade_v1(loaded)

    # Edit v2 document to add an audio ContentPart (forces target schema_version -> ATIF-v1.8).
    step = doc.trajectories[0].steps[0]
    audio_part = ContentPart(
        type="audio",
        source=MediaSource(media_type="audio/mpeg", uri="clip.mp3"),
    )
    doc.trajectories[0].steps[0] = step.model_copy(update={"content": [*step.content, audio_part]})
    assert not has_errors(atif.validate_document(doc))

    down_findings: list[Finding] = []
    exported_list = atif.downgrade_to_v1(doc, on_finding=down_findings.append)
    assert len(exported_list) == 1
    exported = exported_list[0]
    assert exported.schema_version == "ATIF-v1.8"
    assert exported.steps[0].observation is not None
    assert exported.steps[0].observation.results[0].subagent_trajectory_ref is None
    assert any(
        f.rule_id == "migration-lossy-downgrade"
        and f.severity == Severity.WARNING
        and "session_id-only" in f.message
        for f in down_findings
    )
    assert any(
        f.rule_id == "migration-lossy-downgrade" and "ATIF-v1.8" in f.message for f in down_findings
    )

    # Must pass BOTH Pydantic model_validate AND strict wire validate_bytes with 0 errors.
    V1Trajectory.model_validate(exported.model_dump(mode="python"))
    assert not has_errors(atif.validate_bytes(atif.dumps(exported), format="v1_trajectory"))


def test_orphan_subset_tokens_unpromoted_validates_strictly_and_roundtrips() -> None:
    """Orphan subset tokens stay in com.harborframework.v1, validate strictly, and round-trip."""
    v1_traj = V1Trajectory(
        schema_version="ATIF-v1.6",
        session_id="sess-orphan-toks",
        agent=V1Agent(name="demo", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                timestamp="2026-10-30T10:00:00Z",
                source="agent",
                message="step with orphan subset metrics",
                metrics=V1Metrics(
                    cached_tokens=40,
                    extra={"cache_write_tokens": 10, "reasoning_tokens": 15},
                ),
            ),
            V1Step(
                step_id=2,
                timestamp="2026-10-30T10:00:01Z",
                source="agent",
                message="step with cached_tokens > prompt_tokens",
                metrics=V1Metrics(
                    prompt_tokens=20,
                    cached_tokens=50,
                ),
            ),
        ],
        final_metrics=V1FinalMetrics(
            total_cached_tokens=90,
            total_steps=2,
            extra={"total_cache_write_tokens": 10, "total_reasoning_tokens": 15},
        ),
    )

    findings: list[Finding] = []
    upgraded = atif.upgrade_v1(v1_traj, on_finding=findings.append)

    # Every unpromoted token field emits migration-unpromoted-metric-alias WARNING.
    assert [f.field_path for f in findings] == [
        "metrics.cached_tokens",
        "metrics.extra.cache_write_tokens",
        "metrics.extra.reasoning_tokens",
        "metrics.cached_tokens",
        "final_metrics.total_cached_tokens",
        "final_metrics.extra.total_cache_write_tokens",
        "final_metrics.extra.total_reasoning_tokens",
    ]
    assert all(
        f.rule_id == "migration-unpromoted-metric-alias" and f.severity == Severity.WARNING
        for f in findings
    )

    # Upgraded ATIF v2 document must pass strict validation (no non-inclusive-tokens errors!).
    assert atif.validate_document(upgraded) == []
    assert atif.validate_bytes(atif.dumps(upgraded), format="v2_trajectories") == []

    # Verify subset fields were not promoted into invalid v2 token slots.
    traj = upgraded.trajectories[0]
    m1 = traj.steps[0].metrics
    assert m1 is not None
    assert m1.input_tokens is None
    assert m1.output_tokens is None
    assert m1.cache_read_tokens is None
    assert m1.cache_write_tokens is None
    assert m1.reasoning_tokens is None
    assert m1.extensions is not None
    assert m1.extensions["com.harborframework.v1"]["unpromoted_cached_tokens"] == 40

    m2 = traj.steps[1].metrics
    assert m2 is not None
    assert m2.input_tokens == 20
    assert m2.cache_read_tokens is None
    assert m2.extensions is not None
    assert m2.extensions["com.harborframework.v1"]["unpromoted_cached_tokens"] == 50

    fm = traj.trajectory.final_metrics
    assert fm is not None
    assert fm.total_input_tokens is None
    assert fm.total_output_tokens is None
    assert fm.total_cache_read_tokens is None
    assert fm.total_cache_write_tokens is None
    assert fm.total_reasoning_tokens is None
    assert fm.extensions is not None
    assert fm.extensions["com.harborframework.v1"]["unpromoted_total_cached_tokens"] == 90

    # Downgrade losslessly restores cached_tokens, total_cached_tokens, and extra.
    down_findings: list[Finding] = []
    restored = atif.downgrade_to_v1(upgraded, on_finding=down_findings.append)
    assert down_findings == []
    assert len(restored) == 1
    assert _json_equal(
        _normalize_v1(restored[0].to_json_dict()),
        _normalize_v1(v1_traj.to_json_dict()),
    )


def test_media_root_fallback_without_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sandboxed ``media_root`` works when ``os.open`` lacks ``dir_fd`` (e.g. Windows)."""
    import subprocess

    import atif.migration as migration_mod

    monkeypatch.setattr(os, "supports_dir_fd", set())

    media_root = tmp_path / "media"
    img_dir = media_root / "images"
    img_dir.mkdir(parents=True)
    # Include CRLF and 0x1A (Windows text-mode EOF) to verify binary reads.
    payload = b"\x89PNG\r\n\x1a\nfake-png-bytes"
    (img_dir / "shot.png").write_bytes(payload)
    (media_root / "not_a_dir").write_bytes(b"file")
    expected_digest = f"urn:sha256:{hashlib.sha256(payload).hexdigest()}"

    v1_ok = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="images/shot.png"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="images/missing.png"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="images"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="not_a_dir/shot.png"),
                    ),
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(
                            media_type="image/jpeg", path="https://example.com/a.jpg"
                        ),
                    ),
                ],
            )
        ]
    )
    doc = atif.upgrade_v1(v1_ok, media_root=media_root)
    assert not has_errors(atif.validate_document(doc))
    parts = doc.trajectories[0].steps[0].content
    assert parts[0].source is not None
    assert parts[0].source.digest == expected_digest
    assert parts[0].source.size_bytes == len(payload)
    for idx in (1, 2, 3, 4):
        src = parts[idx].source
        assert src is not None and src.digest is None and src.size_bytes is None

    # Missing media_root returns None digests cleanly; non-directory media_root raises.
    doc_missing_root = atif.upgrade_v1(v1_ok, media_root=tmp_path / "does-not-exist")
    missing_src = doc_missing_root.trajectories[0].steps[0].content[0].source
    assert missing_src is not None and missing_src.digest is None

    file_root = tmp_path / "not_a_dir_root"
    file_root.write_bytes(b"data")
    with pytest.raises(MigrationError, match="Failed to open media_root"):
        atif.upgrade_v1(v1_ok, media_root=file_root)

    # Size cap enforcement.
    (media_root / "big.png").write_bytes(b"x" * 64)
    monkeypatch.setattr(migration_mod, "MAX_MEDIA_BYTES", 16)
    v1_big = _minimal_v1(
        steps=[
            V1Step(
                step_id=1,
                source="user",
                message=[
                    V1ContentPart(
                        type="image",
                        source=V1ImageSource(media_type="image/png", path="big.png"),
                    )
                ],
            )
        ]
    )
    with pytest.raises(MigrationError, match="exceeds MAX_MEDIA_BYTES"):
        atif.upgrade_v1(v1_big, media_root=media_root)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"SECRET")

    # Symlink rejection (when symlinks can be created in the test environment).
    can_symlink = True
    try:
        (media_root / "escape.png").symlink_to(outside / "secret.png")
        (media_root / "link_dir").symlink_to(outside, target_is_directory=True)
    except OSError:
        can_symlink = False

    if can_symlink:
        for bad_path, pattern in (
            ("escape.png", "Symlink leaf"),
            ("link_dir/secret.png", "Symlink component"),
        ):
            v1_bad = _minimal_v1(
                steps=[
                    V1Step(
                        step_id=1,
                        source="user",
                        message=[
                            V1ContentPart(
                                type="image",
                                source=V1ImageSource(media_type="image/png", path=bad_path),
                            )
                        ],
                    )
                ]
            )
            with pytest.raises(MigrationError, match=pattern):
                atif.upgrade_v1(v1_bad, media_root=media_root)

    # Windows NTFS directory junction rejection.
    if os.name == "nt":
        junc = media_root / "junc_dir"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc), str(outside)],
            check=True,
            capture_output=True,
        )
        v1_junc = _minimal_v1(
            steps=[
                V1Step(
                    step_id=1,
                    source="user",
                    message=[
                        V1ContentPart(
                            type="image",
                            source=V1ImageSource(
                                media_type="image/png", path="junc_dir/secret.png"
                            ),
                        )
                    ],
                )
            ]
        )
        with pytest.raises(MigrationError, match="Symlink component"):
            atif.upgrade_v1(v1_junc, media_root=media_root)

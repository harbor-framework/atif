"""Unit tests for ATIF v2 primitives, paired models, documents, extensions, findings, and blobs."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any, BinaryIO

import pytest
from pydantic import TypeAdapter, ValidationError

import atif.v2 as v2
from atif.blobs import BlobStore, read_blob
from atif.findings import Finding, Severity, filter_findings, has_errors


def test_wire_int_accepts_valid_inputs_and_rejects_malformed_values() -> None:
    adapter = TypeAdapter(v2.WireInt)
    reader_ctx = {"protojson_ints": True}

    assert adapter.validate_python(0) == 0
    assert adapter.validate_python(-42) == -42
    assert adapter.validate_python(3.0) == 3
    assert adapter.validate_python(-1200.0) == -1200
    assert adapter.validate_python(float(2**53 - 1)) == 2**53 - 1
    assert adapter.validate_json(b"1200") == 1200
    assert adapter.validate_json(b"3.0") == 3

    # Decimal strings only accepted under reader context and within signed int64 bounds.
    assert adapter.validate_python("0", context=reader_ctx) == 0
    assert adapter.validate_python("1200", context=reader_ctx) == 1200
    assert adapter.validate_python("-9223372036854775808", context=reader_ctx) == -(2**63)
    assert adapter.validate_python("9223372036854775807", context=reader_ctx) == 2**63 - 1
    assert adapter.validate_json(b'"1200"', context=reader_ctx) == 1200

    # Without reader context, strings fail.
    with pytest.raises(ValidationError):
        adapter.validate_python("1200")
    with pytest.raises(ValidationError):
        adapter.validate_json(b'"1200"')

    bad_values: list[Any] = [
        True,
        False,
        " 1200 ",
        "1_200",
        "+5",
        "007",
        "1200.0",
        "-0",
        "１２００",  # full-width Unicode digits
        "9223372036854775808",  # int64 max + 1
        "-9223372036854775809",  # int64 min - 1
        1.5,
        float(2**53),
        float("inf"),
        float("nan"),
        "1200\n",
    ]
    for bad in bad_values:
        with pytest.raises(ValidationError, match="."):
            adapter.validate_python(bad, context=reader_ctx)


def test_wire_int_list_fast_path_and_fallback() -> None:
    adapter = TypeAdapter(v2.WireIntList)
    reader_ctx = {"protojson_ints": True}

    assert adapter.validate_python([1, 2, 3]) == [1, 2, 3]
    assert adapter.validate_json(b"[10, 20, 30]") == [10, 20, 30]
    assert adapter.validate_python([1, 2.0, 3]) == [1, 2, 3]
    assert adapter.validate_python(["101", 102, 103.0], context=reader_ctx) == [101, 102, 103]
    assert adapter.validate_json(b'["101", "102"]', context=reader_ctx) == [101, 102]

    with pytest.raises(ValidationError):
        adapter.validate_python([True, 1], context=reader_ctx)
    with pytest.raises(ValidationError):
        adapter.validate_python(["101"])
    with pytest.raises(ValidationError):
        adapter.validate_python(["007"], context=reader_ctx)
    with pytest.raises(ValidationError):
        adapter.validate_python("not-a-list", context=reader_ctx)


def test_timestamp_validation_ordering_and_duration() -> None:
    adapter = TypeAdapter(v2.Timestamp)

    assert adapter.validate_python("2026-10-30T12:00:04.500Z") == "2026-10-30T12:00:04.500Z"
    assert (
        adapter.validate_python("2026-10-30T12:00:04.123456789Z")
        == "2026-10-30T12:00:04.123456789Z"
    )
    assert adapter.validate_python("2026-10-30T17:30:04+05:30") == "2026-10-30T17:30:04+05:30"
    # RFC 3339 §5.6 lowercase 't' / 'z' delimiters and UTC leap second 23:59:60.
    assert adapter.validate_python("2026-10-30t12:00:04.500z") == "2026-10-30t12:00:04.500z"
    assert v2.ts_key("2026-10-30t12:00:04.500z") == v2.ts_key("2026-10-30T12:00:04.500Z")
    assert adapter.validate_python("2016-12-31T23:59:60Z") == "2016-12-31T23:59:60Z"
    assert adapter.validate_python("2016-12-31T18:59:60-05:00") == "2016-12-31T18:59:60-05:00"
    assert (
        v2.ts_key("2016-12-31T23:59:59.999999999Z")
        < v2.ts_key("2016-12-31T23:59:60Z")
        < v2.ts_key("2016-12-31T23:59:60.500Z")
    )
    assert v2.duration_ms("2016-12-31T23:59:59Z", "2016-12-31T23:59:60Z") == 1000.0

    # Mixed precision ordering selects the original string unchanged.
    a = "2026-10-30T12:00:04Z"
    b = "2026-10-30T12:00:04.500Z"
    assert max(a, b, key=v2.ts_key) == b
    assert min(a, b, key=v2.ts_key) == a

    # Same instant across timezone offsets produces identical nanosecond keys.
    assert v2.ts_key("2026-10-30T12:00:00Z") == v2.ts_key("2026-10-30T17:30:00+05:30")

    # Pre-1970 negative nanosecond key ordering.
    assert v2.ts_key("1969-12-31T23:59:59Z") == -1_000_000_000
    assert v2.ts_key("1969-12-31T23:59:59.500Z") == -500_000_000

    # Exact float durations (no timedelta.total_seconds() * 1000 rounding artifact).
    assert v2.duration_ms("2026-10-30T12:00:00Z", "2026-10-30T12:00:00.004100Z") == 4.1
    assert v2.duration_ms("2026-10-30T12:00:00Z", "2026-10-30T12:00:04.100Z") == 4100.0
    assert v2.duration_ms("2026-10-30T12:00:01Z", "2026-10-30T12:00:06Z") == 5000.0

    bad_timestamps: list[Any] = [
        "20261030T120004Z",
        "2026-10-30 12:00:04Z",
        "2026-10-30T12:00:04",  # naive
        "2026-10-30T12:00:04Z\n",  # trailing newline
        "2026-02-30T12:00:00Z",  # invalid calendar date
        "2016-12-31T12:00:60Z",  # leap second outside UTC 23:59
        "2026-10-30T12:00:04.1234567890Z",  # > 9 fractional digits
        "２０２６-10-30T12:00:04Z",  # full-width digits
        datetime(2026, 10, 30, 12, 0, 4, tzinfo=UTC),
    ]
    for bad in bad_timestamps:
        with pytest.raises((ValidationError, ValueError)):
            adapter.validate_python(bad)


def test_allow_inf_nan_false_and_serialization_rules() -> None:
    with pytest.raises(ValidationError):
        v2.StepMetrics(cost_usd=float("nan"))
    with pytest.raises(ValidationError):
        v2.StepMetrics(logprobs=[float("-inf")])

    # Post-construction mutation is also caught across every list element (#9).
    metrics = v2.StepMetrics(cost_usd=0.1, logprobs=[0.0, -0.5])
    metrics.cost_usd = float("inf")
    with pytest.raises(ValueError, match="Non-finite float"):
        metrics.to_json_bytes()

    metrics_lp = v2.StepMetrics(logprobs=[0.0])
    metrics_lp.logprobs.append(float("-inf"))
    with pytest.raises(ValueError, match="Non-finite float"):
        metrics_lp.to_json_bytes()

    # Lone UTF-16 surrogates raise ValueError cleanly (never PydanticSerializationError).
    bad_part = v2.ContentPart(type="text", text="bad\ud800")
    with pytest.raises(ValueError, match="surrogate"):
        bad_part.to_json_bytes()
    bad_tags = v2.SessionPatch(tags=["ok", "bad\udc00"])
    with pytest.raises(ValueError, match="surrogate"):
        bad_tags.to_json_bytes()
    bad_ext = v2.ExtensionPayload(namespace="com.example.x", data={"k\ud800": "v"})
    with pytest.raises(ValueError, match="surrogate"):
        bad_ext.to_json_bytes()

    # Explicit [] clear patches are preserved via model_fields_set while unset defaults omit (#4).
    clear_patch = v2.TrajectoryPatch.model_validate_json(b'{"tags":[],"agent":{"tools":[]}}')
    assert json.loads(clear_patch.to_json_bytes()) == {"agent": {"tools": []}, "tags": []}
    unset_patch = v2.TrajectoryPatch(status="running")
    assert json.loads(unset_patch.to_json_bytes()) == {"status": "running"}
    # Mutating an unset default list to non-empty still serializes it.
    unset_patch.tags.append("added")
    assert json.loads(unset_patch.to_json_bytes()) == {"status": "running", "tags": ["added"]}

    # Lenient Reader mode normalizes explicit null on default-list fields to omitted (#4).
    reader_patch = v2.TrajectoryPatch.model_validate_json(
        b'{"title":null,"tags":null}', context={"protojson_ints": True}
    )
    assert reader_patch.title is None
    assert reader_patch.tags == []
    assert "tags" not in reader_patch.model_fields_set
    assert json.loads(reader_patch.to_json_bytes()) == {}
    with pytest.raises(ValidationError):
        v2.TrajectoryPatch.model_validate_json(b'{"tags":null}')

    # Empty optional lists omitted, while explicit ancestor_trajectory_ids=[] and
    # nulls inside free-form dicts are preserved.
    root_traj = v2.Trajectory(
        agent=v2.AgentMetadata(name="demo"),
        ancestor_trajectory_ids=[],
        extensions={"com.example.meta": {"nullable": None, "ok": True}},
    )
    dumped = json.loads(root_traj.to_json_bytes())
    assert dumped["ancestor_trajectory_ids"] == []
    assert "child_trajectory_ids" not in dumped
    assert "tags" not in dumped
    assert "environments" not in dumped
    assert dumped["extensions"]["com.example.meta"] == {"nullable": None, "ok": True}

    absent_traj = v2.Trajectory(agent=v2.AgentMetadata(name="demo"))
    assert "ancestor_trajectory_ids" not in json.loads(absent_traj.to_json_bytes())

    # CanonicalMultiAction preserves explicit empty actions=[].
    multi = v2.CanonicalMultiAction(actions=[])
    assert json.loads(multi.to_json_bytes()) == {"actions": []}

    # Convenience text getters concatenate only text parts.
    action = v2.Action(
        action_id="a1",
        name="Bash",
        arguments={"flag": None},
        output=[
            v2.ContentPart(type="text", text="hello "),
            v2.ContentPart(type="data", data={"k": None}),
            v2.ContentPart(type="text", text="world"),
        ],
    )
    assert action.output_text == "hello world"
    assert json.loads(action.to_json_bytes())["arguments"] == {"flag": None}

    step = v2.Step(
        step_id=1,
        source="agent",
        content=[
            v2.ContentPart(type="reasoning", reasoning=v2.ReasoningContent(text="think")),
            v2.ContentPart(type="text", text="part1"),
            v2.ContentPart(type="action", action_id="a1"),
            v2.ContentPart(type="text", text="part2"),
        ],
        actions=[action],
    )
    assert step.message_text == "part1part2"


def test_v2_trajectory_rejects_v1_shaped_dicts() -> None:
    with pytest.raises(ValidationError, match=r"atif\.v1\.Trajectory.*atif\.load"):
        v2.Trajectory.model_validate(
            {
                "schema_version": "ATIF-v1.8",
                "agent": {"name": "a", "version": "1"},
                "steps": [],
            }
        )

    with pytest.raises(ValidationError, match=r"atif\.v1\.Trajectory.*atif\.load"):
        v2.Trajectory.model_validate({"agent": {"name": "a"}, "steps": [{"step_id": 1}]})


def test_trajectories_document_helpers_delta_resolution_and_antialiasing() -> None:
    root = v2.TrajectoryWithSteps(
        trajectory_id="root",
        trajectory=v2.Trajectory(agent=v2.AgentMetadata(name="a")),
        steps=[
            v2.Step(
                step_id=1,
                source="user",
                content=[v2.ContentPart(type="text", text="hi")],
                actions=[
                    v2.Action(
                        action_id="c1",
                        name="Read",
                        arguments={"nested": {"path": "/tmp/a"}},
                    )
                ],
                **{"future_step_field": {"v": 1}},  # type: ignore[arg-type]
            ),
            v2.Step(step_id=2, source="agent", content=[v2.ContentPart(type="text", text="s2")]),
            v2.Step(step_id=3, source="agent", content=[v2.ContentPart(type="text", text="s3")]),
        ],
    )
    child = v2.TrajectoryWithSteps(
        trajectory_id="child",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="a"),
            parent_trajectory_id="root",
            parent_reason="retry",
            parent_step_id=2,
            parent_steps_excluded=True,
            first_step_id=3,
        ),
        steps=[
            v2.Step(step_id=3, source="agent", content=[v2.ContentPart(type="text", text="c3")]),
        ],
    )
    grandchild_empty = v2.TrajectoryWithSteps(
        trajectory_id="grandchild",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="a"),
            parent_trajectory_id="child",
            parent_reason="rewind",
            parent_step_id=2,
            parent_steps_excluded=True,
            step_count=0,
        ),
        steps=[],
    )
    doc = v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(document_type="trajectories"),
        trajectories=[root, child, grandchild_empty],
    )

    assert doc.get_trajectory("child") is child
    assert doc.get_trajectory("missing") is None
    assert [t.trajectory_id for t in doc.root_trajectories()] == ["root"]
    assert [t.trajectory_id for t in doc.children_of("root")] == ["child"]

    resolved = doc.resolve_delta_steps("child")
    assert [s.step_id for s in resolved] == [1, 2, 3]
    assert resolved[2].message_text == "c3"
    assert resolved[0].model_extra == {"future_step_field": {"v": 1}}

    # Anti-aliasing: mutating resolved nested dict must not affect root.
    assert resolved[0].actions[0].arguments is not None
    resolved[0].actions[0].arguments["nested"]["path"] = "/mutated"
    assert root.steps[0].actions[0].arguments == {"nested": {"path": "/tmp/a"}}

    # Multi-hop empty Delta branch resolves prefix 1..parent_step_id.
    gc_resolved = doc.resolve_delta_steps("grandchild")
    assert [s.step_id for s in gc_resolved] == [1, 2]

    # Iterative depth guard (#16) and preservation of model_fields_set + null-valued extras.
    with pytest.raises(ValueError, match="max_depth"):
        doc.resolve_delta_steps("grandchild", max_depth=2)
    with pytest.raises(ValueError, match="max_depth"):
        doc.resolve_delta_steps("root", max_depth=0)

    explicit_step = v2.Step.model_validate(
        {"step_id": 1, "source": "user", "content": [], "null_extra": None}
    )
    explicit_doc = v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(document_type="trajectories"),
        trajectories=[
            v2.TrajectoryWithSteps(
                trajectory_id="e",
                trajectory=v2.Trajectory(agent=v2.AgentMetadata(name="a")),
                steps=[explicit_step],
            )
        ],
    )
    copied = explicit_doc.resolve_delta_steps("e")[0]
    assert "content" in copied.model_fields_set
    assert copied.model_extra == {"null_extra": None}
    assert json.loads(copied.to_json_bytes())["content"] == []

    with pytest.raises(KeyError):
        doc.resolve_delta_steps("does-not-exist")

    # Missing Delta parent raises KeyError.
    orphan = v2.TrajectoryWithSteps(
        trajectory_id="orphan",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="a"),
            parent_trajectory_id="ghost",
            parent_steps_excluded=True,
        ),
    )
    orphan_doc = v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(document_type="trajectories"),
        trajectories=[orphan],
    )
    with pytest.raises(KeyError):
        orphan_doc.resolve_delta_steps("orphan")

    # Cycle guard raises ValueError.
    cyc_a = v2.TrajectoryWithSteps(
        trajectory_id="a",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="x"),
            parent_trajectory_id="b",
            parent_steps_excluded=True,
        ),
    )
    cyc_b = v2.TrajectoryWithSteps(
        trajectory_id="b",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="x"),
            parent_trajectory_id="a",
            parent_steps_excluded=True,
        ),
    )
    cyc_doc = v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(document_type="trajectories"),
        trajectories=[cyc_a, cyc_b],
    )
    with pytest.raises(ValueError, match="Cycle detected"):
        cyc_doc.resolve_delta_steps("a")

    # Delta step-gap guard: parent [1, 2] + Delta child first_step_id=5 raises ValueError,
    # while valid late-tool fork parent [1, 2], parent_step_id=1, first_step_id=3 succeeds.
    gap_parent = v2.TrajectoryWithSteps(
        trajectory_id="p",
        trajectory=v2.Trajectory(agent=v2.AgentMetadata(name="x"), step_count=2, first_step_id=1),
        steps=[
            v2.Step(step_id=1, source="user"),
            v2.Step(step_id=2, source="agent"),
        ],
    )
    gap_child = v2.TrajectoryWithSteps(
        trajectory_id="gap",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="x"),
            parent_trajectory_id="p",
            parent_step_id=1,
            parent_steps_excluded=True,
            first_step_id=5,
            step_count=1,
        ),
        steps=[v2.Step(step_id=5, source="agent")],
    )
    late_tool_child = v2.TrajectoryWithSteps(
        trajectory_id="late-tool",
        trajectory=v2.Trajectory(
            agent=v2.AgentMetadata(name="x"),
            parent_trajectory_id="p",
            parent_step_id=1,
            parent_steps_excluded=True,
            first_step_id=3,
            step_count=1,
        ),
        steps=[v2.Step(step_id=3, source="agent")],
    )
    gap_doc = v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(document_type="trajectories"),
        trajectories=[gap_parent, gap_child, late_tool_child],
    )
    with pytest.raises(ValueError, match=r"missing step_id\(s\) \[3, 4\]"):
        gap_doc.resolve_delta_steps("gap")
    assert [s.step_id for s in gap_doc.resolve_delta_steps("late-tool")] == [1, 2, 3]


def test_harbor_v1_compat_extension_is_lazy_and_preserves_extra() -> None:
    traj = v2.Trajectory(
        agent=v2.AgentMetadata(name="demo"),
        extensions={v2.V1_EXTENSION_NAMESPACE: {"llm_call_count": "not-an-int"}},
    )
    # Out-of-spec extension does not block parsing Trajectory; validated lazily on access.
    with pytest.raises(ValidationError):
        v2.get_v1_compat(traj)

    clean = v2.Trajectory(agent=v2.AgentMetadata(name="demo"))
    assert v2.get_v1_compat(clean) is None

    ext = v2.HarborV1CompatExtension.model_validate(
        {
            "schema_version": "ATIF-v1.8",
            "message_was_string": True,
            "llm_call_count": 2,
            "extra": {"k": "v"},
            "original_tool_call_id": "call_raw",
        }
    )
    v2.set_v1_compat(clean, ext)
    loaded = v2.get_v1_compat(clean)
    assert loaded is not None
    assert loaded.schema_version == "ATIF-v1.8"
    assert loaded.message_was_string is True
    assert loaded.llm_call_count == 2
    assert loaded.model_extra == {"original_tool_call_id": "call_raw"}


def test_aliases_findings_and_blob_store_protocol() -> None:
    assert v2.SandboxMetadata is v2.SandboxConfig
    assert v2.VcsMetadata is v2.VcsInfo
    assert v2.ManifestSessionRecord is v2.SessionRecord
    assert hasattr(v2, "StepSource")
    assert hasattr(v2, "ContentPartType")
    assert v2.is_sha256_urn("urn:sha256:" + "a" * 64)
    assert not v2.is_sha256_urn("urn:sha256:" + "a" * 64 + "\n")
    assert not v2.is_sha256_urn("urn:sha256:" + "A" * 64)

    # Findings & Severity (case-normalized, fail-closed on unknown severities #12)
    assert Severity.INFO.rank() < Severity.WARNING.rank() < Severity.ERROR.rank()
    assert Severity.WARNING.at_least(Severity.INFO)
    assert Severity.WARNING.at_least("info")
    assert not Severity.INFO.at_least(Severity.WARNING)
    assert not Severity.INFO.at_least("error")
    with pytest.raises(ValueError, match="Unknown severity"):
        Severity.INFO.at_least("UNRECOGNIZED")
    with pytest.raises(ValueError, match="Unknown severity"):
        filter_findings([], "bogus")

    f_info = Finding(rule_id="reader-stripped-bom", severity=Severity.INFO, message="bom", line=1)
    f_warn = Finding(
        rule_id="reader-truncated-tail",
        severity=Severity.WARNING,
        message="tail",
        line=4,
        trajectory_id="t1",
        step_id=2,
        action_id="a1",
        field_path="step.content",
    )
    f_err = Finding(rule_id="invalid-document-framing", severity=Severity.ERROR, message="bad")
    assert f_info.to_dict() == {
        "rule_id": "reader-stripped-bom",
        "severity": "INFO",
        "message": "bom",
        "line": 1,
    }
    assert f_warn.to_dict()["field_path"] == "step.content"
    assert filter_findings([f_info, f_warn, f_err], Severity.WARNING) == [f_warn, f_err]
    assert filter_findings([f_info, f_warn, f_err], "warning") == [f_warn, f_err]
    assert not has_errors([f_info, f_warn])
    assert has_errors([f_info, f_err])

    # BlobStore protocol & read_blob helper
    closed_flag = False

    class _TrackingBytesIO(io.BytesIO):
        def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True
            super().close()

    class _StubStore:
        def __init__(self) -> None:
            self._items: dict[str, bytes] = {}

        def put(
            self, data: bytes | BinaryIO, media_type: str, *, filename: str | None = None
        ) -> v2.BlobReference:
            payload = data if isinstance(data, bytes) else data.read()
            uri = f"mem://{len(self._items)}"
            self._items[uri] = payload
            return v2.BlobReference(
                uri=uri, media_type=media_type, size_bytes=len(payload), filename=filename
            )

        def open(self, ref: v2.BlobReference) -> BinaryIO:
            assert ref.uri is not None
            return _TrackingBytesIO(self._items[ref.uri])

    store = _StubStore()
    assert isinstance(store, BlobStore)
    ref = store.put(b"hello blob", "text/plain", filename="note.txt")
    assert read_blob(store, ref) == b"hello blob"
    assert closed_flag is True


def test_direct_submodule_import_resolves_forward_refs() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from atif.v2.canonical_actions import CanonicalSubagent, CanonicalAction; "
                "sub = CanonicalSubagent.model_validate({'usage': {'total_steps': 2}}); "
                "act = CanonicalAction.model_validate({'subagent': {'agent_name': 'sub'}}); "
                "assert sub.usage is not None and sub.usage.total_steps == 2; "
                "assert act.subagent is not None and act.subagent.agent_name == 'sub'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_ts_key_extreme_year_leap_second_raises_value_error_not_overflow() -> None:
    from atif.hydration import _safe_ts_key

    # Local 23:59:60-01:00 is 00:59:60 UTC of the next day: not a valid leap second, and the
    # UTC conversion would overflow past year 9999.
    with pytest.raises(ValueError, match="leap second"):
        v2.ts_key("9999-12-31T23:59:60-01:00")
    assert _safe_ts_key("9999-12-31T23:59:60-01:00") is None

    # 00:59:60+01:00 is UTC 23:59:60 of the previous day, which would underflow year 1 if
    # converted; it is a valid leap second and equals the next second.
    assert v2.ts_key("0001-01-01T00:59:60+01:00") == v2.ts_key("0001-01-01T00:00:00Z")

    # 00:00:60+01:00 is UTC 23:00:00 (not 23:59), so it is rejected.
    with pytest.raises(ValueError, match="leap second"):
        v2.ts_key("0001-01-01T00:00:60+01:00")

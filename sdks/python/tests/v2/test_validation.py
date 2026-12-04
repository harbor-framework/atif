"""Python-specific tests for ``atif.validation`` and differential Draft 2020-12 mutation checks."""

from __future__ import annotations

import copy
import gzip
import io
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from referencing import Registry, Resource

import atif
from atif.errors import AtifDecodeError, LimitExceededError, UnsupportedFormatError
from atif.findings import Finding, Severity, has_errors
from atif.v1.agent import Agent as V1Agent
from atif.v1.observation import Observation as V1Observation
from atif.v1.observation_result import ObservationResult as V1ObservationResult
from atif.v1.step import Step as V1Step
from atif.v1.subagent_trajectory_ref import SubagentTrajectoryRef as V1SubagentRef
from atif.v1.trajectory import Trajectory as V1Trajectory
from atif.v2 import (
    Action,
    AgentMetadata,
    AtifEventsDocument,
    AtifTrajectoriesDocument,
    CanonicalAction,
    CanonicalMultiAction,
    CanonicalShellCommand,
    ContentPart,
    ContentPartEvent,
    DocumentMeta,
    EventRecord,
    Step,
    StepEvent,
    StepMetrics,
    Trajectory,
    TrajectoryEvent,
    TrajectoryWithSteps,
)
from atif.v2.primitives import ts_key
from atif.v2.records import AtifRecord
from atif.validation import (
    _MAX_CANONICAL_DEPTH,
    Rule,
    ValidationContext,
    Validator,
    _format_pydantic_loc,
    default_rules,
    validate,
    validate_bytes,
    validate_document,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMA_DIR = REPO_ROOT / "spec" / "v2.0" / "schema"
EXAMPLES_DIR = REPO_ROOT / "spec" / "v2.0" / "examples"
CONFORMANCE_DIR = REPO_ROOT / "conformance"


def _build_draft202012_validator() -> Any:
    registry = Registry()
    record_schema: dict[str, Any] | None = None
    for name in (
        "common-defs.schema.json",
        "canonical-actions.schema.json",
        "atif-record.schema.json",
    ):
        schema_obj = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
        registry = registry.with_resource(schema_obj["$id"], Resource.from_contents(schema_obj))
        if name == "atif-record.schema.json":
            record_schema = schema_obj
    assert record_schema is not None

    checker = jsonschema.FormatChecker()

    @checker.checks("date-time", ValueError)
    def _check_rfc3339(value: object) -> bool:
        if not isinstance(value, str):
            return True
        ts_key(value)
        return True

    return jsonschema.Draft202012Validator(
        record_schema,
        registry=registry,
        format_checker=checker,
    )


def _dump_ndjson(records: list[dict[str, Any]]) -> bytes:
    return ("\n".join(json.dumps(r) for r in records) + "\n").encode("utf-8")


@pytest.mark.skipif(
    not (SCHEMA_DIR.is_dir() and CONFORMANCE_DIR.is_dir() and EXAMPLES_DIR.is_dir()),
    reason="spec/ or conformance/ absent outside repository checkout",
)
def test_differential_mutations_match_jsonschema_draft_2020_12() -> None:
    """Targeted schema mutations agree verdict-for-verdict with jsonschema Draft 2020-12."""
    schema_validator = _build_draft202012_validator()

    fixture_paths = [
        *sorted((CONFORMANCE_DIR / "v2" / "events" / "valid").glob("*/input.atif-e.jsonl")),
        *sorted((CONFORMANCE_DIR / "v2" / "trajectories" / "valid").glob("*/input.atif.jsonl")),
        *sorted(EXAMPLES_DIR.glob("*.jsonl")),
    ]
    assert len(fixture_paths) >= 15

    total_mutations = 0
    for path in fixture_paths:
        base_records = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # Skip forward-compatibility ATIF-v2.<n> (n > 0) fixtures against pinned v2.0 schemas.
        if base_records and base_records[0].get("meta", {}).get("schema_version") != "ATIF-v2.0":
            continue
        # Baseline must be valid in both.
        assert all(schema_validator.is_valid(r) for r in base_records), path.name
        assert not has_errors(validate_bytes(_dump_ndjson(base_records))), path.name

        for idx, rec in enumerate(base_records):
            mutations: list[tuple[str, dict[str, Any]]] = []

            # 1. Drop each top-level key (e.g. 'type', 'meta', 'event', 'trajectory_id', ...).
            for key in rec:
                if key == "session_id" and rec.get("type") in ("trajectory", "step", "extension"):
                    # Optional cross-line session_id omission can trip invalid-envelope-id on
                    # StepRecord, skip.
                    continue
                mut = copy.deepcopy(rec)
                del mut[key]
                mutations.append((f"drop:{key}", mut))

            # 2. Unknown key at top level and inside primary payload dict.
            mut_unk = copy.deepcopy(rec)
            mut_unk["__unknown_top__"] = 1
            mutations.append(("unknown:top", mut_unk))

            rec_type = rec["type"]
            if rec_type in rec and isinstance(rec[rec_type], dict):
                payload = rec[rec_type]
                mut_inner_unk = copy.deepcopy(rec)
                mut_inner_unk[rec_type]["__unknown_inner__"] = "x"
                mutations.append((f"unknown:{rec_type}", mut_inner_unk))

                # 3. Drop each key on the primary payload object.
                for pkey in payload:
                    # Skip optional fields whose removal affects only cross-line rules, not schema.
                    if pkey in (
                        "first_step_id",
                        "step_count",
                        "parent_steps_excluded",
                        "parent_trajectory_id",
                        "response_id",
                        "actions",
                    ) or (pkey == "branch" and "step" in payload):
                        continue
                    mut_drop = copy.deepcopy(rec)
                    del mut_drop[rec_type][pkey]
                    mutations.append((f"drop:{rec_type}.{pkey}", mut_drop))

                # 4. Explicit null on each typed field of primary payload.
                for pkey in payload:
                    mut_null = copy.deepcopy(rec)
                    mut_null[rec_type][pkey] = None
                    mutations.append((f"null:{rec_type}.{pkey}", mut_null))

                # 5. Opaque dict null value (must stay VALID in both!).
                mut_ext_null = copy.deepcopy(rec)
                exts = mut_ext_null[rec_type].setdefault("extensions", {})
                exts["com.example.diff"] = {"nullable": None, "nested": [None, 1]}
                mutations.append((f"opaque_null:{rec_type}.extensions", mut_ext_null))

                # 6. Empty extension namespace key (must be INVALID in both!).
                mut_empty_ns = copy.deepcopy(rec)
                mut_empty_ns[rec_type].setdefault("extensions", {})[""] = {}
                mutations.append((f"empty_ext_ns:{rec_type}", mut_empty_ns))

            # 7. Type-specific mutations on integers, timestamps, URNs, enums, and ContentParts.
            if rec_type == "event":
                ev = rec["event"]
                # Universally invalid RFC 3339 timestamp
                mut_ts = copy.deepcopy(rec)
                mut_ts["event"]["timestamp"] = "not-a-timestamp"
                mutations.append(("bad_ts:event.timestamp", mut_ts))

                # Empty identifier
                mut_eid = copy.deepcopy(rec)
                mut_eid["event"]["event_id"] = ""
                mutations.append(("empty:event.event_id", mut_eid))

                # Quoted int, integral float (preserving monotonic seq), and bool on event.seq
                orig_seq = ev.get("seq")
                float_seq = float(orig_seq) if isinstance(orig_seq, int) else 1.0
                for label, val in (
                    ("quoted_int", "1200"),
                    ("float_int", float_seq),
                    ("bool_int", True),
                ):
                    mut_seq = copy.deepcopy(rec)
                    mut_seq["event"]["seq"] = val
                    mutations.append((f"{label}:event.seq", mut_seq))

                if "action" in ev:
                    # Opaque null inside Action.arguments (must stay VALID!)
                    mut_arg_null = copy.deepcopy(rec)
                    mut_arg_null["event"]["action"]["arguments"] = {"k": None}
                    mutations.append(("opaque_null:action.arguments", mut_arg_null))

                    # Invalid closed Action.executor enum
                    mut_exec = copy.deepcopy(rec)
                    mut_exec["event"]["action"]["executor"] = "remote-worker"
                    mutations.append(("bad_enum:action.executor", mut_exec))

                if "step" in ev and ev["step"].get("metrics"):
                    for mlabel, mval in (
                        ("neg_tokens", -1),
                        ("quoted_tokens", "10"),
                        ("float_tokens", 10.0),
                        ("bool_tokens", True),
                    ):
                        mut_m = copy.deepcopy(rec)
                        mut_m["event"]["step"]["metrics"]["output_tokens"] = mval
                        # Keep token inclusivity satisfied for float_tokens=10.0 if reasoning set.
                        if mlabel == "float_tokens":
                            mut_m["event"]["step"]["metrics"].pop("reasoning_tokens", None)
                        mutations.append((f"{mlabel}:event.step.metrics.output_tokens", mut_m))

            elif rec_type == "step":
                # Wrong ContentPart.type
                if rec["step"].get("content"):
                    first_part = rec["step"]["content"][0]
                    wrong_type = "reasoning" if first_part.get("type") == "text" else "text"
                    mut_cp = copy.deepcopy(rec)
                    mut_cp["step"]["content"][0]["type"] = wrong_type
                    mutations.append(("wrong_content_type", mut_cp))

                    mut_cp_bad = copy.deepcopy(rec)
                    mut_cp_bad["step"]["content"][0]["type"] = "bogus_part"
                    mutations.append(("bad_content_enum", mut_cp_bad))

                # Quoted step_id, bool step_id, float step_id (same numeric value)
                orig_sid = rec["step"]["step_id"]
                for label, val in (
                    ("quoted_int", str(orig_sid)),
                    ("float_int", float(orig_sid)),
                    ("bool_int", True),
                ):
                    mut_sid = copy.deepcopy(rec)
                    mut_sid["step"]["step_id"] = val
                    mutations.append((f"{label}:step.step_id", mut_sid))

                # Malformed Sha256Urn on MediaSource
                mut_urn = copy.deepcopy(rec)
                mut_urn["step"].setdefault("content", []).append(
                    {
                        "type": "image",
                        "source": {"media_type": "image/png", "digest": "urn:sha256:INVALID"},
                    }
                )
                mutations.append(("bad_sha256_urn", mut_urn))

            for mut_name, mut_rec in mutations:
                mutated_doc = list(base_records)
                mutated_doc[idx] = mut_rec
                expected_invalid = not schema_validator.is_valid(mut_rec)
                findings = validate_bytes(_dump_ndjson(mutated_doc))
                actual_invalid = has_errors(findings)
                assert actual_invalid is expected_invalid, (
                    f"{path.name} line {idx + 1} [{mut_name}]: "
                    f"jsonschema invalid={expected_invalid}, sdk invalid={actual_invalid}; "
                    f"findings={findings}"
                )
                total_mutations += 1

    assert total_mutations >= 400


def test_collect_all_and_deterministic_document_position_order() -> None:
    """Validator collects findings across all lines without stopping on line 1."""
    lines = [
        '{"type":"meta","meta":{"schema_version":"ATIF-v1.8","document_type":"events"}}',
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","action":{"action_id":"a1","name":"Bash","executor":"invalid-plane"}}}',
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e2","timestamp":"2026-10-30T10:00:02Z","step":{"source":"user","content":[{"text":"ok"}]}}}',
        "{not valid json",
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e3","timestamp":"2026-10-30T10:00:03Z","step":{"source":"agent","content":[{"text":"ok"}]}}}',
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e4","timestamp":"2026-10-30T10:00:04Z","action":{"action_id":"a2","name":"Read","canonical":{"file_read":{"path":"x.py","digest":"urn:sha256:bad"}}}}}',
    ]
    findings = validate_bytes("\n".join(lines) + "\n")
    assert [(f.line, f.rule_id) for f in findings] == [
        (1, "invalid-schema-version"),
        (2, "unknown-enum-value"),
        (4, "invalid-json"),
        (6, "invalid-sha256-urn"),
    ]
    assert findings[0].field_path == "meta.schema_version"
    assert findings[1].field_path == "event.action.executor"
    assert findings[3].field_path == "event.action.canonical.file_read.digest"


def test_format_pydantic_loc_strips_union_tag_prefix() -> None:
    """Union discriminator tags are stripped when formatting Pydantic error locations."""
    assert _format_pydantic_loc(("step", "step", "step_id")) == "step.step_id"
    assert _format_pydantic_loc(("meta", "meta", "schema_version")) == "meta.schema_version"
    assert (
        _format_pydantic_loc(("event", "event", "step", "content", 0, "text"))
        == "event.step.content[0].text"
    )
    assert _format_pydantic_loc(("unknown", "extra_field")) == "extra_field"


def test_newer_minor_version_unknown_fields_are_info_not_error() -> None:
    """On ATIF-v2.1, unknown-field and invalid-record-type findings are INFO, not ERROR."""
    payload = "\n".join(
        [
            '{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"events","future_meta":true}}',
            '{"type":"future_checkpoint","checkpoint_id":"cp-1"}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","future_ev":1,"step":{"source":"user","content":[{"text":"hi"}]}}}',
        ]
    )
    findings = validate_bytes(payload)
    assert not has_errors(findings)
    assert [(f.line, f.rule_id, f.severity) for f in findings] == [
        (1, "unknown-field", Severity.INFO),
        (2, "invalid-record-type", Severity.INFO),
        (3, "unknown-field", Severity.INFO),
    ]

    # Known record type disallowed for document_type remains ERROR even on ATIF-v2.1.
    bad_mode = "\n".join(
        [
            '{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"events"}}',
            '{"type":"step","trajectory_id":"t1","step":{"step_id":1,"source":"user"}}',
        ]
    )
    bad_findings = validate_bytes(bad_mode)
    assert has_errors(bad_findings)
    assert any(
        f.rule_id == "invalid-record-type" and f.severity == Severity.ERROR for f in bad_findings
    )

    # New payload, ContentPart, CanonicalAction variant, and extensible enum are INFO on ATIF-v2.1.
    v21_ext = "\n".join(
        [
            '{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"events"}}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","checkpoint":{"id":"cp-1"}}}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e2","timestamp":"2026-10-30T10:00:02Z","step":{"source":"agent","content":[{"type":"model3d","mesh":{"uri":"m.glb"}}]}}}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e3","timestamp":"2026-10-30T10:00:03Z","action":{"action_id":"a1","name":"Click","executor":"sandbox","canonical":{"type":"browser_click","browser_click":{"selector":"#ok"}}}}}',
        ]
    )
    ext_findings = validate_bytes(v21_ext)
    assert not has_errors(ext_findings)
    assert all(f.severity == Severity.INFO for f in ext_findings)
    assert {
        "unknown-field",
        "schema-violation",
        "unknown-enum-value",
        "invalid-content-part",
        "invalid-canonical-action",
    } <= {f.rule_id for f in ext_findings}

    # Genuinely empty objects (no unknown keys), multiple known payloads, wrong JSON type for an
    # enum, and invalid meta.document_type remain ERROR even on ATIF-v2.1.
    v21_still_invalid = "\n".join(
        [
            '{"type":"meta","meta":{"schema_version":"ATIF-v2.1","document_type":"trajs"}}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z"}}',
            '{"type":"event","trajectory_id":"t1","event":{"event_id":"e2","timestamp":"2026-10-30T10:00:02Z","step":{"source":"agent","content":[{"type":"text"}]},"action":{"action_id":"a1","executor":123,"canonical":{}}}}',
        ]
    )
    still_err = [f for f in validate_bytes(v21_still_invalid) if f.severity == Severity.ERROR]
    assert {
        "unknown-enum-value",
        "schema-violation",
        "invalid-content-part",
        "invalid-canonical-action",
    } <= {f.rule_id for f in still_err}


def test_r5_r7_coalesced_action_upsert_vs_distinct_step_duplicates() -> None:
    """B2: Events mode allows R5/R7 action upserts in the same step, rejects cross-step dupes."""
    # R7 implicit coalescing without response_id when stop_reason is unset -> valid.
    r7_no_resp = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "actions": [{"action_id": "c1", "name": "Bash"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "c1", "arguments": {"command": "ls"}}],
                        "stop_reason": "tools",
                    },
                },
            },
        ]
    )
    assert validate_bytes(r7_no_resp) == []

    # R5 out-of-order match on earlier response_id -> valid.
    r5_out_of_order = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "response_id": "r1",
                    "step": {"source": "agent", "actions": [{"action_id": "c1", "name": "Bash"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "user", "content": [{"text": "interrupt"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "timestamp": "2026-10-30T10:00:03Z",
                    "response_id": "r1",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "c1", "arguments": {"command": "pwd"}}],
                    },
                },
            },
        ]
    )
    assert validate_bytes(r5_out_of_order) == []

    # R8: stop_reason closes step when response_id is omitted -> duplicate-action-id.
    r8_closed = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "c1", "name": "Bash"}],
                        "stop_reason": "tools",
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "agent", "actions": [{"action_id": "c1", "name": "Bash"}]},
                },
            },
        ]
    )
    assert [f.rule_id for f in validate_bytes(r8_closed)] == ["duplicate-action-id"]

    # R10: intervening R2 action update transitions to OBSERVED -> duplicate-action-id.
    r10_observed = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "actions": [{"action_id": "c1", "name": "Bash"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "action": {"action_id": "c1", "output": [{"text": "done"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "timestamp": "2026-10-30T10:00:03Z",
                    "step": {"source": "agent", "actions": [{"action_id": "c1", "name": "Bash"}]},
                },
            },
        ]
    )
    assert [f.rule_id for f in validate_bytes(r10_observed)] == ["duplicate-action-id"]

    # Duplicate action_id within the same event.step.actions[] list -> duplicate-action-id.
    same_event_dup = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "actions": [
                            {"action_id": "c1", "name": "Bash"},
                            {"action_id": "c1", "name": "Bash"},
                        ],
                    },
                },
            },
        ]
    )
    assert [f.rule_id for f in validate_bytes(same_event_dup)] == ["duplicate-action-id"]


def test_disabling_rule_has_no_pydantic_fallback_leakage() -> None:
    """Disabling invalid-schema-version suppresses it without falling back to schema-violation."""
    raw = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v1.8","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"hi"}]}}}\n'
    )
    assert [f.rule_id for f in validate_bytes(raw)] == ["invalid-schema-version"]
    without_103 = [r for r in default_rules() if r.id != "invalid-schema-version"]
    assert validate_bytes(raw, rules=without_103) == []


def test_unrecognized_document_type_still_runs_cross_line_rules() -> None:
    """Invalid meta.document_type infers body mode so duplicate-record-id/ordering rules fire."""
    raw = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajs"}},
            {
                "type": "trajectory",
                "trajectory_id": "t-dup",
                "trajectory": {"agent": {"name": "demo"}, "step_count": 0},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t-dup",
                "trajectory": {"agent": {"name": "demo"}, "step_count": 0},
            },
        ]
    )
    assert [(f.line, f.rule_id) for f in validate_bytes(raw)] == [
        (1, "unknown-enum-value"),
        (3, "duplicate-record-id"),
    ]


def test_broken_line1_streams_without_buffering_whole_file() -> None:
    """Broken line 1 followed by NDJSON line 2 streams line-by-line without reading full file."""
    chunks = [
        b"{broken line 1\n",
        b'{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","action":{"action_id":"a1","name":"Bash","executor":"bad"}}}\n',
        b'{"type":"event","trajectory_id":"t1","event":{"event_id":"e2","timestamp":"2026-10-30T10:00:02Z","step":{"source":"user","content":[{"text":"ok"}]}}}\n',
    ]

    class _StreamReader:
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = list(parts)
            self.calls = 0

        def read(self, size: int = -1) -> bytes:
            self.calls += 1
            if not self._parts:
                return b""
            if size < 0:
                out = b"".join(self._parts)
                self._parts.clear()
                return out
            head = self._parts[0]
            if len(head) <= size:
                return self._parts.pop(0)
            self._parts[0] = head[size:]
            return head[:size]

    reader = _StreamReader(chunks)
    findings = validate(reader)  # ty: ignore[invalid-argument-type]
    assert [(f.line, f.rule_id) for f in findings] == [
        (1, "invalid-json"),
        (2, "unknown-enum-value"),
    ]


def test_int_boundaries_calendar_dates_and_overflowed_floats() -> None:
    """Exact int64/int32 limits, invalid calendar dates, and 1e400 overflowed floats."""
    # Exact INT64_MAX (2^63 - 1), INT64_MIN (-2^63), and INT32_MAX (2^31 - 1) are valid.
    valid_bounds = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z",'
        '"step":{"source":"agent","metrics":{"input_tokens":9223372036854775807,'
        '"prompt_token_ids":[-9223372036854775808,9223372036854775807],"retry_count":2147483647}}}}\n'
    )
    assert validate_bytes(valid_bounds) == []

    # INT64_MAX + 1 (2^63) and INT32_MAX + 1 (2^31) fail with integer-out-of-range.
    invalid_bounds = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z",'
        '"step":{"source":"agent","metrics":{"input_tokens":9223372036854775808,"retry_count":2147483648}}}}\n'
    )
    assert [f.rule_id for f in validate_bytes(invalid_bounds)] == [
        "integer-out-of-range",
        "integer-out-of-range",
    ]

    # Space-separated and impossible calendar timestamps fail RFC 3339 (schema-violation) and v1
    # (v1-invalid-step).
    for bad_ts in ("2026-10-30 12:00:00Z", "2026-02-30T12:00:00Z"):
        bad_v2 = _dump_ndjson(
            [
                {
                    "type": "meta",
                    "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
                },
                {
                    "type": "event",
                    "trajectory_id": "t1",
                    "event": {
                        "event_id": "e1",
                        "timestamp": bad_ts,
                        "step": {"source": "user"},
                    },
                },
            ]
        )
        assert [f.rule_id for f in validate_bytes(bad_v2)] == ["schema-violation"]

    bad_v1_cal = {
        "schema_version": "ATIF-v1.6",
        "session_id": "s1",
        "agent": {"name": "demo", "version": "1.0"},
        "steps": [{"step_id": 1, "timestamp": "2026-02-30", "source": "user", "message": "hi"}],
    }
    assert [f.rule_id for f in validate_bytes(json.dumps(bad_v1_cal))] == ["v1-invalid-step"]

    # Overflowed float `1e400` in opaque `arguments` fails in both validate() & validate_document().
    wire_overflow = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z",'
        '"action":{"action_id":"a1","name":"Custom","arguments":{"x":1e400}}}}\n'
    )
    wire_findings = validate_bytes(wire_overflow)
    assert [f.rule_id for f in wire_findings] == ["invalid-json"]
    assert "overflowed" in wire_findings[0].message.lower()

    doc_overflow = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="t1",
                trajectory=Trajectory(
                    agent=AgentMetadata(name="demo"),
                    step_count=1,
                    first_step_id=1,
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        actions=[Action(action_id="a1", name="Custom", arguments={"x": 1e400})],
                    )
                ],
            )
        ],
    )
    doc_findings = validate_document(doc_overflow)
    assert [f.rule_id for f in doc_findings] == ["invalid-json"]
    assert "overflowed" in doc_findings[0].message.lower()

    v1_overflow = V1Trajectory(
        schema_version="ATIF-v1.7",
        trajectory_id="t1",
        agent=V1Agent(name="demo", version="1.0"),
        steps=[V1Step(step_id=1, source="user", message="hi")],
        extra={"x": 1e400},
    )
    v1_doc_findings = validate_document(v1_overflow)
    assert [f.rule_id for f in v1_doc_findings] == ["invalid-json"]
    assert "overflowed" in v1_doc_findings[0].message.lower()


def test_validate_document_deep_nesting_emits_invalid_json_without_crashing() -> None:
    """NB1: Programmatically built deep nesting emits invalid-json ERROR instead of raising."""
    deep = CanonicalAction(type="task_list")
    for _ in range(300):
        deep = CanonicalAction(type="multi", multi=CanonicalMultiAction(actions=[deep]))
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="t1",
                trajectory=Trajectory(
                    agent=AgentMetadata(name="demo"),
                    step_count=1,
                    first_step_id=1,
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        actions=[Action(action_id="a1", name="Batch", canonical=deep)],
                    )
                ],
            )
        ],
    )
    findings = validate_document(doc)
    assert any(f.rule_id == "invalid-json" and f.severity == Severity.ERROR for f in findings)


def test_streaming_input_types_and_transport_exceptions(tmp_path: Path) -> None:
    """validate() supports Path, str path, bytes, BytesIO, StringIO, .gz, and line iterables."""
    raw_text = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"hello"}]}}}\n'
    )
    raw_bytes = raw_text.encode("utf-8")
    plain_path = tmp_path / "sample.atif-e.jsonl"
    plain_path.write_bytes(raw_bytes)

    gz_path = tmp_path / "sample.atif-e.jsonl.gz"
    with gzip.open(gz_path, "wb") as fh:
        fh.write(raw_bytes)

    lines_str = raw_text.splitlines()
    lines_bytes = [line.encode("utf-8") for line in lines_str]

    for src in (
        plain_path,
        str(plain_path),
        gz_path,
        raw_bytes,
        bytearray(raw_bytes),
        io.BytesIO(raw_bytes),
        io.StringIO(raw_text),
        iter(lines_bytes),
        iter(lines_str),
    ):
        assert validate(src) == []

    assert validate_bytes(raw_text) == []

    # `str` passed to validate() is always a filesystem path, never raw JSON.
    with pytest.raises(FileNotFoundError):
        validate('{"type":"meta"}')

    # zstd and tar magic bytes raise UnsupportedFormatError.
    with pytest.raises(UnsupportedFormatError):
        validate(b"\x28\xb5\x2f\xfd" + b"\x00" * 16)

    tar_header = bytearray(512)
    tar_header[257:262] = b"ustar"
    with pytest.raises(UnsupportedFormatError):
        validate(bytes(tar_header))

    # ReadLimits raises LimitExceededError.
    with pytest.raises(LimitExceededError):
        validate(raw_bytes, limits=atif.ReadLimits(max_line_bytes=16))
    with pytest.raises(LimitExceededError):
        validate(iter(lines_bytes), limits=atif.ReadLimits(max_line_bytes=16))

    # Corrupt gzip raises AtifDecodeError.
    with pytest.raises(AtifDecodeError):
        validate(b"\x1f\x8b\x08\x00not-real-gzip-payload")

    # Invalid format / source / line item types raise ValueError / TypeError.
    with pytest.raises(ValueError, match="Invalid format"):
        validate(raw_bytes, format="bogus")  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Expected bytes or str"):
        validate([123])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="Unsupported validation source"):
        validate(42)  # ty: ignore[invalid-argument-type]


def test_wire_framing_warnings_and_semantic_edge_cases() -> None:
    """Cover framing, identity, ordering, warning, and semantic validation edge cases."""
    # Empty & whitespace-only documents -> invalid-document-framing
    assert [f.rule_id for f in validate_bytes(b"")] == ["invalid-document-framing"]
    assert [f.rule_id for f in validate_bytes("   \n\t\n")] == ["invalid-document-framing"]
    assert [f.rule_id for f in validate([])] == ["invalid-document-framing"]

    # Non-object JSON record & pretty-printed v2 JSON -> invalid-document-framing
    assert [f.rule_id for f in validate_bytes("[1, 2, 3]")] == ["invalid-document-framing"]
    pretty_v2 = json.dumps(
        {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
        indent=2,
    )
    assert [f.rule_id for f in validate_bytes(pretty_v2)] == ["invalid-document-framing"]

    # Invalid UTF-8 & non-finite JSON constants -> invalid-json
    assert [f.rule_id for f in validate_bytes(b"\xff\xfe")] == ["invalid-json"]
    nan_doc = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"agent","metrics":{"cost_usd":NaN}}}}\n'
    )
    assert [f.rule_id for f in validate_bytes(nan_doc)] == ["invalid-json"]

    # Deep CanonicalAction.multi nesting bounded iteratively -> invalid-json (no RecursionError)
    nested: dict[str, Any] = {"type": "task_list", "task_list": {}}
    for _ in range(_MAX_CANONICAL_DEPTH + 3):
        nested = {"type": "multi", "multi": {"actions": [nested]}}
    deep_doc = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "demo"}, "step_count": 1, "first_step_id": 1},
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "actions": [{"action_id": "a1", "name": "Batch", "canonical": nested}],
                },
            },
        ]
    )
    assert "invalid-json" in {f.rule_id for f in validate_bytes(deep_doc)}

    # Duplicate [trajectory_id, event_id] -> duplicate-event-id WARNING (not ERROR)
    dup_ev = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"a"}]}}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"a"}]}}}\n'
    )
    dup_findings = validate_bytes(dup_ev)
    assert not has_errors(dup_findings)
    assert [(f.rule_id, f.severity) for f in dup_findings] == [
        ("duplicate-event-id", Severity.WARNING)
    ]

    # Chronology inversions -> chronology-inversion WARNING (not ERROR)
    chrono_doc = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "demo"},
                    "start_time": "2026-10-30T10:00:10Z",
                    "end_time": "2026-10-30T10:00:05Z",
                    "step_count": 2,
                    "first_step_id": 1,
                },
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "user",
                    "start_time": "2026-10-30T10:00:05Z",
                    "end_time": "2026-10-30T10:00:06Z",
                },
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 2,
                    "source": "agent",
                    "start_time": "2026-10-30T10:00:04Z",
                    "end_time": "2026-10-30T10:00:03Z",
                },
            },
        ]
    )
    chrono_findings = validate_bytes(chrono_doc)
    assert not has_errors(chrono_findings)
    assert [f.rule_id for f in chrono_findings] == [
        "chronology-inversion",
        "chronology-inversion",
        "chronology-inversion",
    ]

    # StepRecord.session_id mismatch -> invalid-envelope-id;
    # media_type prefix mismatch -> invalid-content-part;
    # duplicate session_id -> duplicate-record-id; duplicate env name -> invalid-environment-name;
    # first_step_id with step_count == 0 -> step-count-mismatch;
    # output < reasoning -> non-inclusive-tokens.
    combo = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {"type": "session", "session_id": "s1", "session": {}},
            {"type": "session", "session_id": "s1", "session": {}},
            {
                "type": "trajectory",
                "session_id": "s1",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "demo"},
                    "environments": [{"name": "dup"}, {"name": "dup"}],
                    "step_count": 1,
                    "first_step_id": 1,
                    "final_metrics": {"total_output_tokens": 5, "total_reasoning_tokens": 10},
                },
            },
            {
                "type": "step",
                "session_id": "s-wrong",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "content": [{"type": "image", "source": {"media_type": "audio/mpeg"}}],
                    "actions": [
                        {
                            "action_id": "a1",
                            "name": "Mcp",
                            "canonical": {
                                "type": "mcp_tool",
                                "mcp": {"server_name": "srv", "tool_name": "read"},
                                "file_read": {"path": "x.py"},
                            },
                        }
                    ],
                },
            },
            {
                "type": "trajectory",
                "trajectory_id": "t-empty",
                "trajectory": {"agent": {"name": "demo"}, "step_count": 0, "first_step_id": 1},
            },
        ]
    )
    combo_ids = {f.rule_id for f in validate_bytes(combo)}
    assert {
        "invalid-envelope-id",
        "duplicate-record-id",
        "invalid-environment-name",
        "step-count-mismatch",
        "non-inclusive-tokens",
        "invalid-content-part",
        "invalid-canonical-action",
    } <= combo_ids

    # Events stream: action_id in step.content resolved by a later action event is valid;
    # unresolved action_id triggers unresolved-action-ref at EOF.
    ev_resolved = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "content": [{"action_id": "a-late"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "action": {"action_id": "a-late", "name": "Bash"},
                },
            },
        ]
    )
    assert validate_bytes(ev_resolved) == []

    ev_unresolved = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "content": [{"action_id": "a-never"}]},
                },
            },
        ]
    )
    assert [f.rule_id for f in validate_bytes(ev_unresolved)] == ["unresolved-action-ref"]


def test_v1_version_gates_and_source_call_id() -> None:
    """Cover v1 schema_version, session_id, audio (< v1.8), and source_call_id rules."""
    base: dict[str, Any] = {
        "schema_version": "ATIF-v1.6",
        "session_id": "s1",
        "agent": {"name": "demo", "version": "1.0"},
        "steps": [{"step_id": 1, "source": "user", "message": "hi"}],
    }
    assert validate_bytes(json.dumps(base)) == []

    # Missing schema_version -> v1-invalid-schema-version
    no_sv = copy.deepcopy(base)
    del no_sv["schema_version"]
    assert [f.rule_id for f in validate_bytes(json.dumps(no_sv))] == ["v1-invalid-schema-version"]

    # Missing session_id on <= v1.6 -> v1-invalid-session-id
    no_sid = copy.deepcopy(base)
    del no_sid["session_id"]
    assert [f.rule_id for f in validate_bytes(json.dumps(no_sid))] == ["v1-invalid-session-id"]

    # audio ContentPart on v1.6 -> v1-invalid-content-part
    audio_v16 = copy.deepcopy(base)
    audio_v16["steps"][0]["message"] = [
        {"type": "audio", "source": {"media_type": "audio/mpeg", "path": "clip.mp3"}}
    ]
    assert [f.rule_id for f in validate_bytes(json.dumps(audio_v16))] == ["v1-invalid-content-part"]

    # Unresolved source_call_id -> v1-invalid-tool-or-observation
    bad_obs = copy.deepcopy(base)
    bad_obs["steps"][0] = {
        "step_id": 1,
        "source": "agent",
        "message": "calling",
        "tool_calls": [{"tool_call_id": "c1", "function_name": "run", "arguments": {}}],
        "observation": {"results": [{"source_call_id": "c-missing", "content": "ok"}]},
    }
    assert [f.rule_id for f in validate_bytes(json.dumps(bad_obs))] == [
        "v1-invalid-tool-or-observation"
    ]


def test_validate_document_v1_and_v2() -> None:
    """validate_document() checks v1.Trajectory, AtifEventsDocument, AtifTrajectoriesDocument."""
    v1_valid = V1Trajectory(
        schema_version="ATIF-v1.7",
        trajectory_id="root",
        agent=V1Agent(name="demo", version="1.0"),
        steps=[V1Step(step_id=1, source="user", message="hi")],
    )
    assert validate_document(v1_valid) == []

    v1_broken_ref = V1Trajectory(
        schema_version="ATIF-v1.7",
        trajectory_id="root",
        agent=V1Agent(name="demo", version="1.0"),
        steps=[
            V1Step(
                step_id=1,
                source="agent",
                message="delegating",
                observation=V1Observation(
                    results=[
                        V1ObservationResult(
                            subagent_trajectory_ref=[V1SubagentRef(trajectory_id="missing-sub")]
                        )
                    ]
                ),
            )
        ],
    )
    assert [f.rule_id for f in validate_document(v1_broken_ref)] == ["v1-invalid-subagent-ref"]

    events_doc = AtifEventsDocument(
        meta=DocumentMeta(document_type="events", unknown_meta="x"),  # type: ignore[call-arg]
        events=[
            EventRecord(
                trajectory_id="t1",
                event=TrajectoryEvent(
                    event_id="e1",
                    timestamp="2026-10-30T10:00:01Z",
                    step=StepEvent(
                        source="agent",
                        metrics=StepMetrics(input_tokens=10, cache_read_tokens=20),
                    ),
                ),
            )
        ],
    )
    ev_ids = {f.rule_id for f in validate_document(events_doc)}
    assert ev_ids == {"unknown-field", "non-inclusive-tokens"}

    # Non-finite float inside freeform dict on in-memory document -> invalid-json
    nan_events = AtifEventsDocument(
        meta=DocumentMeta(document_type="events"),
        events=[
            EventRecord(
                trajectory_id="t1",
                event=TrajectoryEvent(
                    event_id="e1",
                    timestamp="2026-10-30T10:00:01Z",
                    step=StepEvent(
                        source="user",
                        extensions={"com.example": {"bad": float("nan")}},
                    ),
                ),
            )
        ],
    )
    assert [f.rule_id for f in validate_document(nan_events)] == ["invalid-json"]

    traj_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="t1",
                trajectory=Trajectory(
                    agent=AgentMetadata(name="demo"),
                    step_count=2,
                    first_step_id=1,
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        content=[ContentPart(type="action", action_id="a1")],
                        actions=[
                            Action(
                                action_id="a1",
                                name="Bash",
                                canonical=CanonicalAction(
                                    type="shell_command",
                                    shell_command=CanonicalShellCommand(exit_code=2**31),
                                ),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    traj_ids = {f.rule_id for f in validate_document(traj_doc)}
    assert traj_ids == {"step-count-mismatch", "integer-out-of-range", "invalid-canonical-action"}

    # Missing multi.actions in CanonicalActionStrict -> invalid-canonical-action
    multi_doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="t1",
                trajectory=Trajectory(
                    agent=AgentMetadata(name="demo"), step_count=1, first_step_id=1
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        actions=[
                            Action(
                                action_id="a1",
                                name="Batch",
                                canonical=CanonicalAction(
                                    type="multi", multi=CanonicalMultiAction()
                                ),
                            )
                        ],
                    )
                ],
            )
        ],
    )
    assert [f.rule_id for f in validate_document(multi_doc)] == ["invalid-canonical-action"]

    with pytest.raises(TypeError, match="Unsupported document type"):
        validate_document({"not": "a model"})  # ty: ignore[invalid-argument-type]


def test_custom_rule_protocol_and_rule_filtering() -> None:
    """Custom Rule implementations receive every parsed AtifRecord and finish(ctx)."""

    class RequireMinimumEventsRule:
        id = "CUSTOM001"
        description = "Require at least 2 records and flag trajectory_id='forbidden'."

        def __init__(self) -> None:
            self.seen_lines: list[int] = []

        def check_record(
            self, ctx: ValidationContext, line: int, record: AtifRecord
        ) -> Iterable[Finding]:
            self.seen_lines.append(line)
            if getattr(record, "trajectory_id", None) == "forbidden":
                yield Finding(
                    rule_id=self.id,
                    severity=Severity.ERROR,
                    message="Forbidden trajectory_id.",
                    line=line,
                    trajectory_id="forbidden",
                    field_path="trajectory_id",
                )

        def finish(self, ctx: ValidationContext) -> Iterable[Finding]:
            if ctx.record_count < 3:
                yield Finding(
                    rule_id=self.id,
                    severity=Severity.WARNING,
                    message=f"Only {ctx.record_count} records present.",
                )

    custom = RequireMinimumEventsRule()
    assert isinstance(custom, Rule)

    validator = Validator(rules=[*default_rules(), custom])
    assert custom in validator.rules

    raw = (
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"forbidden","event":{"event_id":"e1","timestamp":"2026-10-30T10:00:01Z","step":{"source":"user","content":[{"text":"hi"}]}}}\n'
    )
    findings = validator.validate_bytes(raw)
    assert custom.seen_lines == [1, 2]
    assert [(f.line, f.rule_id, f.severity) for f in findings] == [
        (2, "CUSTOM001", Severity.ERROR),
        (None, "CUSTOM001", Severity.WARNING),
    ]

    # Same custom rule works via validate_document().
    custom2 = RequireMinimumEventsRule()
    doc = AtifEventsDocument(
        meta=DocumentMeta(document_type="events"),
        events=[
            EventRecord(
                trajectory_id="forbidden",
                event=TrajectoryEvent(
                    event_id="e1",
                    timestamp="2026-10-30T10:00:01Z",
                    step=StepEvent(source="user"),
                ),
            )
        ],
    )
    doc_findings = validate_document(doc, rules=[*default_rules(), custom2])
    assert custom2.seen_lines == [1, 2]
    assert [f.rule_id for f in doc_findings] == ["CUSTOM001", "CUSTOM001"]

    # Filtering out chronology-inversion suppresses chronology warnings.
    no_chrono = [r for r in default_rules() if r.id != "chronology-inversion"]
    inverted = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "demo"},
                    "start_time": "2026-10-30T10:00:10Z",
                    "end_time": "2026-10-30T10:00:01Z",
                    "step_count": 0,
                },
            },
        ]
    )
    assert validate_bytes(inverted, rules=no_chrono) == []

    # Invalid rule object rejected loudly.
    with pytest.raises(TypeError, match="Rule protocol"):
        Validator(rules=[object()])  # ty: ignore[invalid-argument-type]


def test_multiline_v1_json_with_type_field_on_line2_not_misrouted() -> None:
    """Multi-line v1 JSON whose line 2 is a JSON object with a non-record `type` validates as v1."""
    raw = (
        '{"schema_version":"ATIF-v1.6","session_id":"s1","agent":{"name":"demo","version":"1.0"},'
        '"steps":[{"step_id":1,"source":"user","message":[\n'
        '{"type":"text","text":"hi"}\n'
        "]}]}\n"
    )
    assert validate_bytes(raw) == []


def test_broken_line1_followed_by_blank_line_keeps_collect_all() -> None:
    """Skipping blank lines during line-2 peek preserves NDJSON collect-all diagnostics."""
    raw = (
        "{oops\n"
        "\n"
        '{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"events"}}\n'
        '{"type":"event","trajectory_id":"t1","event":{"event_id":"e1",'
        '"timestamp":"2026-10-30T10:00:01Z","action":{"action_id":"a1","name":"Run",'
        '"executor":"bad_plane"}}}\n'
    )
    findings = validate_bytes(raw)
    assert [(f.line, f.rule_id, f.severity) for f in findings] == [
        (1, "invalid-json", Severity.ERROR),
        (3, "invalid-meta-header", Severity.ERROR),
        (4, "unknown-enum-value", Severity.ERROR),
    ]


def test_system_and_user_steps_do_not_coalesce_response_id_with_agent() -> None:
    """SPEC R3/R4: system/user steps open distinct steps and never coalesce with agent steps."""
    for non_agent_source in ("system", "user"):
        raw = _dump_ndjson(
            [
                {
                    "type": "meta",
                    "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"},
                },
                {
                    "type": "event",
                    "trajectory_id": "t1",
                    "event": {
                        "event_id": "e1",
                        "timestamp": "2026-10-30T10:00:01Z",
                        "response_id": "r1",
                        "step": {
                            "source": non_agent_source,
                            "actions": [{"action_id": "c1", "name": "Init"}],
                        },
                    },
                },
                {
                    "type": "event",
                    "trajectory_id": "t1",
                    "event": {
                        "event_id": "e2",
                        "timestamp": "2026-10-30T10:00:02Z",
                        "response_id": "r1",
                        "step": {
                            "source": "agent",
                            "actions": [{"action_id": "c1", "name": "Init"}],
                        },
                    },
                },
            ]
        )
        findings = validate_bytes(raw)
        assert [(f.line, f.rule_id, f.severity) for f in findings] == [
            (3, "duplicate-action-id", Severity.ERROR),
        ]


def test_v2_minor_known_content_part_type_with_unknown_payload_downgrades_to_info() -> None:
    """Known ContentPart `type` with zero known payloads + unknown key emits INFO on ATIF-v2.1."""
    raw = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.1", "document_type": "events"},
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "text", "future_text": "hi"}],
                    },
                },
            },
        ]
    )
    findings = validate_bytes(raw)
    assert {(f.rule_id, f.severity) for f in findings} == {
        ("unknown-field", Severity.INFO),
        ("invalid-content-part", Severity.INFO),
    }


def test_delta_inherited_step_coverage_rejects_gap_and_allows_late_tool_fork() -> None:
    """Delta child must inherit contiguous 1..prefix_end without banning late-tool forks."""
    # Parent [1, 2] + Delta child parent_step_id=1, first_step_id=5 -> non-contiguous-step-id.
    gap_doc = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "parent",
                "trajectory": {"agent": {"name": "a"}, "step_count": 2, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 1, "source": "user"}},
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 2, "source": "agent"}},
            {
                "type": "trajectory",
                "trajectory_id": "child",
                "trajectory": {
                    "agent": {"name": "a"},
                    "parent_trajectory_id": "parent",
                    "parent_step_id": 1,
                    "parent_steps_excluded": True,
                    "step_count": 1,
                    "first_step_id": 5,
                },
            },
            {"type": "step", "trajectory_id": "child", "step": {"step_id": 5, "source": "agent"}},
        ]
    )
    gap_findings = validate_bytes(gap_doc)
    assert [(f.rule_id, f.severity) for f in gap_findings] == [
        ("non-contiguous-step-id", Severity.ERROR)
    ]

    # Valid late-tool fork: parent [1, 2], parent_step_id=1, child first_step_id=3 -> 0 errors.
    late_tool_doc = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "parent",
                "trajectory": {"agent": {"name": "a"}, "step_count": 2, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 1, "source": "user"}},
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 2, "source": "agent"}},
            {
                "type": "trajectory",
                "trajectory_id": "child",
                "trajectory": {
                    "agent": {"name": "a"},
                    "parent_trajectory_id": "parent",
                    "parent_step_id": 1,
                    "parent_steps_excluded": True,
                    "step_count": 1,
                    "first_step_id": 3,
                },
            },
            {"type": "step", "trajectory_id": "child", "step": {"step_id": 3, "source": "agent"}},
        ]
    )
    assert validate_bytes(late_tool_doc) == []

    # Empty Delta child (step_count=0) claiming parent_step_id=4 when parent only has 1..2 -> ERROR.
    empty_gap_doc = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "parent",
                "trajectory": {"agent": {"name": "a"}, "step_count": 2, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 1, "source": "user"}},
            {"type": "step", "trajectory_id": "parent", "step": {"step_id": 2, "source": "agent"}},
            {
                "type": "trajectory",
                "trajectory_id": "empty-bad",
                "trajectory": {
                    "agent": {"name": "a"},
                    "parent_trajectory_id": "parent",
                    "parent_step_id": 4,
                    "parent_steps_excluded": True,
                    "step_count": 0,
                },
            },
        ]
    )
    assert [f.rule_id for f in validate_bytes(empty_gap_doc)] == ["non-contiguous-step-id"]


def test_branch_rewind_restores_open_step_and_action_ownership() -> None:
    """Rewinding to an event that left an agent step open merges inline action updates."""
    raw = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "go"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "content": [{"action_id": "a1"}],
                        "actions": [{"action_id": "a1", "name": "Bash"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "timestamp": "2026-10-30T10:00:03Z",
                    "step": {"source": "agent", "stop_reason": "cancelled"},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e4",
                    "timestamp": "2026-10-30T10:00:04Z",
                    "branch": {"after_event_id": "e2", "reason": "retry"},
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "arguments": {"command": "ls"}}],
                        "stop_reason": "tools",
                    },
                },
            },
        ]
    )
    assert validate_bytes(raw) == []

    # Root branch (after_event_id omitted) resets open step & action ownership cleanly.
    root_branch = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "name": "Bash"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "branch": {"reason": "retry"},
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "name": "Bash"}],
                    },
                },
            },
        ]
    )
    assert validate_bytes(root_branch) == []


def test_events_action_content_part_requires_declaration_in_same_logical_step() -> None:
    """Action marker in response_id A fails if declared only in response_id B."""
    cross_step = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "response_id": "resp-A",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                        "stop_reason": "tools",
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "response_id": "resp-B",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "name": "Bash"}],
                        "stop_reason": "tools",
                    },
                },
            },
        ]
    )
    findings = validate_bytes(cross_step)
    assert [(f.line, f.rule_id, f.severity) for f in findings] == [
        (2, "unresolved-action-ref", Severity.ERROR)
    ]

    # Same logical step via bare R2 action event (matching response_id) resolves cleanly.
    same_step_r2 = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "response_id": "resp-A",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "response_id": "resp-A",
                    "action": {"action_id": "a1", "name": "Bash"},
                },
            },
        ]
    )
    assert validate_bytes(same_step_r2) == []


def test_events_monotonic_seq_validation() -> None:
    """Decreasing event.seq fails with schema-violation even across omitted seqs."""
    decreasing = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "a"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "agent", "content": [{"text": "b"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "step": {"source": "user", "content": [{"text": "c"}]},
                },
            },
        ]
    )
    findings = validate_bytes(decreasing)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (4, "schema-violation", "event.seq", Severity.ERROR)
    ]

    # Non-decreasing seqs (including omitted seqs) pass.
    non_decreasing = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "a"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "agent", "content": [{"text": "b"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "step": {"source": "user", "content": [{"text": "c"}]},
                },
            },
        ]
    )
    assert validate_bytes(non_decreasing) == []


def test_root_trajectory_contradictory_lineage_fields_rejected() -> None:
    """Root trajectories declaring trajectory_depth != 0 or non-empty ancestors fail validation."""
    raw = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "root",
                "trajectory": {
                    "agent": {"name": "a"},
                    "trajectory_depth": 3,
                    "ancestor_trajectory_ids": ["bogus"],
                    "step_count": 1,
                    "first_step_id": 1,
                },
            },
            {"type": "step", "trajectory_id": "root", "step": {"step_id": 1, "source": "user"}},
        ]
    )
    findings = validate_bytes(raw)
    assert [(f.rule_id, f.field_path, f.severity) for f in findings] == [
        ("schema-violation", "trajectory.ancestor_trajectory_ids", Severity.ERROR),
        ("schema-violation", "trajectory.trajectory_depth", Severity.ERROR),
    ]


def test_extension_namespace_validation_strict_vs_lenient_reader() -> None:
    """Strict validation rejects invalid extension namespaces while lenient loads() accepts them."""
    bad = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {
                    "schema_version": "ATIF-v2.0",
                    "document_type": "trajectories",
                    "extensions": {"not a namespace!": {"k": 1}},
                },
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a"}, "step_count": 1, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "t1", "step": {"step_id": 1, "source": "user"}},
            {
                "type": "extension",
                "trajectory_id": "t1",
                "extension": {"namespace": "not a namespace!", "data": {"k": 2}},
            },
        ]
    )
    findings = validate_bytes(bad)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (1, "schema-violation", "meta.extensions.not a namespace!", Severity.ERROR),
        (4, "schema-violation", "extension.namespace", Severity.ERROR),
    ]

    # Lenient reader loads() remains tolerant of non-conforming namespaces.
    loaded = atif.loads(bad)
    assert isinstance(loaded, AtifTrajectoriesDocument)
    assert loaded.meta.extensions == {"not a namespace!": {"k": 1}}
    assert loaded.extensions[0].extension.namespace == "not a namespace!"

    # Valid reverse-DNS domains and RFC 3986 URIs pass strict validation cleanly.
    good = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {
                    "schema_version": "ATIF-v2.0",
                    "document_type": "trajectories",
                    "extensions": {
                        "com.harborframework.v1": {"ok": True},
                        "com.anthropic.claude-code": {"ok": True},
                        "org.example.my-ext_1": {"ok": True},
                        "https://example.com/ext/v1": {"ok": True},
                        "urn:example:ext": {"ok": True},
                    },
                },
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a"}, "step_count": 1, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "t1", "step": {"step_id": 1, "source": "user"}},
            {
                "type": "extension",
                "trajectory_id": "t1",
                "extension": {"namespace": "https://example.com/ext/standalone", "data": {}},
            },
        ]
    )
    assert validate_bytes(good) == []


def test_event_writer_resumed_file_passes_strict_validation(tmp_path: Path) -> None:
    """Resuming an EventWriter file in default mode='a' yields a strictly valid stream."""
    path = tmp_path / "resumed.atif-e.jsonl"
    ev1 = EventRecord(
        trajectory_id="t1",
        event=TrajectoryEvent(
            event_id="e1",
            seq=1,
            timestamp="2026-10-30T10:00:01Z",
            step=StepEvent(source="user", content=[ContentPartEvent(text="hi")]),
        ),
    )
    ev2 = EventRecord(
        trajectory_id="t1",
        event=TrajectoryEvent(
            event_id="e2",
            seq=2,
            timestamp="2026-10-30T10:00:02Z",
            step=StepEvent(source="agent", content=[ContentPartEvent(text="hello")]),
        ),
    )
    with atif.EventWriter(path) as w1:
        w1.write(ev1)
    with atif.EventWriter(path) as w2:
        w2.write(ev2)
    assert validate(path) == []

    # Reopening EventWriter(..., auto_seq=True) on both plain and gzip passes strict validation.
    for suffix in (".atif-e.jsonl", ".atif-e.jsonl.gz"):
        seq_path = tmp_path / f"auto-seq-resumed{suffix}"
        with atif.EventWriter(seq_path, auto_seq=True) as aw1:
            aw1.write(
                EventRecord(
                    trajectory_id="t1",
                    event=TrajectoryEvent(
                        event_id="a1",
                        timestamp="2026-10-30T10:00:01Z",
                        step=StepEvent(source="user", content=[ContentPartEvent(text="one")]),
                    ),
                )
            )
            aw1.write(
                EventRecord(
                    trajectory_id="t1",
                    event=TrajectoryEvent(
                        event_id="a2",
                        timestamp="2026-10-30T10:00:02Z",
                        step=StepEvent(source="agent", content=[ContentPartEvent(text="two")]),
                    ),
                )
            )
        with atif.EventWriter(seq_path, auto_seq=True) as aw2:
            aw2.write(
                EventRecord(
                    trajectory_id="t1",
                    event=TrajectoryEvent(
                        event_id="a3",
                        timestamp="2026-10-30T10:00:03Z",
                        step=StepEvent(source="user", content=[ContentPartEvent(text="three")]),
                    ),
                )
            )
        assert validate(seq_path) == []


def test_branch_rewind_restores_action_declarations_and_pending_refs() -> None:
    """Rewind past an action hides it on the replacement branch and checks displaced refs."""
    # Case 1: e1 opens agent step, e2 declares a1, e3 rewinds to e1 and references a1 -> error.
    orphaned_replacement = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "content": [{"text": "open"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "type": "tool", "name": "Bash"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 3,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "branch": {"after_event_id": "e1", "reason": "retry"},
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                        "stop_reason": "completed",
                    },
                },
            },
        ]
    )
    findings = validate_bytes(orphaned_replacement)
    assert [(f.line, f.rule_id, f.action_id, f.severity) for f in findings] == [
        (4, "unresolved-action-ref", "a1", Severity.ERROR)
    ]

    # Case 2: abandoned displaced branch has an unresolved ref declared only on replacement.
    displaced_unresolved = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "agent", "content": [{"text": "open"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 3,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "branch": {"after_event_id": "e1", "reason": "retry"},
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "type": "tool", "name": "Bash"}],
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
        ]
    )
    findings_displaced = validate_bytes(displaced_unresolved)
    assert [(f.line, f.rule_id, f.action_id, f.severity) for f in findings_displaced] == [
        (3, "unresolved-action-ref", "a1", Severity.ERROR)
    ]

    # Case 3: pre-fork forward ref resolved on displaced branch, omitted on replacement -> fails.
    prefork_unresolved_on_replacement = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "type": "tool", "name": "Bash"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 3,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "branch": {"after_event_id": "e1", "reason": "retry"},
                    "step": {"source": "agent", "content": [{"text": "no action here"}]},
                },
            },
        ]
    )
    findings_prefork = validate_bytes(prefork_unresolved_on_replacement)
    assert [(f.line, f.rule_id, f.action_id, f.severity) for f in findings_prefork] == [
        (2, "unresolved-action-ref", "a1", Severity.ERROR)
    ]


def test_r9_late_metrics_new_response_id_aliases_last_agent_step() -> None:
    """R9 metrics-only agent event aliases its response_id to the last agent step."""
    valid_r9 = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "seq": 1,
                    "timestamp": "2026-10-30T10:00:01Z",
                    "response_id": "resp-A",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a1", "type": "tool", "name": "Bash"}],
                        "stop_reason": "tools",
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "seq": 2,
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {"source": "user", "content": [{"text": "continue"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "seq": 3,
                    "timestamp": "2026-10-30T10:00:03Z",
                    "response_id": "late",
                    "step": {
                        "source": "agent",
                        "metrics": {"input_tokens": 10, "output_tokens": 5},
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e4",
                    "seq": 4,
                    "timestamp": "2026-10-30T10:00:04Z",
                    "response_id": "late",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
        ]
    )
    assert validate_bytes(valid_r9) == []

    # Rewinding before e3 drops the "late" alias so e5 opens a fresh step and fails on a1.
    rewound_r9 = (
        valid_r9
        + json.dumps(
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e5",
                    "seq": 5,
                    "timestamp": "2026-10-30T10:00:05Z",
                    "branch": {"after_event_id": "e2", "reason": "retry"},
                    "response_id": "late",
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a1"}],
                    },
                },
            },
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    findings = validate_bytes(rewound_r9)
    assert [(f.line, f.rule_id, f.action_id, f.severity) for f in findings] == [
        (6, "unresolved-action-ref", "a1", Severity.ERROR)
    ]


def test_extension_namespace_uri_percent_encoding() -> None:
    """RFC 3986 URI namespaces reject malformed % escapes while allowing valid %XX escapes."""
    bad_uri = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {
                    "schema_version": "ATIF-v2.0",
                    "document_type": "trajectories",
                    "extensions": {
                        "https://example.com/%ZZ": {"k": 1},
                        "https://example.com/%2": {"k": 2},
                        "https://example.com/%": {"k": 3},
                    },
                },
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a"}, "step_count": 1, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "t1", "step": {"step_id": 1, "source": "user"}},
            {
                "type": "extension",
                "trajectory_id": "t1",
                "extension": {"namespace": "https://example.com/%ZZ", "data": {"k": 4}},
            },
        ]
    )
    findings = validate_bytes(bad_uri)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (1, "schema-violation", "meta.extensions.https://example.com/%", Severity.ERROR),
        (1, "schema-violation", "meta.extensions.https://example.com/%2", Severity.ERROR),
        (1, "schema-violation", "meta.extensions.https://example.com/%ZZ", Severity.ERROR),
        (4, "schema-violation", "extension.namespace", Severity.ERROR),
    ]

    # Lenient reader loads() still tolerates malformed URI percent escapes without raising.
    loaded = atif.loads(bad_uri)
    assert isinstance(loaded, AtifTrajectoriesDocument)
    assert loaded.meta.extensions is not None
    assert "https://example.com/%ZZ" in loaded.meta.extensions
    assert loaded.extensions[0].extension.namespace == "https://example.com/%ZZ"

    # Valid %20 escape passes in both extensions map keys and standalone extension.namespace.
    good_uri = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {
                    "schema_version": "ATIF-v2.0",
                    "document_type": "trajectories",
                    "extensions": {"https://example.com/%20": {"ok": True}},
                },
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a"}, "step_count": 1, "first_step_id": 1},
            },
            {"type": "step", "trajectory_id": "t1", "step": {"step_id": 1, "source": "user"}},
            {
                "type": "extension",
                "trajectory_id": "t1",
                "extension": {"namespace": "https://example.com/%20#part%2F1", "data": {}},
            },
        ]
    )
    assert validate_bytes(good_uri) == []


def test_inclusive_tokens_require_enclosing_totals() -> None:
    """Subset tokens require enclosing totals on StepMetrics, FinalMetrics, and GranularUsage."""
    traj_bad = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "a"},
                    "step_count": 2,
                    "first_step_id": 1,
                    "final_metrics": {
                        "total_cache_read_tokens": 50,
                        "total_reasoning_tokens": 10,
                        "granular": [
                            {"cache_write_tokens": 5},
                            {"reasoning_tokens": 3},
                        ],
                    },
                },
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "metrics": {
                        "cache_write_tokens": 12,
                        "reasoning_tokens": 4,
                        "granular": [{"cache_read_tokens": 7}],
                    },
                },
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 2,
                    "source": "agent",
                    "metrics": {
                        "input_tokens": 20,
                        "cache_read_tokens": 10,
                        "cache_write_tokens": 5,
                        "output_tokens": 8,
                        "reasoning_tokens": 8,
                    },
                },
            },
        ]
    )
    findings = validate_bytes(traj_bad)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (
            2,
            "non-inclusive-tokens",
            "trajectory.final_metrics.granular[0].input_tokens",
            Severity.ERROR,
        ),
        (
            2,
            "non-inclusive-tokens",
            "trajectory.final_metrics.granular[1].output_tokens",
            Severity.ERROR,
        ),
        (2, "non-inclusive-tokens", "trajectory.final_metrics.total_input_tokens", Severity.ERROR),
        (2, "non-inclusive-tokens", "trajectory.final_metrics.total_output_tokens", Severity.ERROR),
        (3, "non-inclusive-tokens", "step.metrics.granular[0].input_tokens", Severity.ERROR),
        (3, "non-inclusive-tokens", "step.metrics.input_tokens", Severity.ERROR),
        (3, "non-inclusive-tokens", "step.metrics.output_tokens", Severity.ERROR),
    ]

    events_bad = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "session_id": "s1",
                "event": {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "session": {"final_metrics": {"total_cache_write_tokens": 1}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "metrics": {"cache_read_tokens": 5},
                        "actions": [{"action_id": "a1", "name": "bash"}],
                    },
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "action": {
                        "action_id": "a1",
                        "metrics": {"reasoning_tokens": 2},
                    },
                },
            },
        ]
    )
    ev_findings = validate_bytes(events_bad)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in ev_findings] == [
        (
            2,
            "non-inclusive-tokens",
            "event.session.final_metrics.total_input_tokens",
            Severity.ERROR,
        ),
        (3, "non-inclusive-tokens", "event.step.metrics.input_tokens", Severity.ERROR),
        (4, "non-inclusive-tokens", "event.action.metrics.output_tokens", Severity.ERROR),
    ]


def test_canonical_multi_partial_actions_require_full_variant_fields() -> None:
    """CanonicalMultiActionPartial.actions[] requires variant fields while keeping type optional."""
    bad_event = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "actions": [
                            {
                                "action_id": "a1",
                                "name": "batch",
                                "canonical": {
                                    "multi": {
                                        "actions": [
                                            {"shell_command": {"exit_code": 0}},
                                        ]
                                    }
                                },
                            }
                        ],
                    },
                },
            },
        ]
    )
    findings = validate_bytes(bad_event)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (
            2,
            "invalid-canonical-action",
            "event.step.actions[0].canonical.multi.actions[0].shell_command.command",
            Severity.ERROR,
        )
    ]

    good_event = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {
                        "source": "agent",
                        "actions": [
                            {
                                "action_id": "a1",
                                "name": "batch",
                                "canonical": {
                                    "multi": {
                                        "actions": [
                                            {
                                                "shell_command": {
                                                    "command": "pytest",
                                                    "exit_code": 0,
                                                }
                                            },
                                        ]
                                    }
                                },
                            }
                        ],
                    },
                },
            },
        ]
    )
    assert validate_bytes(good_event) == []


def test_principal_and_error_info_validation() -> None:
    """Principal and structured ErrorInfo validate across trajectories and events."""
    good_traj = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "session",
                "session_id": "s1",
                "session": {
                    "principal": {
                        "identifier": "usr_1",
                        "extensions": {"com.example.auth": {"org": "acme"}},
                    },
                },
            },
            {
                "type": "trajectory",
                "session_id": "s1",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "a", "version": "1"},
                    "principal": {"identifier": "svc_ci"},
                    "error": {"code": "RATE_LIMIT", "message": "429"},
                    "step_count": 1,
                },
            },
            {
                "type": "step",
                "session_id": "s1",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "error": {"message": "partial timeout"},
                    "actions": [
                        {
                            "action_id": "a1",
                            "name": "bash",
                            "errored": True,
                            "error": {
                                "code": "EXIT_1",
                                "message": "boom",
                                "extensions": {"com.example.err": {"retryable": True}},
                            },
                        }
                    ],
                },
            },
        ]
    )
    assert validate_bytes(good_traj) == []

    bad_legacy_error = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {
                    "agent": {"name": "a", "version": "1"},
                    "error": "legacy string error",
                    "step_count": 1,
                },
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "error": "legacy step error",
                },
            },
        ]
    )
    findings = validate_bytes(bad_legacy_error)
    assert [(f.line, f.rule_id, f.field_path, f.severity) for f in findings] == [
        (2, "schema-violation", "trajectory.error", Severity.ERROR),
        (3, "schema-violation", "step.error", Severity.ERROR),
    ]


def test_output_content_part_and_blob_target_validation() -> None:
    """Action.output excludes action parts, allows v2.1 compat, and checks BlobReference targets."""
    bad_output_event = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "action": {
                        "action_id": "a1",
                        "output": [{"type": "action", "action_id": "a2"}],
                    },
                },
            },
        ]
    )
    findings = validate_bytes(bad_output_event)
    assert any(
        f.rule_id == "invalid-content-part" and f.severity == Severity.ERROR for f in findings
    )

    v21_output = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.1", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a", "version": "1"}, "step_count": 1},
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "agent",
                    "actions": [
                        {
                            "action_id": "a1",
                            "name": "render",
                            "output": [{"type": "chart", "chart_spec": {"v": 1}}],
                        }
                    ],
                },
            },
        ]
    )
    v21_findings = validate_bytes(v21_output)
    assert v21_findings and all(f.severity == Severity.INFO for f in v21_findings)

    bad_media_source = _dump_ndjson(
        [
            {
                "type": "meta",
                "meta": {"schema_version": "ATIF-v2.0", "document_type": "trajectories"},
            },
            {
                "type": "trajectory",
                "trajectory_id": "t1",
                "trajectory": {"agent": {"name": "a", "version": "1"}, "step_count": 1},
            },
            {
                "type": "step",
                "trajectory_id": "t1",
                "step": {
                    "step_id": 1,
                    "source": "user",
                    "content": [{"type": "image", "source": {"media_type": "image/png"}}],
                },
            },
        ]
    )
    media_findings = validate_bytes(bad_media_source)
    assert [(f.line, f.rule_id, f.field_path) for f in media_findings] == [
        (3, "schema-violation", "step.content[0].source")
    ]


def test_off_prev_trajectory_patch_and_late_displaced_action_do_not_corrupt_snapshots() -> None:
    """Off-prev {trajectory} patches and late displaced {action} updates preserve trunk R7 state."""
    doc = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"agent": {"name": "a", "version": "1"}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e1",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "step": {"source": "user", "content": [{"text": "go"}]},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e2",
                    "timestamp": "2026-10-30T10:00:02Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a_disp", "name": "slow"}],
                    },
                },
            },
            # Off-prev trajectory patch interleaved mid-stream must not overwrite head_event_id.
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e_meta",
                    "timestamp": "2026-10-30T10:00:03Z",
                    "trajectory": {"tags": ["env:test"]},
                },
            },
            # Rewind after e1 (displacing e2 / a_disp) and start a new open agent step on trunk.
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e3",
                    "timestamp": "2026-10-30T10:00:04Z",
                    "branch": {"after_event_id": "e1", "reason": "rewind"},
                    "step": {
                        "source": "agent",
                        "content": [{"type": "action", "action_id": "a_trunk"}],
                    },
                },
            },
            # Late {action} update for displaced a_disp arrives while trunk step e3 is still open!
            # Must NOT open a phantom trunk step or disrupt R7 coalescing of e5 into e3.
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e4",
                    "timestamp": "2026-10-30T10:00:05Z",
                    "action": {
                        "action_id": "a_disp",
                        "errored": True,
                        "error": {"code": "CANCELLED", "message": "aborted"},
                    },
                },
            },
            # Coalesces via R7 into open trunk step e3 and declares a_trunk, resolving e3's ref!
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e5",
                    "timestamp": "2026-10-30T10:00:06Z",
                    "step": {
                        "source": "agent",
                        "actions": [{"action_id": "a_trunk", "name": "fast"}],
                    },
                },
            },
        ]
    )
    assert validate_bytes(doc) == []

    # Duplicate event_id on an off-prev {trajectory} event still emits duplicate-event-id WARNING.
    dup_traj = _dump_ndjson(
        [
            {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}},
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:00Z",
                    "trajectory": {"agent": {"name": "a", "version": "1"}},
                },
            },
            {
                "type": "event",
                "trajectory_id": "t1",
                "event": {
                    "event_id": "e0",
                    "timestamp": "2026-10-30T10:00:01Z",
                    "trajectory": {"tags": ["dup"]},
                },
            },
        ]
    )
    dup_findings = validate_bytes(dup_traj)
    assert [(f.line, f.rule_id, f.severity) for f in dup_findings] == [
        (3, "duplicate-event-id", Severity.WARNING)
    ]


def test_rewind_to_late_displaced_action_restores_branch_state() -> None:
    """Rewinding onto a late displaced {action} restores its branch state without trunk leakage."""
    meta = {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}}

    def _ev(eid: str, payload: dict[str, object]) -> dict[str, object]:
        return {
            "type": "event",
            "trajectory_id": "t1",
            "event": {"event_id": eid, "timestamp": "2026-10-30T10:00:01Z", **payload},
        }

    base = [
        meta,
        _ev("e1", {"step": {"source": "user", "content": [{"text": "go"}]}}),
        _ev(
            "e2",
            {
                "response_id": "A",
                "step": {"source": "agent", "actions": [{"action_id": "a", "name": "Bash"}]},
            },
        ),
        _ev(
            "e3",
            {
                "branch": {"after_event_id": "e1", "reason": "retry"},
                "response_id": "B",
                "step": {"source": "agent", "actions": [{"action_id": "b", "name": "Read"}]},
            },
        ),
        _ev("e4", {"action": {"action_id": "a", "output": [{"type": "text", "text": "ok"}]}}),
    ]

    # 1. Rewind e5 -> e4 restores a & response_id="A"; later late result e6 for displaced trunk b
    #    and rewind e7 -> e6 also succeeds.
    assert (
        validate_bytes(
            _dump_ndjson(
                [
                    *base,
                    _ev(
                        "e5",
                        {
                            "branch": {"after_event_id": "e4", "reason": "rewind"},
                            "response_id": "A",
                            "step": {
                                "source": "agent",
                                "content": [{"type": "action", "action_id": "a"}],
                            },
                        },
                    ),
                    _ev(
                        "e6",
                        {"action": {"action_id": "b", "output": [{"type": "text", "text": "b"}]}},
                    ),
                    _ev(
                        "e7",
                        {
                            "branch": {"after_event_id": "e6", "reason": "rewind"},
                            "response_id": "B",
                            "step": {
                                "source": "agent",
                                "content": [{"type": "action", "action_id": "b"}],
                            },
                        },
                    ),
                ]
            )
        )
        == []
    )

    # 2. Without rewinding, e4 does NOT leak action `a` onto the active trunk.
    leak_findings = validate_bytes(
        _dump_ndjson(
            [
                *base,
                _ev(
                    "e5",
                    {
                        "response_id": "B",
                        "step": {
                            "source": "agent",
                            "content": [{"type": "action", "action_id": "a"}],
                        },
                    },
                ),
            ]
        )
    )
    assert [(f.rule_id, f.action_id) for f in leak_findings] == [("unresolved-action-ref", "a")]

    # 3. Rewinding e5 -> e4 and referencing trunk-only action `b` fails with unresolved-action-ref.
    cross_findings = validate_bytes(
        _dump_ndjson(
            [
                *base,
                _ev(
                    "e5",
                    {
                        "branch": {"after_event_id": "e4", "reason": "rewind"},
                        "response_id": "A",
                        "step": {
                            "source": "agent",
                            "content": [{"type": "action", "action_id": "b"}],
                        },
                    },
                ),
            ]
        )
    )
    assert [(f.rule_id, f.action_id) for f in cross_findings] == [("unresolved-action-ref", "b")]

    # 4. Sequential late action updates e4a (a1) and e4b (a2) chain cleanly on the displaced branch.
    chained = [
        meta,
        _ev("e1", {"step": {"source": "user", "content": [{"text": "go"}]}}),
        _ev(
            "e2",
            {
                "response_id": "A",
                "step": {
                    "source": "agent",
                    "actions": [
                        {"action_id": "a1", "name": "Bash"},
                        {"action_id": "a2", "name": "Read"},
                    ],
                },
            },
        ),
        _ev(
            "e3",
            {
                "branch": {"after_event_id": "e1", "reason": "retry"},
                "step": {"source": "agent", "content": [{"text": "alt"}]},
            },
        ),
        _ev("e4a", {"action": {"action_id": "a1", "output": [{"type": "text", "text": "1"}]}}),
        _ev("e4b", {"action": {"action_id": "a2", "output": [{"type": "text", "text": "2"}]}}),
        _ev(
            "e5",
            {
                "branch": {"after_event_id": "e4b", "reason": "rewind"},
                "response_id": "A",
                "step": {
                    "source": "agent",
                    "content": [
                        {"type": "action", "action_id": "a1"},
                        {"type": "action", "action_id": "a2"},
                    ],
                },
            },
        ),
    ]
    assert validate_bytes(_dump_ndjson(chained)) == []

    # 5. Late update for step 2's action `a` after displaced branch advanced to open step 3 (`c`)
    #    does NOT flip step 3's current_step_observed to True.
    later_step = [
        meta,
        _ev("e1", {"step": {"source": "user", "content": [{"text": "go"}]}}),
        _ev(
            "e2",
            {
                "response_id": "A",
                "step": {
                    "source": "agent",
                    "actions": [{"action_id": "a", "name": "Bash"}],
                    "stop_reason": "tools",
                },
            },
        ),
        _ev(
            "e2b",
            {
                "step": {"source": "agent", "actions": [{"action_id": "c", "name": "Read"}]},
            },
        ),
        _ev(
            "e3",
            {
                "branch": {"after_event_id": "e1", "reason": "retry"},
                "step": {"source": "agent", "content": [{"text": "alt"}]},
            },
        ),
        _ev("e4", {"action": {"action_id": "a", "output": [{"type": "text", "text": "ok"}]}}),
        _ev(
            "e5",
            {
                "branch": {"after_event_id": "e4", "reason": "rewind"},
                "step": {"source": "agent", "content": [{"type": "action", "action_id": "c"}]},
            },
        ),
    ]
    assert validate_bytes(_dump_ndjson(later_step)) == []

    # 6. Rewinding e5 -> e4 without response_id opens a new step via R10 because e4 marked
    #    step 2 observed (so referencing step 2's action `a` fails with unresolved-action-ref).
    r10_findings = validate_bytes(
        _dump_ndjson(
            [
                meta,
                _ev("e1", {"step": {"source": "user", "content": [{"text": "go"}]}}),
                _ev(
                    "e2",
                    {"step": {"source": "agent", "actions": [{"action_id": "a", "name": "Bash"}]}},
                ),
                _ev(
                    "e3",
                    {
                        "branch": {"after_event_id": "e1", "reason": "retry"},
                        "step": {"source": "agent", "content": [{"text": "alt"}]},
                    },
                ),
                _ev(
                    "e4",
                    {"action": {"action_id": "a", "output": [{"type": "text", "text": "ok"}]}},
                ),
                _ev(
                    "e5",
                    {
                        "branch": {"after_event_id": "e4", "reason": "rewind"},
                        "step": {
                            "source": "agent",
                            "content": [{"type": "action", "action_id": "a"}],
                        },
                    },
                ),
            ]
        )
    )
    assert [(f.rule_id, f.action_id) for f in r10_findings] == [("unresolved-action-ref", "a")]

    # 7. Rewinding e5 -> e4 still freezes unresolved action refs on the displaced trunk.
    frozen_findings = validate_bytes(
        _dump_ndjson(
            [
                *base,
                _ev(
                    "e4_bad",
                    {
                        "response_id": "B",
                        "step": {
                            "source": "agent",
                            "content": [{"type": "action", "action_id": "missing"}],
                        },
                    },
                ),
                _ev(
                    "e5",
                    {
                        "branch": {"after_event_id": "e4", "reason": "rewind"},
                        "response_id": "A",
                        "step": {
                            "source": "agent",
                            "content": [{"type": "action", "action_id": "a"}],
                        },
                    },
                ),
            ]
        )
    )
    assert [(f.rule_id, f.action_id) for f in frozen_findings] == [
        ("unresolved-action-ref", "missing")
    ]

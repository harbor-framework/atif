"""Tests for ATIF v2.0 modified_fields (FieldModification, TruncationInfo, RedactionInfo)."""

from __future__ import annotations

import io
import json

import pytest

from atif.codec import dumps, iter_records, parse_record
from atif.consolidation import consolidate
from atif.findings import Severity
from atif.migration import downgrade_to_v1
from atif.v2 import (
    Action,
    AgentMetadata,
    AgentMetadataPatch,
    AtifTrajectoriesDocument,
    BlobReference,
    ContentPart,
    ContentPartEvent,
    DocumentMeta,
    EventRecord,
    FieldModification,
    MetaRecord,
    RedactionInfo,
    Role,
    Step,
    StepEvent,
    Trajectory,
    TrajectoryEvent,
    TrajectoryPatch,
    TrajectoryWithSteps,
    TruncationInfo,
    field_role,
)
from atif.validation import validate, validate_document


def test_field_modification_models_roles_and_protojson_coercion() -> None:
    """FieldModification, TruncationInfo, and RedactionInfo round-trip and declare Roles."""
    assert field_role(TruncationInfo, "strategy") is Role.METADATA
    assert field_role(RedactionInfo, "strategy") is Role.METADATA
    assert field_role(RedactionInfo, "reason") is Role.METADATA
    assert field_role(RedactionInfo, "code") is Role.METADATA

    mod = FieldModification.model_validate(
        {
            "truncation": {
                "original_bytes": 1048576,
                "strategy": "head_tail",
                "blob": {
                    "digest": "urn:sha256:" + "a" * 64,
                    "media_type": "text/plain",
                    "size_bytes": 1048576,
                },
                "extensions": {"com.example.trunc": {"threshold": 16384}},
            },
            "redactions": [
                {
                    "strategy": "masked",
                    "reason": "secret",
                    "code": "aws_secret_access_key",
                    "count": 2,
                    "extensions": {"com.example.dlp": {"rule_id": "r-1"}},
                },
                {
                    "strategy": "hashed",
                    "reason": "pii",
                    "code": "email_address",
                    "count": 3,
                },
            ],
            "extensions": {"com.example.pipeline": {"stage": "pre-sync"}},
        }
    )

    assert mod.truncation is not None
    assert mod.truncation.original_bytes == 1048576
    assert mod.truncation.extensions == {"com.example.trunc": {"threshold": 16384}}
    assert mod.redactions is not None
    assert len(mod.redactions) == 2
    assert mod.redactions[0].count == 2
    assert mod.redactions[0].code == "aws_secret_access_key"
    assert mod.redactions[0].extensions == {"com.example.dlp": {"rule_id": "r-1"}}
    assert mod.redactions[1].count == 3
    assert mod.extensions == {"com.example.pipeline": {"stage": "pre-sync"}}

    dumped = mod.model_dump(mode="json", exclude_none=True)
    assert dumped["truncation"]["original_bytes"] == 1048576
    assert dumped["redactions"][0]["count"] == 2
    assert FieldModification.model_validate(dumped) == mod

    # Verify protojson decimal-string integer coercion via codec.parse_record
    pj_raw = json.dumps(
        {
            "type": "event",
            "trajectory_id": "traj-1",
            "event": {
                "event_id": "ev-1",
                "timestamp": "2026-10-30T15:00:01Z",
                "step": {
                    "source": "user",
                    "content": [
                        {
                            "text": "[REDACTED]",
                            "modified_fields": {
                                "text": {
                                    "truncation": {"original_bytes": "4096"},
                                    "redactions": [{"strategy": "masked", "count": "2"}],
                                }
                            },
                        }
                    ],
                },
            },
        }
    )
    parsed = parse_record(pj_raw)
    assert isinstance(parsed, EventRecord)
    assert parsed.event.step is not None
    part_mods = parsed.event.step.content[0].modified_fields
    assert part_mods is not None
    assert part_mods["text"].truncation is not None
    assert part_mods["text"].truncation.original_bytes == 4096
    assert part_mods["text"].redactions is not None
    assert part_mods["text"].redactions[0].count == 2


def _events_stream(event_body: dict[str, object], *, version: str = "ATIF-v2.0") -> str:
    meta = {
        "type": "meta",
        "meta": {
            "schema_version": version,
            "document_type": "events",
            "create_time": "2026-10-30T15:00:00Z",
        },
    }
    ev = {
        "type": "event",
        "trajectory_id": "traj-1",
        "event": {
            "event_id": "ev-1",
            "timestamp": "2026-10-30T15:00:01Z",
            **event_body,
        },
    }
    return f"{json.dumps(meta)}\n{json.dumps(ev)}\n"


def test_validation_accepts_combined_redactions_truncation_and_extensions() -> None:
    stream = _events_stream(
        {
            "step": {
                "source": "user",
                "content": [
                    {
                        "text": "hello [REDACTED]...",
                        "modified_fields": {
                            "text": {
                                "redactions": [
                                    {
                                        "strategy": "masked",
                                        "reason": "secret",
                                        "code": "api_key",
                                        "count": 2,
                                        "extensions": {"com.example.dlp": {"v": 1}},
                                    },
                                    {"strategy": "custom_mask", "reason": "copyright"},
                                    {},
                                ],
                                "truncation": {
                                    "original_bytes": 4096,
                                    "strategy": "head",
                                    "blob": {
                                        "digest": "urn:sha256:" + "b" * 64,
                                        "media_type": "text/plain",
                                    },
                                    "extensions": {"com.example.trunc": {"v": 1}},
                                },
                                "extensions": {"com.example.mod": {"stage": 1}},
                            }
                        },
                    }
                ],
                "modified_fields": {
                    "content": {
                        "redactions": [{"strategy": "omitted", "reason": "pii", "count": 1}]
                    }
                },
            }
        }
    )
    findings = validate(io.StringIO(stream))
    assert findings == []


@pytest.mark.parametrize(
    ("modified_fields_payload", "expected_rule"),
    [
        ({"text": {}}, "schema-violation"),
        ({"text": {"redactions": []}}, "schema-violation"),
        ({"text": {"redactions": [{"count": 0}]}}, "schema-violation"),
        ({"text": {"redactions": [{"count": 2**31}]}}, "integer-out-of-range"),
        ({"text": {"redactions": [{"strategy": ""}]}}, "schema-violation"),
        ({"text": {"redactions": [{"reason": ""}]}}, "schema-violation"),
        ({"text": {"redactions": [{"extensions": {"bad": {}}}]}}, "schema-violation"),
        ({"text": {"truncation": {"extensions": {"bad": {}}}}}, "schema-violation"),
        ({"text": {"extensions": {"bad": {}}}}, "schema-violation"),
        ({"text": None}, "schema-violation"),
    ],
)
def test_validation_rejects_invalid_modified_fields(
    modified_fields_payload: dict[str, object],
    expected_rule: str,
) -> None:
    stream = _events_stream(
        {
            "step": {
                "source": "user",
                "content": [
                    {
                        "text": "hello",
                        "modified_fields": modified_fields_payload,
                    }
                ],
            }
        }
    )
    findings = validate(io.StringIO(stream))
    error_rules = {f.rule_id for f in findings if f.severity is Severity.ERROR}
    assert expected_rule in error_rules, findings


def test_validation_forward_compat_v2_1_unknown_field_modification_key() -> None:
    """In ATIF-v2.1, an unknown key inside FieldModification satisfies minProperties: 1."""
    stream = _events_stream(
        {
            "step": {
                "source": "user",
                "content": [
                    {
                        "text": "compressed",
                        "modified_fields": {"text": {"compression": {"codec": "zstd"}}},
                    }
                ],
            }
        },
        version="ATIF-v2.1",
    )
    findings = validate(io.StringIO(stream))
    assert all(f.severity is not Severity.ERROR for f in findings)
    assert any(f.rule_id == "unknown-field" and f.severity is Severity.INFO for f in findings)


def test_consolidation_preserves_modified_fields_and_blocks_content_folding() -> None:
    """Redacted ContentParts must not fold with adjacent plain text; maps survive consolidation."""
    redacted_mod = FieldModification(
        redactions=[RedactionInfo(strategy="masked", reason="secret", code="api_key", count=1)]
    )
    truncated_mod = FieldModification(
        truncation=TruncationInfo(
            original_bytes=2048,
            strategy="head",
            blob=BlobReference(digest="urn:sha256:" + "c" * 64, media_type="text/plain"),
        )
    )
    records = [
        MetaRecord(meta=DocumentMeta(document_type="events", create_time="2026-10-30T15:00:00Z")),
        EventRecord(
            trajectory_id="traj-1",
            event=TrajectoryEvent(
                event_id="ev-0",
                timestamp="2026-10-30T15:00:00Z",
                trajectory=TrajectoryPatch(
                    agent=AgentMetadataPatch(
                        name="demo",
                        system_instructions="Use [REDACTED]",
                        modified_fields={"system_instructions": redacted_mod},
                    ),
                    notes="trimmed...",
                    modified_fields={"notes": truncated_mod},
                ),
            ),
        ),
        EventRecord(
            trajectory_id="traj-1",
            event=TrajectoryEvent(
                event_id="ev-1",
                timestamp="2026-10-30T15:00:01Z",
                response_id="r1",
                step=StepEvent(
                    source="agent",
                    content=[
                        ContentPartEvent(type="text", text="Hello "),
                        ContentPartEvent(
                            type="text",
                            text="[REDACTED]",
                            modified_fields={"text": redacted_mod},
                        ),
                        ContentPartEvent(type="text", text=" world"),
                    ],
                    modified_fields={"content": redacted_mod},
                    stop_reason="completed",
                ),
            ),
        ),
    ]

    doc = consolidate(records)
    assert validate_document(doc) == []

    traj_entry = doc.trajectories[0]
    assert traj_entry.trajectory.modified_fields is not None
    assert "notes" in traj_entry.trajectory.modified_fields
    assert traj_entry.trajectory.agent.modified_fields is not None
    assert "system_instructions" in traj_entry.trajectory.agent.modified_fields

    step = traj_entry.steps[0]
    assert step.modified_fields is not None
    assert "content" in step.modified_fields
    assert [p.text for p in step.content] == ["Hello ", "[REDACTED]", " world"]
    assert step.content[1].modified_fields == {"text": redacted_mod}

    # Verify serialized wire round-trip
    raw = dumps(doc)
    reloaded = list(iter_records(io.BytesIO(raw)))
    assert len(reloaded) == 3


def test_downgrade_to_v1_warns_when_modified_fields_present() -> None:
    """Lossy downgrade to ATIF v1.x emits a warning for dropped modified_fields."""
    mod = FieldModification(
        redactions=[RedactionInfo(strategy="omitted", reason="secret", code="token")]
    )
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(document_type="trajectories", create_time="2026-10-30T15:00:00Z"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="traj-1",
                trajectory=Trajectory(
                    agent=AgentMetadata(name="demo"),
                    status="completed",
                    step_count=1,
                    first_step_id=1,
                    modified_fields={"notes": mod},
                ),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        content=[
                            ContentPart(
                                type="text", text="[REDACTED]", modified_fields={"text": mod}
                            ),
                            ContentPart(type="action", action_id="a1"),
                        ],
                        actions=[
                            Action(
                                action_id="a1",
                                type="tool",
                                name="Bash",
                                modified_fields={"arguments.token": mod},
                            )
                        ],
                        modified_fields={"content": mod},
                    ),
                ],
            ),
        ],
    )
    findings = []
    v1_results = downgrade_to_v1(doc, on_finding=findings.append)
    assert len(v1_results) == 1
    messages = [f.message for f in findings]
    assert any("modified_fields" in m for m in messages)

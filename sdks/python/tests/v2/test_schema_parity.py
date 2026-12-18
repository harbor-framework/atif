"""Structural JSON Schema field parity, Role coverage, and fixture round-trip tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import jsonschema
import pytest
from pydantic import BaseModel
from referencing import Registry, Resource

import atif
from atif.v2 import (
    Action,
    ActionEvent,
    AgentMetadata,
    AgentMetadataPatch,
    ApprovalInfo,
    BlobReference,
    CanonicalAction,
    CanonicalElicitation,
    CanonicalExtension,
    CanonicalFileDelete,
    CanonicalFileList,
    CanonicalFileMove,
    CanonicalFileRead,
    CanonicalFileSearch,
    CanonicalFileWrite,
    CanonicalGenerateMedia,
    CanonicalMcpProvenance,
    CanonicalMessageRead,
    CanonicalMessageSend,
    CanonicalMultiAction,
    CanonicalResourceDiscovery,
    CanonicalScriptExec,
    CanonicalSearch,
    CanonicalShellCommand,
    CanonicalShellSendInput,
    CanonicalSkillActivate,
    CanonicalSkillReference,
    CanonicalSkillScript,
    CanonicalSubagent,
    CanonicalSyntheticContext,
    CanonicalTaskList,
    CanonicalTaskStatus,
    CanonicalTaskStop,
    CanonicalTimer,
    CanonicalWebFetch,
    Citation,
    CompactionInfo,
    ContentPart,
    ContentPartEvent,
    DocumentManifest,
    DocumentMeta,
    EnvironmentDefinition,
    ErrorInfo,
    EventBranch,
    EventRecord,
    ExtensionPayload,
    ExtensionRecord,
    FieldModification,
    FinalMetrics,
    GranularTokenUsage,
    HarborV1CompatExtension,
    ManifestTrajectory,
    ManifestTrajectoryRecord,
    McpServerDefinition,
    MediaSource,
    MessageParticipant,
    MetaRecord,
    ModelMetadata,
    OutputContentPart,
    OutputContentPartEvent,
    Principal,
    ReasoningContent,
    RedactionInfo,
    Role,
    SandboxConfig,
    Session,
    SessionPatch,
    SessionRecord,
    SkillDefinition,
    Step,
    StepEvent,
    StepMetrics,
    StepRecord,
    SubagentDefinition,
    ToolDefinition,
    Trajectory,
    TrajectoryEvent,
    TrajectoryPatch,
    TrajectoryRecord,
    TrajectoryWithSteps,
    TruncationInfo,
    UnknownRecord,
    VcsInfo,
    WireModel,
    field_role,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SCHEMA_DIR = REPO_ROOT / "spec" / "v2.0" / "schema"
EXAMPLES_DIR = REPO_ROOT / "spec" / "v2.0" / "examples"
CONFORMANCE_DIR = REPO_ROOT / "conformance"

# Map every structured object `$def` across all three v2.0 JSON Schemas to its Pydantic model.
# Map-typed / union-only `$defs` without fixed `properties` are listed in `_NON_STRUCT_DEFS`.
_NON_STRUCT_DEFS: dict[str, set[str]] = {
    "common-defs.schema.json": {"JsonObject", "Extensions", "ModifiedFieldsMap"},
    "canonical-actions.schema.json": {"CanonicalVariantUnion"},
    "atif-record.schema.json": set(),
}

_SCHEMA_DEF_TO_MODEL: dict[str, dict[str, type[BaseModel]]] = {
    "common-defs.schema.json": {
        "Principal": Principal,
        "ErrorInfo": ErrorInfo,
        "BlobReference": BlobReference,
        "FieldModification": FieldModification,
        "RedactionInfo": RedactionInfo,
        "TruncationInfo": TruncationInfo,
        "MediaSource": MediaSource,
        "ReasoningContent": ReasoningContent,
        "ContentPartBase": ContentPartEvent,
        "ContentPart": ContentPart,
        "ContentPartEvent": ContentPartEvent,
        "OutputContentPartBase": OutputContentPartEvent,
        "OutputContentPart": OutputContentPart,
        "OutputContentPartEvent": OutputContentPartEvent,
        "Citation": Citation,
        "CompactionInfo": CompactionInfo,
        "GranularTokenUsage": GranularTokenUsage,
        "StepMetrics": StepMetrics,
        "FinalMetrics": FinalMetrics,
        "ModelMetadata": ModelMetadata,
        "SkillDefinition": SkillDefinition,
        "McpServerDefinition": McpServerDefinition,
        "SubagentDefinition": SubagentDefinition,
        "ToolDefinition": ToolDefinition,
        "AgentMetadataProperties": AgentMetadataPatch,
        "AgentMetadata": AgentMetadata,
        "AgentMetadataPatch": AgentMetadataPatch,
        "SandboxMetadata": SandboxConfig,
        "VcsMetadata": VcsInfo,
        "EnvironmentDefinition": EnvironmentDefinition,
        "ApprovalInfo": ApprovalInfo,
        "EventBranch": EventBranch,
        "ExtensionPayload": ExtensionPayload,
    },
    "canonical-actions.schema.json": {
        "CanonicalMcpProvenance": CanonicalMcpProvenance,
        "MessageParticipant": MessageParticipant,
        "CanonicalMultiAction": CanonicalMultiAction,
        "CanonicalMultiActionStrict": CanonicalMultiAction,
        "CanonicalMultiActionPartial": CanonicalMultiAction,
        "CanonicalSubagent": CanonicalSubagent,
        "CanonicalMessageSend": CanonicalMessageSend,
        "CanonicalMessageRead": CanonicalMessageRead,
        "CanonicalElicitationProps": CanonicalElicitation,
        "CanonicalElicitation": CanonicalElicitation,
        "CanonicalTimer": CanonicalTimer,
        "CanonicalSyntheticContextProps": CanonicalSyntheticContext,
        "CanonicalSyntheticContext": CanonicalSyntheticContext,
        "CanonicalTaskStatusProps": CanonicalTaskStatus,
        "CanonicalTaskStatus": CanonicalTaskStatus,
        "CanonicalTaskList": CanonicalTaskList,
        "CanonicalTaskStopProps": CanonicalTaskStop,
        "CanonicalTaskStop": CanonicalTaskStop,
        "CanonicalShellCommandProps": CanonicalShellCommand,
        "CanonicalShellCommand": CanonicalShellCommand,
        "CanonicalShellSendInputProps": CanonicalShellSendInput,
        "CanonicalShellSendInput": CanonicalShellSendInput,
        "CanonicalScriptExec": CanonicalScriptExec,
        "CanonicalFileReadProps": CanonicalFileRead,
        "CanonicalFileRead": CanonicalFileRead,
        "CanonicalFileWriteProps": CanonicalFileWrite,
        "CanonicalFileWrite": CanonicalFileWrite,
        "CanonicalFileSearchProps": CanonicalFileSearch,
        "CanonicalFileSearch": CanonicalFileSearch,
        "CanonicalFileListProps": CanonicalFileList,
        "CanonicalFileList": CanonicalFileList,
        "CanonicalFileMoveProps": CanonicalFileMove,
        "CanonicalFileMove": CanonicalFileMove,
        "CanonicalFileDeleteProps": CanonicalFileDelete,
        "CanonicalFileDelete": CanonicalFileDelete,
        "CanonicalSearchProps": CanonicalSearch,
        "CanonicalSearch": CanonicalSearch,
        "CanonicalWebFetchProps": CanonicalWebFetch,
        "CanonicalWebFetch": CanonicalWebFetch,
        "CanonicalSkillActivateProps": CanonicalSkillActivate,
        "CanonicalSkillActivate": CanonicalSkillActivate,
        "CanonicalSkillReferenceProps": CanonicalSkillReference,
        "CanonicalSkillReference": CanonicalSkillReference,
        "CanonicalSkillScriptProps": CanonicalSkillScript,
        "CanonicalSkillScript": CanonicalSkillScript,
        "CanonicalGenerateMediaProps": CanonicalGenerateMedia,
        "CanonicalGenerateMedia": CanonicalGenerateMedia,
        "CanonicalExtensionProps": CanonicalExtension,
        "CanonicalExtension": CanonicalExtension,
        "CanonicalResourceDiscoveryProps": CanonicalResourceDiscovery,
        "CanonicalResourceDiscovery": CanonicalResourceDiscovery,
        "CanonicalAction": CanonicalAction,
        "CanonicalActionStrict": CanonicalAction,
        "CanonicalActionPartial": CanonicalAction,
    },
    "atif-record.schema.json": {
        "MetaRecord": MetaRecord,
        "DocumentMeta": DocumentMeta,
        "DocumentManifest": DocumentManifest,
        "SessionRecord": SessionRecord,
        "Session": Session,
        "SessionPatch": SessionPatch,
        "TrajectoryProperties": Trajectory,
        "Trajectory": Trajectory,
        "ManifestTrajectory": ManifestTrajectory,
        "TrajectoryRecord": TrajectoryRecord,
        "ManifestTrajectoryRecord": ManifestTrajectoryRecord,
        "TrajectoryPatch": TrajectoryPatch,
        "Action": Action,
        "ActionEvent": ActionEvent,
        "Step": Step,
        "StepEvent": StepEvent,
        "StepRecord": StepRecord,
        "TrajectoryEvent": TrajectoryEvent,
        "EventRecord": EventRecord,
        "ExtensionRecord": ExtensionRecord,
    },
}


def _collect_schema_properties(schema_def: dict[str, Any], defs: dict[str, Any]) -> set[str]:
    props = set(schema_def.get("properties", {}).keys())
    if "$ref" in schema_def:
        ref = schema_def["$ref"]
        if ref.startswith("#/$defs/"):
            target = ref.removeprefix("#/$defs/")
            props |= _collect_schema_properties(defs[target], defs)
    for sub in schema_def.get("allOf", []):
        props |= _collect_schema_properties(sub, defs)
    return props


def _is_object_def(schema_def: dict[str, Any], defs: dict[str, Any]) -> bool:
    if schema_def.get("type") == "object":
        return True
    if "$ref" in schema_def and schema_def["$ref"].startswith("#/$defs/"):
        target = schema_def["$ref"].removeprefix("#/$defs/")
        return _is_object_def(defs[target], defs)
    return False


def _json_equal_strict(left: Any, right: Any) -> bool:
    """Deep JSON equality distinguishing ``bool`` from ``int`` (Python treats ``True == 1``)."""
    if type(left) is bool or type(right) is bool:
        return type(left) is type(right) and left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_json_equal_strict(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_json_equal_strict(a, b) for a, b in zip(left, right, strict=True))
    return bool(left == right)


def _annotation_contains_str(annotation: Any) -> bool:
    """Return True for ``str``, ``Literal[str, ...]``, optional variants, and ``list[str]``."""
    if annotation is str:
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        return _annotation_contains_str(get_args(annotation)[0])
    if origin is Literal:
        return any(isinstance(arg, str) for arg in get_args(annotation))
    if origin in (Union, UnionType):
        return any(
            _annotation_contains_str(arg) for arg in get_args(annotation) if arg is not type(None)
        )
    if origin is list:
        args = get_args(annotation)
        return bool(args) and _annotation_contains_str(args[0])
    return False


def _all_subclasses(cls: type[BaseModel]) -> set[type[BaseModel]]:
    found: set[type[BaseModel]] = set()
    stack = list(cls.__subclasses__())
    while stack:
        sub = stack.pop()
        if sub not in found:
            found.add(sub)
            stack.extend(sub.__subclasses__())
    return found


@pytest.mark.skipif(not SCHEMA_DIR.is_dir(), reason="spec/v2.0/schema absent outside repo checkout")
def test_structural_field_parity_across_all_v2_json_schemas() -> None:
    """Every object ``$def`` in all 3 v2.0 JSON Schemas matches its Pydantic model's fields."""
    distinct_properties: set[str] = set()
    for filename, mapping in _SCHEMA_DEF_TO_MODEL.items():
        raw = json.loads((SCHEMA_DIR / filename).read_text(encoding="utf-8"))
        defs = raw["$defs"]
        object_defs = {
            name
            for name, body in defs.items()
            if _is_object_def(body, defs) and name not in _NON_STRUCT_DEFS[filename]
        }
        assert set(mapping.keys()) == object_defs, f"Unmapped or extra $defs in {filename}"

        for def_name, model_cls in mapping.items():
            schema_props = _collect_schema_properties(defs[def_name], defs)
            model_props = set(model_cls.model_fields.keys())
            assert model_props == schema_props, (
                f"{filename}#/$defs/{def_name} vs {model_cls.__name__}: "
                f"missing={sorted(schema_props - model_props)}, "
                f"extra={sorted(model_props - schema_props)}"
            )
            distinct_properties |= schema_props

    # Sanity check against the full v2.0 schema surface.
    assert len(distinct_properties) >= 150

    # Verify spec field order (IDs / discriminators first) on all paired mixin models (#18).
    assert list(ContentPart.model_fields) == [
        "type",
        "text",
        "reasoning",
        "data",
        "source",
        "action_id",
        "modified_fields",
        "extensions",
    ]
    assert list(ContentPartEvent.model_fields) == list(ContentPart.model_fields)
    assert list(AgentMetadata.model_fields)[0] == "name"
    assert list(AgentMetadataPatch.model_fields) == list(AgentMetadata.model_fields)
    assert list(Action.model_fields)[0] == "action_id"
    assert list(Action.model_fields)[10] == "name"
    assert list(ActionEvent.model_fields) == list(Action.model_fields)
    assert list(Step.model_fields)[0] == "step_id"
    assert list(Step.model_fields)[4] == "source"
    assert list(StepEvent.model_fields) == list(Step.model_fields)
    assert list(Trajectory.model_fields)[0] == "parent_trajectory_id"
    assert list(Trajectory.model_fields)[16] == "agent"
    assert list(ManifestTrajectory.model_fields) == list(Trajectory.model_fields)
    assert list(TrajectoryPatch.model_fields)[0] == "parent_trajectory_id"
    assert list(TrajectoryPatch.model_fields)[10] == "agent"


def test_every_v2_string_field_declares_redaction_role() -> None:
    """Every ``str`` / ``str | None`` / ``list[str]`` field on ``atif.v2`` models carries a Role."""
    models = {
        cls
        for cls in _all_subclasses(WireModel)
        if cls.__module__.startswith("atif.v2.") and not cls.__name__.startswith("_")
    } | {TrajectoryWithSteps, UnknownRecord, HarborV1CompatExtension}
    assert len(models) >= 60

    missing: list[str] = []
    for model_cls in sorted(models, key=lambda c: (c.__module__, c.__name__)):
        for field_name, field_info in model_cls.model_fields.items():
            if not _annotation_contains_str(field_info.annotation):
                continue
            direct_roles = [m for m in field_info.metadata if isinstance(m, Role)]
            resolved = field_role(model_cls, field_name)
            if len(direct_roles) != 1 or resolved is None:
                missing.append(f"{model_cls.__name__}.{field_name}")

    assert missing == [], f"String fields missing direct Role metadata: {missing}"


@pytest.mark.skipif(
    not (SCHEMA_DIR.is_dir() and CONFORMANCE_DIR.is_dir()),
    reason="spec/ or conformance/ absent outside repo checkout",
)
def test_valid_v2_fixtures_and_examples_roundtrip_and_match_json_schema() -> None:
    """Every valid v2 fixture and spec example round-trips cleanly against Draft 2020-12."""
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
    validator = jsonschema.Draft202012Validator(
        record_schema,
        registry=registry,
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )

    fixture_paths = [
        *sorted((CONFORMANCE_DIR / "v2" / "events" / "valid").glob("*/input.atif-e.jsonl")),
        *sorted((CONFORMANCE_DIR / "v2" / "trajectories" / "valid").glob("*/input.atif.jsonl")),
        *sorted(EXAMPLES_DIR.glob("*.jsonl")),
    ]
    assert len(fixture_paths) >= 14

    for path in fixture_paths:
        label = path.relative_to(REPO_ROOT)
        orig_lines = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        # Skip forward-compatibility ATIF-v2.<n> (n > 0) fixtures against pinned v2.0 schemas.
        if orig_lines and orig_lines[0].get("meta", {}).get("schema_version") != "ATIF-v2.0":
            continue

        findings: list[atif.Finding] = []
        doc = atif.load(path, on_finding=findings.append)
        assert findings == [], f"Unexpected findings on valid fixture {label}: {findings}"
        emitted = atif.dumps(doc).decode("utf-8")

        out_lines = [json.loads(line) for line in emitted.splitlines() if line.strip()]

        for idx, rec in enumerate(out_lines, start=1):
            errors = list(validator.iter_errors(rec))
            assert errors == [], f"{label} line {idx}: {[e.message for e in errors]}"

        assert len(out_lines) == len(orig_lines), f"Line count mismatch for {label}"
        for idx, (out_rec, orig_rec) in enumerate(zip(out_lines, orig_lines, strict=True), start=1):
            assert _json_equal_strict(out_rec, orig_rec), (
                f"Round-trip mismatch in {label} line {idx}"
            )

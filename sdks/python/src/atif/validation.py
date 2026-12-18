"""Wire-level streaming validation and canonical rule engine.

``validate()`` operates directly on raw bytes/lines so it observes every wire-level
invariant (line-1 ``meta``, duplicate ``meta``, record ordering, explicit ``null`` values on
typed fields, strict JSON numeric/boolean types without ``protojson`` string coercion,
unknown fields, ``int32``/``int64`` wire ranges, and cross-line lineage/count invariants)
while collecting **all** findings across the document in deterministic
document-position-first order.

``validate_document()`` runs the applicable rule subset over already-loaded
``atif.v1.Trajectory``, ``atif.v2.AtifEventsDocument``, or
``atif.v2.AtifTrajectoriesDocument`` instances.
"""

from __future__ import annotations

import gzip
import io
import json
import math
import re
import sys
import zlib
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, Protocol, TextIO, runtime_checkable

from atif._optional import require_pydantic
from atif.codec import (
    _UTF8_BOM,
    DEFAULT_LIMITS,
    FormatKind,
    ReadLimits,
    _ByteReader,
    _EmptyReader,
    _encode_text_preserving_surrogates,
    _FailingReader,
    _iter_physical_lines,
    _open_source,
    _PrefixedByteReader,
    _raise_if_over_budget,
    _read_bounded_all,
    _read_first_line_for_detect,
    _reject_json_constant,
    _strip_optional_cr,
    _unwrap_compression,
)
from atif.errors import AtifDecodeError, LimitExceededError
from atif.findings import Finding, Severity

require_pydantic("atif.validation")

from pydantic import ValidationError  # noqa: E402
from pydantic_core import PydanticSerializationError  # noqa: E402

from atif.v2.documents import AtifEventsDocument, AtifTrajectoriesDocument  # noqa: E402
from atif.v2.primitives import SHA256_URN_RE, V2_SCHEMA_VERSION_RE, ts_key  # noqa: E402
from atif.v2.records import (  # noqa: E402
    _KNOWN_RECORD_TYPES,
    _RECORD_ADAPTER,
    AtifRecord,
)

if TYPE_CHECKING:
    from atif.v1.trajectory import Trajectory as V1Trajectory

ValidationSource = Path | str | bytes | bytearray | BinaryIO | TextIO | Iterable[bytes | str]
type ValidatableDocument = V1Trajectory | AtifEventsDocument | AtifTrajectoriesDocument

_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MAX_SAFE_FLOAT_INT = 2**53
_MAX_CANONICAL_DEPTH = 64
_MAX_V1_SUBAGENT_DEPTH = 64

_VALID_FORMAT_KINDS: frozenset[str] = frozenset({"v1_trajectory", "v2_events", "v2_trajectories"})
_RECORD_UNION_TAGS: frozenset[str] = _KNOWN_RECORD_TYPES | {"unknown"}

# Reverse-DNS domain (at least two dot-separated labels, e.g. "com.harborframework.v1",
# "com.anthropic.claude-code") or RFC 3986 URI (scheme ":" followed by valid RFC 3986
# URI characters with strict %XX hexadecimal percent-encoding, e.g. "https://example.com/ext",
# "https://example.com/%20", "urn:example:ext").
_EXT_NAMESPACE_RDNS_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+\Z", re.ASCII
)
_EXT_NAMESPACE_URI_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9+.-]*:"
    r"(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?\[\]@!$&'()*+,;=])+"
    r"(?:#(?:%[0-9A-Fa-f]{2}|[A-Za-z0-9\-._~:/?@!$&'()*+,;=])*)?\Z",
    re.ASCII,
)


def _is_valid_extension_namespace(ns: str) -> bool:
    """Return ``True`` iff ``ns`` is a valid reverse-DNS domain or RFC 3986 URI."""
    return bool(_EXT_NAMESPACE_RDNS_RE.match(ns) or _EXT_NAMESPACE_URI_RE.match(ns))


_ALLOWED_EVENTS_BODY: frozenset[str] = frozenset({"event", "extension"})
_ALLOWED_TRAJECTORIES_BODY: frozenset[str] = frozenset(
    {"session", "trajectory", "step", "extension"}
)

# ---------------------------------------------------------------------------
# Closed v2.0 JSON Schema vocabularies (verified against spec/v2.0/schema/*.schema.json)
# ---------------------------------------------------------------------------

_ENUM_DOCUMENT_TYPE: frozenset[str] = frozenset({"events", "trajectories"})
_ENUM_STEP_SOURCE: frozenset[str] = frozenset({"system", "user", "agent"})
_ENUM_ACTION_EXECUTOR: frozenset[str] = frozenset({"client", "environment", "provider", "external"})
_ENUM_CONTENT_PART_TYPE: frozenset[str] = frozenset(
    {"text", "reasoning", "data", "image", "audio", "video", "document", "action"}
)
_ENUM_OUTPUT_CONTENT_PART_TYPE: frozenset[str] = frozenset(
    {"text", "reasoning", "data", "image", "audio", "video", "document"}
)
_ENUM_TRUNCATION_STRATEGY: frozenset[str] = frozenset({"head", "tail", "head_tail"})
_ENUM_FILE_SCOPE: frozenset[str] = frozenset(
    {"workspace", "computer", "memory", "session", "scratch", "artifact"}
)
_ENUM_APPROVAL_DECISION: frozenset[str] = frozenset({"approved", "rejected", "timeout"})
_ENUM_APPROVAL_AUTHORITY: frozenset[str] = frozenset({"user", "agent", "policy"})
_ENUM_SYNTHETIC_CONTEXT_SOURCE: frozenset[str] = frozenset({"system", "environment", "event"})
_ENUM_FILE_WRITE_OPERATION: frozenset[str] = frozenset({"create", "edit", "append"})

_CANONICAL_SEMANTIC_KEYS: tuple[str, ...] = (
    "multi",
    "subagent",
    "message_send",
    "message_read",
    "elicitation",
    "timer",
    "synthetic_context",
    "task_status",
    "task_list",
    "task_stop",
    "shell_command",
    "shell_send_input",
    "script_exec",
    "file_read",
    "file_write",
    "file_search",
    "file_list",
    "file_move",
    "file_delete",
    "search",
    "web_fetch",
    "skill_activate",
    "skill_reference",
    "skill_script",
    "generate_media",
    "extension",
    "resource_discovery",
)
_ENUM_CANONICAL_ACTION_TYPE: frozenset[str] = frozenset((*_CANONICAL_SEMANTIC_KEYS, "mcp_tool"))

_CANONICAL_STRICT_REQUIRED: dict[str, tuple[str, ...]] = {
    "multi": ("actions",),
    "subagent": (),
    "message_send": (),
    "message_read": (),
    "elicitation": ("question",),
    "timer": (),
    "synthetic_context": ("source",),
    "task_status": ("task_id",),
    "task_list": (),
    "task_stop": ("task_id",),
    "shell_command": ("command",),
    "shell_send_input": ("task_id", "input"),
    "script_exec": (),
    "file_read": ("path",),
    "file_write": ("path",),
    "file_search": ("query",),
    "file_list": ("directory",),
    "file_move": ("source", "destination"),
    "file_delete": ("path",),
    "search": ("query",),
    "web_fetch": ("url",),
    "skill_activate": ("skill_name",),
    "skill_reference": ("skill_name", "path"),
    "skill_script": ("skill_name", "script_name"),
    "generate_media": ("modality", "prompt"),
    "extension": ("namespace",),
    "resource_discovery": ("query",),
}

_CONTENT_PART_PAYLOAD_KEYS: tuple[str, ...] = (
    "text",
    "reasoning",
    "data",
    "source",
    "action_id",
)
_OUTPUT_CONTENT_PART_PAYLOAD_KEYS: tuple[str, ...] = (
    "text",
    "reasoning",
    "data",
    "source",
)
_CONTENT_PART_TYPE_TO_PAYLOAD: dict[str, str] = {
    "text": "text",
    "reasoning": "reasoning",
    "data": "data",
    "image": "source",
    "audio": "source",
    "video": "source",
    "document": "source",
    "action": "action_id",
}
_MEDIA_TYPE_PREFIX_BY_PART_TYPE: dict[str, str] = {
    "image": "image/",
    "audio": "audio/",
    "video": "video/",
}

# ---------------------------------------------------------------------------
# Declarative ATIF v2.0 schema specification (for zero-dep strict wire checks)
# ---------------------------------------------------------------------------

FieldKind = Literal[
    "str",
    "int",
    "num",
    "bool",
    "obj",
    "list",
    "json_obj",
    "extensions",
    "modified_fields",
]


@dataclass(frozen=True, slots=True)
class _FieldSpec:
    kind: FieldKind
    min_length: int | None = None
    min_val: int | float | None = None
    max_val: int | float | None = None
    int_bits: Literal[32, 64] | None = None
    enum: frozenset[str] | None = None
    extensible_enum: bool = True
    const: str | None = None
    sha256: bool = False
    timestamp: bool = False
    schema_version: bool = False
    extension_namespace: bool = False
    ref: str | None = None
    item: _FieldSpec | None = None
    min_items: int | None = None
    missing_rule_id: str = "schema-violation"


@dataclass(frozen=True, slots=True)
class _ObjectSpec:
    fields: dict[str, _FieldSpec]
    required: tuple[str, ...] = ()
    special: (
        Literal[
            "blob_reference",
            "field_modification",
            "content_part_strict",
            "content_part_event",
            "output_content_part_strict",
            "output_content_part_event",
            "canonical_strict",
            "canonical_full",
            "canonical_partial",
            "trajectory_event",
            "event_record",
            "step_metrics",
            "final_metrics",
            "granular_usage",
            "session_obj",
            "trajectory_obj",
            "step_obj",
            "action_obj",
        ]
        | None
    ) = None


_S_STR = _FieldSpec("str")
_S_NONEMPTY = _FieldSpec("str", min_length=1)
_S_EXT_NAMESPACE = _FieldSpec("str", min_length=1, extension_namespace=True)
_S_TS = _FieldSpec("str", timestamp=True)
_S_SHA256 = _FieldSpec("str", sha256=True)
_S_BOOL = _FieldSpec("bool")
_S_NUM = _FieldSpec("num")
_S_NUM_NN = _FieldSpec("num", min_val=0)
_S_INT32 = _FieldSpec("int", int_bits=32)
_S_INT32_NN = _FieldSpec("int", min_val=0, int_bits=32)
_S_INT32_POS = _FieldSpec("int", min_val=1, int_bits=32)
_S_INT64 = _FieldSpec("int", int_bits=64)
_S_INT64_NN = _FieldSpec("int", min_val=0, int_bits=64)
_S_INT64_POS = _FieldSpec("int", min_val=1, int_bits=64)
_S_JSON_OBJ = _FieldSpec("json_obj")
_S_EXTENSIONS = _FieldSpec("extensions")
_S_MODIFIED = _FieldSpec("modified_fields")
_S_STR_LIST = _FieldSpec("list", item=_S_STR)
_S_NONEMPTY_LIST = _FieldSpec("list", item=_S_NONEMPTY)
_S_INT64_LIST = _FieldSpec("list", item=_S_INT64)
_S_NUM_LIST = _FieldSpec("list", item=_S_NUM)


def _obj(ref: str) -> _FieldSpec:
    return _FieldSpec("obj", ref=ref)


def _obj_list(ref: str, *, min_items: int | None = None) -> _FieldSpec:
    return _FieldSpec("list", item=_FieldSpec("obj", ref=ref), min_items=min_items)


def _enum(values: frozenset[str], *, extensible: bool = True) -> _FieldSpec:
    return _FieldSpec("str", enum=values, extensible_enum=extensible)


def _const(value: str) -> _FieldSpec:
    return _FieldSpec("str", const=value)


def _build_v2_specs() -> dict[str, _ObjectSpec]:
    content_part_fields: dict[str, _FieldSpec] = {
        "type": _enum(_ENUM_CONTENT_PART_TYPE),
        "text": _S_STR,
        "reasoning": _obj("ReasoningContent"),
        "data": _S_JSON_OBJ,
        "source": _obj("MediaSource"),
        "action_id": _S_NONEMPTY,
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }
    output_content_part_fields: dict[str, _FieldSpec] = {
        "type": _enum(_ENUM_OUTPUT_CONTENT_PART_TYPE),
        "text": _S_STR,
        "reasoning": _obj("ReasoningContent"),
        "data": _S_JSON_OBJ,
        "source": _obj("MediaSource"),
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    agent_fields: dict[str, _FieldSpec] = {
        "name": _S_NONEMPTY,
        "version": _S_STR,
        "role": _S_STR,
        "identifier": _S_NONEMPTY,
        "model": _obj("ModelMetadata"),
        "system_instructions": _S_STR,
        "skills": _obj_list("SkillDefinition"),
        "mcp_servers": _obj_list("McpServerDefinition"),
        "subagents": _obj_list("SubagentDefinition"),
        "tools": _obj_list("ToolDefinition"),
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    trajectory_common: dict[str, _FieldSpec] = {
        "parent_trajectory_id": _S_NONEMPTY,
        "parent_reason": _S_NONEMPTY,
        "parent_event_id": _S_NONEMPTY,
        "parent_action_id": _S_NONEMPTY,
        "parent_step_id": _S_INT32_POS,
        "parent_steps_excluded": _S_BOOL,
        "ancestor_trajectory_ids": _S_NONEMPTY_LIST,
        "child_trajectory_ids": _S_NONEMPTY_LIST,
        "trajectory_depth": _S_INT32_NN,
        "version": _S_STR,
        "title": _S_STR,
        "principal": _obj("Principal"),
        "status": _S_NONEMPTY,
        "error": _obj("ErrorInfo"),
        "start_time": _S_TS,
        "end_time": _S_TS,
        "agent": _obj("AgentMetadata"),
        "environments": _obj_list("EnvironmentDefinition"),
        "step_count": _S_INT32_NN,
        "first_step_id": _S_INT32_POS,
        "final_metrics": _obj("FinalMetrics"),
        "tags": _S_STR_LIST,
        "notes": _S_STR,
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    manifest_trajectory_fields = {**trajectory_common, "agent": _obj("AgentMetadataPatch")}

    trajectory_patch_fields: dict[str, _FieldSpec] = {
        "parent_trajectory_id": _S_NONEMPTY,
        "parent_reason": _S_NONEMPTY,
        "parent_event_id": _S_NONEMPTY,
        "parent_action_id": _S_NONEMPTY,
        "parent_steps_excluded": _S_BOOL,
        "version": _S_STR,
        "title": _S_STR,
        "principal": _obj("Principal"),
        "status": _S_NONEMPTY,
        "error": _obj("ErrorInfo"),
        "agent": _obj("AgentMetadataPatch"),
        "environments": _obj_list("EnvironmentDefinition"),
        "final_metrics": _obj("FinalMetrics"),
        "tags": _S_STR_LIST,
        "notes": _S_STR,
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    action_base: dict[str, _FieldSpec] = {
        "action_id": _S_NONEMPTY,
        "event_ids": _S_NONEMPTY_LIST,
        "type": _S_NONEMPTY,
        "parent_action_id": _S_NONEMPTY,
        "executor": _enum(_ENUM_ACTION_EXECUTOR),
        "environment_name": _S_NONEMPTY,
        "task_id": _S_STR,
        "task_detached": _S_BOOL,
        "errored": _S_BOOL,
        "error": _obj("ErrorInfo"),
        "name": _S_NONEMPTY,
        "uri": _S_NONEMPTY,
        "arguments": _S_JSON_OBJ,
        "approval": _obj("ApprovalInfo"),
        "model": _obj("ModelMetadata"),
        "metrics": _obj("StepMetrics"),
        "start_time": _S_TS,
        "end_time": _S_TS,
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    step_base: dict[str, _FieldSpec] = {
        "step_id": _S_INT32_POS,
        "event_ids": _S_NONEMPTY_LIST,
        "original_trajectory_id": _S_NONEMPTY,
        "original_trajectory_reason": _S_NONEMPTY,
        "source": _enum(_ENUM_STEP_SOURCE),
        "agent_name": _S_NONEMPTY,
        "start_time": _S_TS,
        "end_time": _S_TS,
        "model": _obj("ModelMetadata"),
        "compaction": _obj("CompactionInfo"),
        "citations": _obj_list("Citation"),
        "error": _obj("ErrorInfo"),
        "stop_reason": _S_NONEMPTY,
        "metrics": _obj("StepMetrics"),
        "modified_fields": _S_MODIFIED,
        "extensions": _S_EXTENSIONS,
    }

    canonical_shared: dict[str, _FieldSpec] = {
        "type": _enum(_ENUM_CANONICAL_ACTION_TYPE),
        "reason": _S_STR,
        "mcp": _obj("CanonicalMcpProvenance"),
        "subagent": _obj("CanonicalSubagent"),
        "message_send": _obj("CanonicalMessageSend"),
        "message_read": _obj("CanonicalMessageRead"),
        "elicitation": _obj("CanonicalElicitation"),
        "timer": _obj("CanonicalTimer"),
        "synthetic_context": _obj("CanonicalSyntheticContext"),
        "task_status": _obj("CanonicalTaskStatus"),
        "task_list": _obj("CanonicalTaskList"),
        "task_stop": _obj("CanonicalTaskStop"),
        "shell_command": _obj("CanonicalShellCommand"),
        "shell_send_input": _obj("CanonicalShellSendInput"),
        "script_exec": _obj("CanonicalScriptExec"),
        "file_read": _obj("CanonicalFileRead"),
        "file_write": _obj("CanonicalFileWrite"),
        "file_search": _obj("CanonicalFileSearch"),
        "file_list": _obj("CanonicalFileList"),
        "file_move": _obj("CanonicalFileMove"),
        "file_delete": _obj("CanonicalFileDelete"),
        "search": _obj("CanonicalSearch"),
        "web_fetch": _obj("CanonicalWebFetch"),
        "skill_activate": _obj("CanonicalSkillActivate"),
        "skill_reference": _obj("CanonicalSkillReference"),
        "skill_script": _obj("CanonicalSkillScript"),
        "generate_media": _obj("CanonicalGenerateMedia"),
        "extension": _obj("CanonicalExtension"),
        "resource_discovery": _obj("CanonicalResourceDiscovery"),
        "extensions": _S_EXTENSIONS,
    }

    return {
        # Record envelopes
        "MetaRecord": _ObjectSpec(
            fields={"type": _const("meta"), "meta": _obj("DocumentMeta")},
            required=("type", "meta"),
        ),
        "DocumentMeta": _ObjectSpec(
            fields={
                "schema_version": _FieldSpec(
                    "str", schema_version=True, missing_rule_id="invalid-schema-version"
                ),
                "document_type": _enum(_ENUM_DOCUMENT_TYPE, extensible=False),
                "create_time": _S_TS,
                "manifest": _obj("DocumentManifest"),
                "extensions": _S_EXTENSIONS,
            },
            required=("schema_version", "document_type"),
        ),
        "DocumentManifest": _ObjectSpec(
            fields={
                "sessions": _obj_list("SessionRecord"),
                "trajectories": _obj_list("ManifestTrajectoryRecord"),
            },
        ),
        "SessionRecord": _ObjectSpec(
            fields={
                "type": _const("session"),
                "session_id": _FieldSpec(
                    "str", min_length=1, missing_rule_id="invalid-envelope-id"
                ),
                "session": _obj("Session"),
            },
            required=("type", "session_id", "session"),
        ),
        "Session": _ObjectSpec(
            fields={
                "title": _S_STR,
                "principal": _obj("Principal"),
                "start_time": _S_TS,
                "end_time": _S_TS,
                "final_metrics": _obj("FinalMetrics"),
                "tags": _S_STR_LIST,
                "extensions": _S_EXTENSIONS,
            },
            special="session_obj",
        ),
        "SessionPatch": _ObjectSpec(
            fields={
                "title": _S_STR,
                "principal": _obj("Principal"),
                "tags": _S_STR_LIST,
                "final_metrics": _obj("FinalMetrics"),
                "extensions": _S_EXTENSIONS,
            },
        ),
        "TrajectoryRecord": _ObjectSpec(
            fields={
                "type": _const("trajectory"),
                "session_id": _S_NONEMPTY,
                "trajectory_id": _FieldSpec(
                    "str", min_length=1, missing_rule_id="invalid-envelope-id"
                ),
                "trajectory": _obj("Trajectory"),
            },
            required=("type", "trajectory_id", "trajectory"),
        ),
        "ManifestTrajectoryRecord": _ObjectSpec(
            fields={
                "type": _const("trajectory"),
                "session_id": _S_NONEMPTY,
                "trajectory_id": _FieldSpec(
                    "str", min_length=1, missing_rule_id="invalid-envelope-id"
                ),
                "trajectory": _obj("ManifestTrajectory"),
            },
            required=("type", "trajectory_id", "trajectory"),
        ),
        "Trajectory": _ObjectSpec(
            fields=trajectory_common,
            required=("agent",),
            special="trajectory_obj",
        ),
        "ManifestTrajectory": _ObjectSpec(
            fields=manifest_trajectory_fields,
            special="trajectory_obj",
        ),
        "TrajectoryPatch": _ObjectSpec(
            fields=trajectory_patch_fields,
            special="trajectory_obj",
        ),
        "StepRecord": _ObjectSpec(
            fields={
                "type": _const("step"),
                "session_id": _S_NONEMPTY,
                "trajectory_id": _FieldSpec(
                    "str", min_length=1, missing_rule_id="invalid-envelope-id"
                ),
                "step": _obj("Step"),
            },
            required=("type", "trajectory_id", "step"),
        ),
        "Step": _ObjectSpec(
            fields={
                **step_base,
                "content": _obj_list("ContentPart"),
                "actions": _obj_list("Action"),
            },
            required=("step_id", "source"),
            special="step_obj",
        ),
        "StepEvent": _ObjectSpec(
            fields={
                **step_base,
                "content": _obj_list("ContentPartEvent"),
                "actions": _obj_list("ActionEvent"),
            },
            required=("source",),
            special="step_obj",
        ),
        "Action": _ObjectSpec(
            fields={
                **action_base,
                "output": _obj_list("OutputContentPart"),
                "canonical": _obj("CanonicalActionStrict"),
            },
            required=("action_id", "name"),
            special="action_obj",
        ),
        "ActionEvent": _ObjectSpec(
            fields={
                **action_base,
                "output": _obj_list("OutputContentPartEvent"),
                "canonical": _obj("CanonicalActionPartial"),
            },
            required=("action_id",),
            special="action_obj",
        ),
        "EventRecord": _ObjectSpec(
            fields={
                "type": _const("event"),
                "session_id": _S_NONEMPTY,
                "trajectory_id": _S_NONEMPTY,
                "event": _obj("TrajectoryEvent"),
            },
            required=("type", "event"),
            special="event_record",
        ),
        "TrajectoryEvent": _ObjectSpec(
            fields={
                "event_id": _S_NONEMPTY,
                "branch": _obj("EventBranch"),
                "seq": _S_INT64_POS,
                "timestamp": _S_TS,
                "response_id": _S_NONEMPTY,
                "session": _obj("SessionPatch"),
                "trajectory": _obj("TrajectoryPatch"),
                "step": _obj("StepEvent"),
                "action": _obj("ActionEvent"),
                "extensions": _S_EXTENSIONS,
            },
            required=("event_id", "timestamp"),
            special="trajectory_event",
        ),
        "ExtensionRecord": _ObjectSpec(
            fields={
                "type": _const("extension"),
                "session_id": _S_NONEMPTY,
                "trajectory_id": _S_NONEMPTY,
                "extension": _obj("ExtensionPayload"),
            },
            required=("type", "extension"),
        ),
        # Common definitions
        "Principal": _ObjectSpec(
            fields={
                "identifier": _S_NONEMPTY,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "ErrorInfo": _ObjectSpec(
            fields={
                "code": _S_STR,
                "message": _S_STR,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "BlobReference": _ObjectSpec(
            fields={
                "digest": _S_SHA256,
                "uri": _S_NONEMPTY,
                "media_type": _S_NONEMPTY,
                "size_bytes": _S_INT64_NN,
                "filename": _S_STR,
            },
            required=("media_type",),
            special="blob_reference",
        ),
        "TruncationInfo": _ObjectSpec(
            fields={
                "original_bytes": _S_INT64_NN,
                "strategy": _enum(_ENUM_TRUNCATION_STRATEGY),
                "blob": _obj("BlobReference"),
                "extensions": _S_EXTENSIONS,
            },
        ),
        "RedactionInfo": _ObjectSpec(
            fields={
                "strategy": _S_NONEMPTY,
                "reason": _S_NONEMPTY,
                "code": _S_STR,
                "count": _S_INT32_POS,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "FieldModification": _ObjectSpec(
            fields={
                "truncation": _obj("TruncationInfo"),
                "redactions": _obj_list("RedactionInfo", min_items=1),
                "extensions": _S_EXTENSIONS,
            },
            special="field_modification",
        ),
        "MediaSource": _ObjectSpec(
            fields={
                "digest": _S_SHA256,
                "uri": _S_NONEMPTY,
                "media_type": _S_NONEMPTY,
                "size_bytes": _S_INT64_NN,
                "filename": _S_STR,
                "duration_sec": _S_NUM_NN,
            },
            required=("media_type",),
            special="blob_reference",
        ),
        "ReasoningContent": _ObjectSpec(
            fields={"text": _S_STR, "summarized": _S_BOOL, "signature": _S_STR},
        ),
        "ContentPart": _ObjectSpec(
            fields=content_part_fields,
            special="content_part_strict",
        ),
        "ContentPartEvent": _ObjectSpec(
            fields=content_part_fields,
            special="content_part_event",
        ),
        "OutputContentPart": _ObjectSpec(
            fields=output_content_part_fields,
            special="output_content_part_strict",
        ),
        "OutputContentPartEvent": _ObjectSpec(
            fields=output_content_part_fields,
            special="output_content_part_event",
        ),
        "Citation": _ObjectSpec(
            fields={
                "uri": _S_STR,
                "title": _S_STR,
                "cited_text": _S_STR,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "CompactionInfo": _ObjectSpec(
            fields={
                "trigger": _S_NONEMPTY,
                "boundary": _S_NONEMPTY,
                "event_id_start": _S_STR,
                "event_id_end": _S_STR,
                "step_id_start": _S_INT32_POS,
                "step_id_end": _S_INT32_POS,
                "summary": _S_STR,
                "tokens_before": _S_INT64_NN,
                "tokens_after": _S_INT64_NN,
                "compaction_trajectory_id": _S_STR,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "GranularTokenUsage": _ObjectSpec(
            fields={
                "model_name": _S_STR,
                "modality": _S_NONEMPTY,
                "input_tokens": _S_INT64_NN,
                "output_tokens": _S_INT64_NN,
                "cache_read_tokens": _S_INT64_NN,
                "cache_write_tokens": _S_INT64_NN,
                "reasoning_tokens": _S_INT64_NN,
                "cost_usd": _S_NUM_NN,
            },
            special="granular_usage",
        ),
        "StepMetrics": _ObjectSpec(
            fields={
                "input_tokens": _S_INT64_NN,
                "output_tokens": _S_INT64_NN,
                "cache_read_tokens": _S_INT64_NN,
                "cache_write_tokens": _S_INT64_NN,
                "reasoning_tokens": _S_INT64_NN,
                "cost_usd": _S_NUM_NN,
                "cost_source": _S_NONEMPTY,
                "retry_count": _S_INT32_NN,
                "time_to_first_token_ms": _S_NUM_NN,
                "duration_ms": _S_NUM_NN,
                "response_id": _S_STR,
                "prompt_token_ids": _S_INT64_LIST,
                "completion_token_ids": _S_INT64_LIST,
                "logprobs": _S_NUM_LIST,
                "granular": _obj_list("GranularTokenUsage"),
                "extensions": _S_EXTENSIONS,
            },
            special="step_metrics",
        ),
        "FinalMetrics": _ObjectSpec(
            fields={
                "total_input_tokens": _S_INT64_NN,
                "total_output_tokens": _S_INT64_NN,
                "total_cache_read_tokens": _S_INT64_NN,
                "total_cache_write_tokens": _S_INT64_NN,
                "total_reasoning_tokens": _S_INT64_NN,
                "total_cost_usd": _S_NUM_NN,
                "cost_source": _S_NONEMPTY,
                "total_steps": _S_INT32_NN,
                "total_llm_calls": _S_INT32_NN,
                "total_duration_ms": _S_NUM_NN,
                "granular": _obj_list("GranularTokenUsage"),
                "extensions": _S_EXTENSIONS,
            },
            special="final_metrics",
        ),
        "ModelMetadata": _ObjectSpec(
            fields={
                "name": _S_STR,
                "provider": _S_STR,
                "version": _S_STR,
                "reasoning_effort": _S_STR,
                "reasoning_budget": _S_NUM_NN,
                "context_window_tokens": _S_INT64_NN,
                "supported_modalities": _S_NONEMPTY_LIST,
                "parameters": _S_JSON_OBJ,
                "identifier": _S_NONEMPTY,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "SkillDefinition": _ObjectSpec(
            fields={
                "name": _S_NONEMPTY,
                "description": _S_STR,
                "version": _S_STR,
                "uri": _S_STR,
                "identifier": _S_NONEMPTY,
                "type": _S_STR,
                "source": _obj("BlobReference"),
                "extensions": _S_EXTENSIONS,
            },
            required=("name",),
        ),
        "McpServerDefinition": _ObjectSpec(
            fields={
                "name": _S_NONEMPTY,
                "transport": _S_STR,
                "uri": _S_STR,
                "command": _S_STR,
                "args": _S_STR_LIST,
                "version": _S_STR,
                "identifier": _S_NONEMPTY,
                "tools": _S_STR_LIST,
                "extensions": _S_EXTENSIONS,
            },
            required=("name",),
        ),
        "SubagentDefinition": _ObjectSpec(
            fields={
                "name": _S_NONEMPTY,
                "description": _S_STR,
                "model_name": _S_STR,
                "system_instructions": _S_STR,
                "allowed_tools": _S_STR_LIST,
                "identifier": _S_NONEMPTY,
                "modified_fields": _S_MODIFIED,
                "extensions": _S_EXTENSIONS,
            },
            required=("name",),
        ),
        "ToolDefinition": _ObjectSpec(
            fields={
                "name": _S_NONEMPTY,
                "title": _S_STR,
                "description": _S_STR,
                "input_schema": _S_JSON_OBJ,
                "output_schema": _S_JSON_OBJ,
                "annotations": _S_JSON_OBJ,
                "executor": _enum(_ENUM_ACTION_EXECUTOR),
                "mcp_server": _S_STR,
                "identifier": _S_NONEMPTY,
                "extensions": _S_EXTENSIONS,
            },
            required=("name",),
        ),
        "AgentMetadata": _ObjectSpec(fields=agent_fields, required=("name",)),
        "AgentMetadataPatch": _ObjectSpec(fields=agent_fields),
        "SandboxMetadata": _ObjectSpec(
            fields={
                "type": _S_STR,
                "image": _S_STR,
                "network_restricted": _S_BOOL,
                "filesystem_restricted": _S_BOOL,
                "writable_roots": _S_STR_LIST,
                "approval_mode": _S_STR,
                "extensions": _S_EXTENSIONS,
            },
        ),
        "VcsMetadata": _ObjectSpec(
            fields={
                "system": _S_STR,
                "repo_uri": _S_STR,
                "root_dir": _S_STR,
                "branch": _S_STR,
                "commit": _S_STR,
                "dirty": _S_BOOL,
                "diff": _obj("BlobReference"),
                "extensions": _S_EXTENSIONS,
            },
        ),
        "EnvironmentDefinition": _ObjectSpec(
            fields={
                "name": _S_NONEMPTY,
                "os": _S_STR,
                "os_version": _S_STR,
                "arch": _S_STR,
                "cwd": _S_STR,
                "shell": _S_STR,
                "identifier": _S_NONEMPTY,
                "sandbox": _obj("SandboxMetadata"),
                "vcs": _obj("VcsMetadata"),
                "extensions": _S_EXTENSIONS,
            },
        ),
        "ApprovalInfo": _ObjectSpec(
            fields={
                "decision": _enum(_ENUM_APPROVAL_DECISION),
                "authority": _enum(_ENUM_APPROVAL_AUTHORITY),
                "reason": _S_STR,
                "reviewer": _S_STR,
                "decision_time": _S_TS,
                "extensions": _S_EXTENSIONS,
            },
            required=("decision", "authority"),
        ),
        "EventBranch": _ObjectSpec(
            fields={"after_event_id": _S_NONEMPTY, "reason": _S_NONEMPTY},
        ),
        "ExtensionPayload": _ObjectSpec(
            fields={"namespace": _S_EXT_NAMESPACE, "data": _S_JSON_OBJ},
            required=("namespace", "data"),
        ),
        # Canonical action models
        "CanonicalActionStrict": _ObjectSpec(
            fields={**canonical_shared, "multi": _obj("CanonicalMultiActionStrict")},
            special="canonical_strict",
        ),
        "CanonicalAction": _ObjectSpec(
            fields={**canonical_shared, "multi": _obj("CanonicalMultiAction")},
            special="canonical_full",
        ),
        "CanonicalActionPartial": _ObjectSpec(
            fields={**canonical_shared, "multi": _obj("CanonicalMultiActionPartial")},
            special="canonical_partial",
        ),
        "CanonicalMultiActionStrict": _ObjectSpec(
            fields={"actions": _obj_list("CanonicalActionStrict")},
        ),
        "CanonicalMultiAction": _ObjectSpec(
            fields={"actions": _obj_list("CanonicalAction")},
        ),
        "CanonicalMultiActionPartial": _ObjectSpec(
            fields={"actions": _obj_list("CanonicalAction")},
        ),
        "CanonicalMcpProvenance": _ObjectSpec(
            fields={
                "server_name": _S_NONEMPTY,
                "server_identifier": _S_NONEMPTY,
                "tool_name": _S_NONEMPTY,
            },
            required=("server_name", "tool_name"),
        ),
        "MessageParticipant": _ObjectSpec(
            fields={"name": _S_STR, "trajectory_id": _S_STR, "identifier": _S_NONEMPTY},
        ),
        "CanonicalSubagent": _ObjectSpec(
            fields={
                "trajectory_id": _S_STR,
                "uri": _S_STR,
                "agent_name": _S_STR,
                "agent_identifier": _S_NONEMPTY,
                "prompt": _S_STR,
                "usage": _obj("FinalMetrics"),
            },
        ),
        "CanonicalMessageSend": _ObjectSpec(
            fields={
                "sender": _obj("MessageParticipant"),
                "recipients": _obj_list("MessageParticipant"),
                "broadcast": _S_BOOL,
                "task_id": _S_STR,
                "channel_id": _S_STR,
                "thread_id": _S_STR,
                "message_id": _S_STR,
                "message": _S_STR,
            },
        ),
        "CanonicalMessageRead": _ObjectSpec(
            fields={
                "channel_id": _S_STR,
                "thread_id": _S_STR,
                "message_ids": _S_STR_LIST,
                "senders": _obj_list("MessageParticipant"),
                "wait": _S_BOOL,
            },
        ),
        "CanonicalElicitation": _ObjectSpec(
            fields={
                "question": _S_STR,
                "choices": _S_STR_LIST,
                "requested_schema": _S_JSON_OBJ,
            },
        ),
        "CanonicalTimer": _ObjectSpec(
            fields={
                "duration_sec": _S_NUM_NN,
                "cron_expression": _S_STR,
                "expire_time": _S_TS,
                "prompt": _S_STR,
            },
        ),
        "CanonicalSyntheticContext": _ObjectSpec(
            fields={"source": _enum(_ENUM_SYNTHETIC_CONTEXT_SOURCE)},
        ),
        "CanonicalTaskStatus": _ObjectSpec(
            fields={
                "task_id": _S_NONEMPTY,
                "wait": _S_BOOL,
                "wait_timeout_sec": _S_NUM_NN,
            },
        ),
        "CanonicalTaskList": _ObjectSpec(
            fields={"task_type": _S_STR, "include_completed": _S_BOOL},
        ),
        "CanonicalTaskStop": _ObjectSpec(
            fields={"task_id": _S_NONEMPTY, "signal": _S_STR, "reason": _S_STR},
        ),
        "CanonicalShellCommand": _ObjectSpec(
            fields={
                "task_id": _S_STR,
                "cwd": _S_STR,
                "command": _S_STR,
                "exit_code": _S_INT32,
                "timeout_sec": _S_NUM_NN,
            },
        ),
        "CanonicalShellSendInput": _ObjectSpec(
            fields={"task_id": _S_NONEMPTY, "input": _S_STR},
        ),
        "CanonicalScriptExec": _ObjectSpec(
            fields={
                "pid": _S_STR,
                "language": _S_STR,
                "path": _S_STR,
                "source": _S_STR,
                "arguments": _S_STR_LIST,
                "exit_code": _S_INT32,
            },
        ),
        "CanonicalFileRead": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "path": _S_NONEMPTY,
                "line_start": _S_INT32_POS,
                "line_end": _S_INT32_POS,
                "digest": _S_SHA256,
            },
        ),
        "CanonicalFileWrite": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "path": _S_NONEMPTY,
                "operation": _enum(_ENUM_FILE_WRITE_OPERATION),
                "diff": _S_STR,
                "lines_added": _S_INT32_NN,
                "lines_deleted": _S_INT32_NN,
                "before_digest": _S_SHA256,
                "after_digest": _S_SHA256,
            },
        ),
        "CanonicalFileSearch": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "query": _S_STR,
                "directory": _S_STR,
                "file_extensions": _S_STR_LIST,
            },
        ),
        "CanonicalFileList": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "directory": _S_NONEMPTY,
                "glob_pattern": _S_STR,
                "recurse": _S_BOOL,
            },
        ),
        "CanonicalFileMove": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "source": _S_NONEMPTY,
                "destination": _S_NONEMPTY,
            },
        ),
        "CanonicalFileDelete": _ObjectSpec(
            fields={
                "scope": _enum(_ENUM_FILE_SCOPE),
                "path": _S_NONEMPTY,
                "recurse": _S_BOOL,
                "before_digest": _S_SHA256,
            },
        ),
        "CanonicalSearch": _ObjectSpec(
            fields={"query": _S_STR, "source": _S_STR},
        ),
        "CanonicalWebFetch": _ObjectSpec(
            fields={
                "method": _S_STR,
                "url": _S_NONEMPTY,
                "headers": _S_JSON_OBJ,
                "request_body": _S_STR,
                "response_status": _FieldSpec("int", min_val=100, max_val=599, int_bits=32),
            },
        ),
        "CanonicalSkillActivate": _ObjectSpec(
            fields={
                "skill_name": _S_NONEMPTY,
                "skill_identifier": _S_NONEMPTY,
                "prompt": _S_STR,
            },
        ),
        "CanonicalSkillReference": _ObjectSpec(
            fields={
                "skill_name": _S_NONEMPTY,
                "skill_identifier": _S_NONEMPTY,
                "path": _S_NONEMPTY,
            },
        ),
        "CanonicalSkillScript": _ObjectSpec(
            fields={
                "skill_name": _S_NONEMPTY,
                "skill_identifier": _S_NONEMPTY,
                "script_name": _S_NONEMPTY,
                "arguments": _S_STR_LIST,
                "cwd": _S_STR,
            },
        ),
        "CanonicalGenerateMedia": _ObjectSpec(
            fields={
                "modality": _S_NONEMPTY,
                "prompt": _S_STR,
                "model": _obj("ModelMetadata"),
                "candidate_count": _S_INT32_POS,
            },
        ),
        "CanonicalExtension": _ObjectSpec(
            fields={"namespace": _S_NONEMPTY, "data": _S_JSON_OBJ},
        ),
        "CanonicalResourceDiscovery": _ObjectSpec(
            fields={"query": _S_STR, "types": _S_STR_LIST},
        ),
    }


_V2_SPECS: dict[str, _ObjectSpec] = _build_v2_specs()
_RECORD_TYPE_TO_SPEC: dict[str, str] = {
    "meta": "MetaRecord",
    "event": "EventRecord",
    "session": "SessionRecord",
    "trajectory": "TrajectoryRecord",
    "step": "StepRecord",
    "extension": "ExtensionRecord",
}


# ---------------------------------------------------------------------------
# Public Rule protocol & bounded-memory ValidationContext
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TrajectoryState:
    """Bounded per-trajectory tracking state retained across streaming validation."""

    line: int | None
    session_id: str | None
    step_count: int | None
    first_step_id: int | None
    parent_steps_excluded: bool | None
    parent_trajectory_id: str | None = None
    parent_step_id: int | None = None
    actual_first_step_id: int | None = None
    first_step_line: int | None = None
    step_ids_contiguous: bool = True
    contiguous_last_step_id: int | None = None
    last_step_id: int | None = None
    last_step_start_time: str | None = None
    serialized_steps: int = 0
    seen_action_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _EventStepSnapshot:
    """Immutable per-event snapshot enabling O(1) linear steps and accurate branch rewinds."""

    parent_event_id: str | None
    current_step_token: int | None
    current_step_source: str | None
    current_step_response_id: str | None
    current_step_has_stop_reason: bool
    current_step_observed: bool
    last_agent_step_token: int | None = None
    added_actions: tuple[tuple[str, int], ...] = ()
    added_response: tuple[str, int] | None = None
    added_action_refs: tuple[tuple[int | None, int, str, str], ...] = ()


@dataclass(slots=True)
class _EventTrajectoryState:
    """Bounded per-trajectory R2/R5/R7/R9 step-coalescing tracker for ``events`` streams."""

    action_owner_step: dict[str, int] = field(default_factory=dict)
    step_declared_actions: dict[int, set[str]] = field(default_factory=dict)
    response_id_to_step: dict[str, int] = field(default_factory=dict)
    pending_action_refs: list[tuple[int | None, int, str, str]] = field(default_factory=list)
    frozen_unresolved_refs: list[tuple[int | None, str, str]] = field(default_factory=list)
    next_step_token: int = 1
    current_step_token: int | None = None
    current_step_source: str | None = None
    current_step_response_id: str | None = None
    current_step_has_stop_reason: bool = False
    current_step_observed: bool = False
    last_agent_step_token: int | None = None
    head_event_id: str | None = None
    snapshots: dict[str, _EventStepSnapshot] = field(default_factory=dict)
    displaced_tips: list[str] = field(default_factory=list)
    action_decl_event: dict[str, tuple[str, int]] = field(default_factory=dict)


@dataclass(slots=True)
class ValidationContext:
    """Shared bounded-memory validation state passed to every :class:`Rule`."""

    format: FormatKind | None = None
    expected_format: FormatKind | None = None
    document_type: str | None = None
    schema_version: str | None = None
    known_version: bool = True
    seen_meta: bool = False
    record_count: int = 0
    seen_sessions: set[str] = field(default_factory=set)
    trajectories_seen_for_session: set[str] = field(default_factory=set)
    seen_trajectories: dict[str, TrajectoryState] = field(default_factory=dict)
    parent_edges: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    seen_events: dict[str, set[str]] = field(default_factory=dict)
    branchable_events: dict[str, set[str]] = field(default_factory=dict)
    last_event_seq: int | None = None
    event_trajectories: dict[str, _EventTrajectoryState] = field(default_factory=dict)
    event_all_action_ids: dict[str, set[str]] = field(default_factory=dict)
    pending_event_action_refs: dict[str, list[tuple[int | None, int, str, str]]] = field(
        default_factory=dict
    )


@runtime_checkable
class Rule(Protocol):
    """Streaming validation rule protocol executed per record and once at EOF.

    Note:
        Built-in rule objects returned by :func:`default_rules` are metadata/ID handles
        orchestrated by the wire validation engine. Filtering them by ``rule.id`` disables
        the corresponding built-in check; wrapping ``check_record`` or ``finish`` on a
        built-in handle is a no-op. Custom user classes implementing this protocol are
        invoked directly for every parsed :data:`~atif.v2.records.AtifRecord` and at EOF.
    """

    @property
    def id(self) -> str:
        """Stable rule identifier (e.g. ``non-inclusive-tokens`` or ``CUSTOM001``)."""
        ...

    @property
    def description(self) -> str:
        """Short human-readable summary of the invariant checked by this rule."""
        ...

    def check_record(
        self, ctx: ValidationContext, line: int, record: AtifRecord
    ) -> Iterable[Finding]:
        """Inspect one parsed ATIF v2 record and yield zero or more findings."""
        ...

    def finish(self, ctx: ValidationContext) -> Iterable[Finding]:
        """Run end-of-document invariants after all records have been processed."""
        ...


@dataclass(frozen=True, slots=True)
class _BuiltinRule:
    """Metadata descriptor for a built-in rule orchestrated by the wire engine."""

    id: str
    description: str

    def check_record(
        self, ctx: ValidationContext, line: int, record: AtifRecord
    ) -> Iterable[Finding]:
        return ()

    def finish(self, ctx: ValidationContext) -> Iterable[Finding]:
        return ()


_DEFAULT_RULE_SPECS: tuple[tuple[str, str], ...] = (
    (
        "invalid-document-framing",
        "Document must be non-empty and every record must be a JSON object.",
    ),
    (
        "invalid-json",
        "Input must be valid UTF-8 RFC 8259 JSON without non-finite floats or cycles.",
    ),
    (
        "invalid-meta-header",
        "Line 1 must be a 'meta' record and duplicate 'meta' records are forbidden.",
    ),
    ("invalid-schema-version", "meta.schema_version must match ATIF-v2.<minor>."),
    ("invalid-record-type", "Record type must be recognized and allowed for meta.document_type."),
    (
        "unknown-field",
        "Unknown fields are errors on ATIF-v2.0 and informational on newer ATIF-v2.x.",
    ),
    (
        "schema-violation",
        "Records must satisfy strict JSON Schema types, bounds, formats, and non-nulls.",
    ),
    ("invalid-envelope-id", "Record envelope session_id / trajectory_id constraints must hold."),
    (
        "duplicate-record-id",
        "trajectory_id (and session_id on session records) must be unique per document.",
    ),
    ("duplicate-action-id", "action_id declarations must be unique within a trajectory."),
    (
        "unresolved-action-ref",
        "Action ContentPart action_id references must resolve to a declared Action.",
    ),
    (
        "invalid-environment-name",
        "environments[].name is required when >1 environment is declared and must be unique.",
    ),
    (
        "invalid-branch",
        "event.branch must not pair with action/session/trajectory and must target an earlier "
        "step/action/branch event.",
    ),
    (
        "duplicate-event-id",
        "Duplicate [trajectory_id, event_id] in an events stream (deduplicated in Phase 1).",
    ),
    (
        "session-after-trajectory",
        "session records must precede all trajectory records for that session_id.",
    ),
    ("step-before-trajectory", "step records must appear after their parent trajectory record."),
    (
        "non-contiguous-step-id",
        "step_id values must start at first_step_id (or 1) and increment contiguously by +1.",
    ),
    (
        "step-count-mismatch",
        "first_step_id must be omitted when step_count == 0 and step_count must match serialized "
        "steps.",
    ),
    (
        "missing-delta-parent",
        "parent_steps_excluded=true requires an earlier in-file parent_trajectory_id.",
    ),
    ("lineage-cycle", "parent_trajectory_id lineage edges must form an acyclic DAG."),
    (
        "non-inclusive-tokens",
        "Token accounting must be inclusive (cache_read/cache_write require input_tokens >= "
        "cache_read + cache_write; reasoning_tokens requires output_tokens >= reasoning_tokens).",
    ),
    (
        "integer-out-of-range",
        "Integer values must fit within their atif.proto int32 or int64 wire ranges.",
    ),
    ("invalid-sha256-urn", "Sha256Urn digest fields must match ^urn:sha256:[0-9a-f]{64}."),
    ("unknown-enum-value", "Closed vocabulary fields must match the allowed schema enum values."),
    (
        "invalid-content-part",
        "ContentPart must carry one payload matching type (and media_type prefix).",
    ),
    (
        "invalid-canonical-action",
        "CanonicalAction must carry one variant matching type and strict required fields in "
        "trajectories.",
    ),
    (
        "chronology-inversion",
        "Timestamps should satisfy start_time <= end_time and non-decreasing step start_time.",
    ),
    ("v1-invalid-schema-version", "ATIF v1.x schema_version must be ATIF-v1.0 through ATIF-v1.8."),
    (
        "v1-invalid-session-id",
        "ATIF v1.x session_id is required non-empty in <= v1.6 and must be a string.",
    ),
    (
        "v1-invalid-trajectory",
        "ATIF v1.x agent, top-level structural fields, and extra='forbid' must hold.",
    ),
    (
        "v1-invalid-step",
        "ATIF v1.x steps must be non-empty with sequential step_id 1..N and valid step fields.",
    ),
    (
        "v1-invalid-content-part",
        "ATIF v1.x ContentPart / ImageSource / AudioSource constraints and version gates must "
        "hold.",
    ),
    (
        "v1-invalid-llm-call-count",
        "ATIF v1.x llm_call_count must be a non-negative int and 0 forbids "
        "metrics/reasoning_content.",
    ),
    (
        "v1-invalid-tool-or-observation",
        "ATIF v1.x tool_calls and observation.results (including source_call_id lookup) must be "
        "valid.",
    ),
    (
        "v1-invalid-subagent-ref",
        "ATIF v1.x subagent_trajectory_ref and embedded subagent_trajectories must resolve "
        "uniquely.",
    ),
)

_BUILTIN_RULE_IDS: frozenset[str] = frozenset(rule_id for rule_id, _ in _DEFAULT_RULE_SPECS)


def default_rules() -> list[Rule]:
    """Return a fresh list of all 35 built-in validation rules."""
    return [_BuiltinRule(rule_id, desc) for rule_id, desc in _DEFAULT_RULE_SPECS]


# ---------------------------------------------------------------------------
# Path formatting & finding ordering helpers
# ---------------------------------------------------------------------------


def _join_path(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else key


def _format_pydantic_loc(loc: tuple[int | str, ...]) -> str:
    """Format a Pydantic error location while stripping the leading AtifRecord union tag."""
    parts = list(loc)
    if parts and isinstance(parts[0], str) and parts[0] in _RECORD_UNION_TAGS:
        parts = parts[1:]
    out = ""
    for item in parts:
        if isinstance(item, int):
            out = f"{out}[{item}]"
        elif out:
            out = f"{out}.{item}"
        else:
            out = item
    return out


def _sort_findings(findings: list[Finding]) -> list[Finding]:
    """Sort findings deterministically in document-position-first order."""
    return sorted(
        findings,
        key=lambda f: (
            f.line if f.line is not None else sys.maxsize,
            f.rule_id,
            f.field_path or "",
            f.message,
        ),
    )


def _check_freeform_finite(
    root: Any,
    *,
    path: str,
    line: int | None,
    trajectory_id: str | None,
    step_id: int | None,
    action_id: str | None,
    emit: _Emitter,
) -> None:
    """Iteratively reject non-finite floats inside opaque JsonObject / Extensions dicts."""
    stack: list[tuple[Any, str]] = [(root, path)]
    while stack:
        current, cur_path = stack.pop()
        cur_type = type(current)
        if cur_type is float:
            if not math.isfinite(current):
                emit(
                    "invalid-json",
                    Severity.ERROR,
                    f"Non-finite or overflowed float {current!r} is not permitted.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=cur_path,
                )
        elif cur_type is dict:
            for k, v in current.items():
                stack.append((v, _join_path(cur_path, str(k))))
        elif cur_type is list:
            for idx, v in enumerate(current):
                stack.append((v, f"{cur_path}[{idx}]"))


class _Emitter:
    """Collects findings for active rule IDs (always allowing framing/JSON errors)."""

    __slots__ = ("active_ids", "findings")

    def __init__(self, active_ids: frozenset[str]) -> None:
        self.active_ids = active_ids
        self.findings: list[Finding] = []

    def __call__(
        self,
        rule_id: str,
        severity: Severity,
        message: str,
        *,
        line: int | None = None,
        trajectory_id: str | None = None,
        step_id: int | None = None,
        action_id: str | None = None,
        field_path: str | None = None,
    ) -> None:
        if rule_id in self.active_ids or rule_id in ("invalid-document-framing", "invalid-json"):
            self.findings.append(
                Finding(
                    rule_id=rule_id,
                    severity=severity,
                    message=message,
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=field_path,
                )
            )


def _as_exact_int(value: Any) -> int | None:
    """Return ``int`` when ``value`` is a strict JSON integer within safe precision, else None."""
    if type(value) is int:
        return value
    if (
        type(value) is float
        and math.isfinite(value)
        and value.is_integer()
        and abs(value) < _MAX_SAFE_FLOAT_INT
    ):
        return int(value)
    return None


def _check_token_inclusivity(
    obj: dict[str, Any],
    *,
    prefix: str,
    input_key: str,
    output_key: str,
    cache_read_key: str,
    cache_write_key: str,
    reasoning_key: str,
    line: int | None,
    trajectory_id: str | None,
    step_id: int | None,
    action_id: str | None,
    emit: _Emitter,
) -> None:
    inp = _as_exact_int(obj.get(input_key))
    cr = _as_exact_int(obj.get(cache_read_key))
    cw = _as_exact_int(obj.get(cache_write_key))
    has_cache = obj.get(cache_read_key) is not None or obj.get(cache_write_key) is not None
    if has_cache and obj.get(input_key) is None:
        emit(
            "non-inclusive-tokens",
            Severity.ERROR,
            f"{input_key} is required when {cache_read_key} or {cache_write_key} is set.",
            line=line,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=_join_path(prefix, input_key),
        )
    elif inp is not None and inp >= 0:
        cache_sum = (cr if cr is not None and cr >= 0 else 0) + (
            cw if cw is not None and cw >= 0 else 0
        )
        if (cr is not None or cw is not None) and inp < cache_sum:
            emit(
                "non-inclusive-tokens",
                Severity.ERROR,
                f"{input_key} ({inp}) must be >= {cache_read_key} + {cache_write_key} "
                f"({cache_sum}).",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=_join_path(prefix, input_key),
            )
    out = _as_exact_int(obj.get(output_key))
    reas = _as_exact_int(obj.get(reasoning_key))
    if obj.get(reasoning_key) is not None and obj.get(output_key) is None:
        emit(
            "non-inclusive-tokens",
            Severity.ERROR,
            f"{output_key} is required when {reasoning_key} is set.",
            line=line,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=_join_path(prefix, output_key),
        )
    elif out is not None and reas is not None and out >= 0 and reas >= 0 and out < reas:
        emit(
            "non-inclusive-tokens",
            Severity.ERROR,
            f"{output_key} ({out}) must be >= {reasoning_key} ({reas}).",
            line=line,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=_join_path(prefix, output_key),
        )


def _check_time_order(
    start: Any,
    end: Any,
    *,
    end_path: str,
    label: str,
    line: int | None,
    trajectory_id: str | None,
    step_id: int | None,
    action_id: str | None,
    emit: _Emitter,
) -> None:
    if type(start) is not str or type(end) is not str:
        return
    try:
        start_ns = ts_key(start)
        end_ns = ts_key(end)
    except ValueError:
        return
    if start_ns > end_ns:
        emit(
            "chronology-inversion",
            Severity.WARNING,
            f"{label}: start_time ({start!r}) is after end_time ({end!r}).",
            line=line,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=end_path,
        )


def _check_environments(
    envs: Any,
    *,
    path: str,
    line: int | None,
    trajectory_id: str | None,
    emit: _Emitter,
) -> None:
    if type(envs) is not list:
        return
    multi = len(envs) > 1
    seen_names: set[str] = set()
    for idx, env in enumerate(envs):
        if type(env) is not dict:
            continue
        name = env.get("name")
        if multi and (type(name) is not str or len(name) == 0):
            emit(
                "invalid-environment-name",
                Severity.ERROR,
                f"environments[{idx}].name is required when more than one environment is declared.",
                line=line,
                trajectory_id=trajectory_id,
                field_path=f"{path}[{idx}].name",
            )
        elif type(name) is str and len(name) > 0:
            if name in seen_names:
                emit(
                    "invalid-environment-name",
                    Severity.ERROR,
                    f"Duplicate environment name {name!r} in environments array.",
                    line=line,
                    trajectory_id=trajectory_id,
                    field_path=f"{path}[{idx}].name",
                )
            else:
                seen_names.add(name)


def _validate_scalar_field(
    value: Any,
    spec: _FieldSpec,
    *,
    known_version: bool,
    path: str,
    line: int | None,
    trajectory_id: str | None,
    step_id: int | None,
    action_id: str | None,
    emit: _Emitter,
) -> None:
    if value is None:
        rule_id = "invalid-schema-version" if spec.schema_version else "schema-violation"
        emit(
            rule_id,
            Severity.ERROR,
            f"Explicit null is not allowed for typed field {path!r}.",
            line=line,
            trajectory_id=trajectory_id,
            step_id=step_id,
            action_id=action_id,
            field_path=path,
        )
        return

    kind = spec.kind
    vtype = type(value)

    if kind == "str":
        if vtype is not str:
            rule_id = "invalid-schema-version" if spec.schema_version else "schema-violation"
            emit(
                rule_id,
                Severity.ERROR,
                f"Expected string at {path!r}, got {vtype.__name__}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if spec.schema_version:
            if not V2_SCHEMA_VERSION_RE.match(value):
                emit(
                    "invalid-schema-version",
                    Severity.ERROR,
                    f"Invalid ATIF v2 meta.schema_version {value!r}; expected 'ATIF-v2.<minor>'.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
            return
        if spec.const is not None and value != spec.const:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Expected constant {spec.const!r} at {path!r}, got {value!r}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if spec.sha256:
            if not SHA256_URN_RE.match(value):
                emit(
                    "invalid-sha256-urn",
                    Severity.ERROR,
                    f"Malformed Sha256Urn digest {value!r}; expected "
                    "'urn:sha256:<64-lowercase-hex>'.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
            return
        if spec.timestamp:
            try:
                ts_key(value)
            except ValueError as exc:
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    f"Invalid RFC 3339 timestamp at {path!r}: {exc}",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
            return
        if spec.enum is not None:
            if value not in spec.enum:
                allowed = ", ".join(sorted(spec.enum))
                severity = (
                    Severity.ERROR if (known_version or not spec.extensible_enum) else Severity.INFO
                )
                emit(
                    "unknown-enum-value",
                    severity,
                    f"Invalid value {value!r} at {path!r}; expected one of: {allowed}.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
            return
        if spec.min_length is not None and len(value) < spec.min_length:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"String at {path!r} must have length >= {spec.min_length}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if spec.extension_namespace and not _is_valid_extension_namespace(value):
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Invalid extension namespace {value!r} at {path!r}; expected a reverse-DNS "
                "domain (e.g. 'com.example.ext') or RFC 3986 URI.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        return

    if kind == "int":
        if vtype is bool:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Expected integer at {path!r}, got bool.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if vtype is int:
            int_val = value
        elif vtype is float:
            if not math.isfinite(value):
                emit(
                    "invalid-json",
                    Severity.ERROR,
                    f"Non-finite or overflowed float {value!r} at {path!r}.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
                return
            if not value.is_integer():
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    f"Expected integer at {path!r}, got non-integral float {value!r}.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
                return
            if abs(value) >= 2**63:
                emit(
                    "integer-out-of-range",
                    Severity.ERROR,
                    f"Integer {value!r} at {path!r} exceeds signed int{spec.int_bits or 64} range.",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
                return
            if abs(value) >= _MAX_SAFE_FLOAT_INT:
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    f"Float integer {value!r} at {path!r} exceeds exact IEEE-754 integer range "
                    "(2^53).",
                    line=line,
                    trajectory_id=trajectory_id,
                    step_id=step_id,
                    action_id=action_id,
                    field_path=path,
                )
                return
            int_val = int(value)
        else:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Expected integer at {path!r}, got {vtype.__name__}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return

        if spec.min_val is not None and int_val < spec.min_val:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Integer {int_val} at {path!r} must be >= {spec.min_val}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        if spec.max_val is not None and int_val > spec.max_val:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Integer {int_val} at {path!r} must be <= {spec.max_val}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        if spec.int_bits == 32 and not (_INT32_MIN <= int_val <= _INT32_MAX):
            emit(
                "integer-out-of-range",
                Severity.ERROR,
                f"Integer {int_val} at {path!r} exceeds signed int32 range [{_INT32_MIN}, "
                f"{_INT32_MAX}].",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        elif spec.int_bits == 64 and not (_INT64_MIN <= int_val <= _INT64_MAX):
            emit(
                "integer-out-of-range",
                Severity.ERROR,
                f"Integer {int_val} at {path!r} exceeds signed int64 range [{_INT64_MIN}, "
                f"{_INT64_MAX}].",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        return

    if kind == "num":
        if vtype is bool or vtype not in (int, float):
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Expected number at {path!r}, got {vtype.__name__}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if vtype is float and not math.isfinite(value):
            emit(
                "invalid-json",
                Severity.ERROR,
                f"Non-finite or overflowed float {value!r} at {path!r}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
            return
        if spec.min_val is not None and value < spec.min_val:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Number {value} at {path!r} must be >= {spec.min_val}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        return

    if kind == "bool":
        if vtype is not bool:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"Expected boolean at {path!r}, got {vtype.__name__}.",
                line=line,
                trajectory_id=trajectory_id,
                step_id=step_id,
                action_id=action_id,
                field_path=path,
            )
        return


def _validate_v2_object_tree(
    root: dict[str, Any],
    root_spec_name: str,
    *,
    ctx: ValidationContext,
    line: int | None,
    trajectory_id: str | None,
    emit: _Emitter,
    check_freeform_floats: bool,
) -> None:
    """Iteratively validate a raw ATIF v2 JSON object tree against ``_V2_SPECS``."""
    # Stack tuple: (obj, spec_name, path, traj_id, step_id, action_id, canonical_depth)
    stack: list[tuple[dict[Any, Any], str, str, str | None, int | None, str | None, int]] = [
        (root, root_spec_name, "", trajectory_id, None, None, 0)
    ]

    while stack:
        obj, spec_name, path, tid, sid, aid, cdepth = stack.pop()
        spec = _V2_SPECS[spec_name]

        # Enrich finding context with local identifiers as we descend.
        if spec_name in (
            "TrajectoryRecord",
            "ManifestTrajectoryRecord",
            "StepRecord",
            "EventRecord",
        ):
            raw_tid = obj.get("trajectory_id")
            if type(raw_tid) is str and raw_tid:
                tid = raw_tid
        elif spec_name in ("Step", "StepEvent"):
            raw_sid = _as_exact_int(obj.get("step_id"))
            if raw_sid is not None:
                sid = raw_sid
        elif spec_name in ("Action", "ActionEvent"):
            raw_aid = obj.get("action_id")
            if type(raw_aid) is str and raw_aid:
                aid = raw_aid

        # Unknown / unexpected fields -> unknown-field (ERROR on v2.0, INFO on v2.x with x > 0).
        has_unknown_keys = False
        for key in obj:
            if key not in spec.fields:
                has_unknown_keys = True
                unk_path = _join_path(path, str(key))
                emit(
                    "unknown-field",
                    Severity.ERROR if ctx.known_version else Severity.INFO,
                    f"Unknown field {unk_path!r} for {spec_name}.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=unk_path,
                )
                if check_freeform_floats:
                    _check_freeform_finite(
                        obj[key],
                        path=unk_path,
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        emit=emit,
                    )

        # Missing required fields.
        for req in spec.required:
            if req not in obj:
                req_spec = spec.fields[req]
                emit(
                    req_spec.missing_rule_id,
                    Severity.ERROR,
                    f"Missing required field {_join_path(path, req)!r}.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=_join_path(path, req),
                )

        # Object-level structural & semantic rules.
        special = spec.special
        if special == "event_record":
            ev = obj.get("event")
            is_session_ev = type(ev) is dict and "session" in ev
            if is_session_ev:
                if "session_id" not in obj:
                    emit(
                        "invalid-envelope-id",
                        Severity.ERROR,
                        "Session event record requires envelope 'session_id'.",
                        line=line,
                        trajectory_id=tid,
                        field_path="session_id",
                    )
                if "trajectory_id" in obj:
                    emit(
                        "invalid-envelope-id",
                        Severity.ERROR,
                        "Session event record must omit envelope 'trajectory_id'.",
                        line=line,
                        trajectory_id=tid,
                        field_path="trajectory_id",
                    )
            elif "trajectory_id" not in obj:
                emit(
                    "invalid-envelope-id",
                    Severity.ERROR,
                    "Non-session event record requires envelope 'trajectory_id'.",
                    line=line,
                    field_path="trajectory_id",
                )

        elif special == "trajectory_event":
            has_branch = "branch" in obj
            payloads = [k for k in ("session", "trajectory", "step", "action") if k in obj]
            if len(payloads) == 0 and not has_branch:
                emit(
                    "schema-violation",
                    Severity.INFO
                    if (not ctx.known_version and has_unknown_keys)
                    else Severity.ERROR,
                    "TrajectoryEvent must specify one payload ('session', 'trajectory', 'step', "
                    "'action') or 'branch'.",
                    line=line,
                    trajectory_id=tid,
                    field_path=path or "event",
                )
            elif len(payloads) > 1:
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    f"TrajectoryEvent must specify at most one payload key, got {payloads}.",
                    line=line,
                    trajectory_id=tid,
                    field_path=path or "event",
                )
            if has_branch and any(k in ("session", "trajectory", "action") for k in payloads):
                emit(
                    "invalid-branch",
                    Severity.ERROR,
                    "event.branch may only appear standalone or paired with 'step', not "
                    "'session', 'trajectory', or 'action'.",
                    line=line,
                    trajectory_id=tid,
                    field_path=_join_path(path, "branch"),
                )

        elif special == "blob_reference":
            if "digest" not in obj and "uri" not in obj:
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    "BlobReference requires at least one of 'digest' or 'uri'.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=path,
                )

        elif special == "field_modification":
            if len(obj) == 0:
                emit(
                    "schema-violation",
                    Severity.ERROR,
                    "FieldModification requires at least one key "
                    "(truncation, redactions, or extensions).",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=path,
                )

        elif special in (
            "content_part_strict",
            "content_part_event",
            "output_content_part_strict",
            "output_content_part_event",
        ):
            is_output_part = special.startswith("output_")
            is_strict_part = special.endswith("_strict")
            allowed_payloads = (
                _OUTPUT_CONTENT_PART_PAYLOAD_KEYS if is_output_part else _CONTENT_PART_PAYLOAD_KEYS
            )
            allowed_types = (
                _ENUM_OUTPUT_CONTENT_PART_TYPE if is_output_part else _ENUM_CONTENT_PART_TYPE
            )
            if is_strict_part and "type" not in obj:
                emit(
                    "invalid-content-part",
                    Severity.ERROR,
                    "Consolidated ContentPart requires 'type' discriminator.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=_join_path(path, "type"),
                )
            present_payloads = [k for k in allowed_payloads if k in obj]
            if len(present_payloads) != 1:
                cp_severity = (
                    Severity.INFO
                    if (len(present_payloads) == 0 and not ctx.known_version and has_unknown_keys)
                    else Severity.ERROR
                )
                emit(
                    "invalid-content-part",
                    cp_severity,
                    "ContentPart must populate exactly one payload key "
                    f"({', '.join(allowed_payloads)}), got {present_payloads}.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=path,
                )
            else:
                pk = present_payloads[0]
                raw_ptype = obj.get("type")
                if type(raw_ptype) is str and raw_ptype in allowed_types:
                    expected_pk = _CONTENT_PART_TYPE_TO_PAYLOAD[raw_ptype]
                    if pk != expected_pk:
                        emit(
                            "invalid-content-part",
                            Severity.ERROR,
                            f"ContentPart type {raw_ptype!r} requires payload key "
                            f"{expected_pk!r}, got {pk!r}.",
                            line=line,
                            trajectory_id=tid,
                            step_id=sid,
                            action_id=aid,
                            field_path=_join_path(path, "type"),
                        )
                    elif pk == "source" and type(obj.get("source")) is dict:
                        mt = obj["source"].get("media_type")
                        req_prefix = _MEDIA_TYPE_PREFIX_BY_PART_TYPE.get(raw_ptype)
                        if (
                            req_prefix is not None
                            and type(mt) is str
                            and len(mt) > 0
                            and not mt.lower().startswith(req_prefix)
                        ):
                            emit(
                                "invalid-content-part",
                                Severity.ERROR,
                                f"ContentPart type {raw_ptype!r} requires source.media_type "
                                f"starting with {req_prefix!r}, got {mt!r}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=_join_path(path, "source.media_type"),
                            )

        elif special in ("canonical_strict", "canonical_full", "canonical_partial"):
            if cdepth > _MAX_CANONICAL_DEPTH:
                emit(
                    "invalid-json",
                    Severity.ERROR,
                    "CanonicalAction.multi nesting depth exceeds maximum "
                    f"({_MAX_CANONICAL_DEPTH}).",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=path,
                )
                continue
            is_strict_canon = special == "canonical_strict"
            requires_variant_fields = special in ("canonical_strict", "canonical_full")
            if is_strict_canon and "type" not in obj:
                emit(
                    "invalid-canonical-action",
                    Severity.ERROR,
                    "Consolidated CanonicalAction requires 'type' discriminator.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=_join_path(path, "type"),
                )
            present_variants = [k for k in _CANONICAL_SEMANTIC_KEYS if k in obj]
            has_mcp = "mcp" in obj
            raw_ctype = obj.get("type")
            ctype = (
                raw_ctype
                if (type(raw_ctype) is str and raw_ctype in _ENUM_CANONICAL_ACTION_TYPE)
                else None
            )
            if len(present_variants) > 1:
                emit(
                    "invalid-canonical-action",
                    Severity.ERROR,
                    "CanonicalAction must specify at most one semantic variant, got "
                    f"{present_variants}.",
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    field_path=path,
                )
            elif len(present_variants) == 0:
                if not has_mcp:
                    canon_severity = (
                        Severity.INFO
                        if (not ctx.known_version and has_unknown_keys)
                        else Severity.ERROR
                    )
                    emit(
                        "invalid-canonical-action",
                        canon_severity,
                        "CanonicalAction must populate one semantic variant or 'mcp'.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=path,
                    )
                elif ctype is not None and ctype != "mcp_tool":
                    emit(
                        "invalid-canonical-action",
                        Severity.ERROR,
                        f"CanonicalAction with only 'mcp' must use type='mcp_tool', got {ctype!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=_join_path(path, "type"),
                    )
            else:
                vk = present_variants[0]
                if ctype is not None and ctype != vk:
                    emit(
                        "invalid-canonical-action",
                        Severity.ERROR,
                        f"CanonicalAction type {ctype!r} does not match populated variant {vk!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=_join_path(path, "type"),
                    )
                if requires_variant_fields and type(obj.get(vk)) is dict:
                    variant_obj = obj[vk]
                    for req_field in _CANONICAL_STRICT_REQUIRED[vk]:
                        if req_field not in variant_obj:
                            emit(
                                "invalid-canonical-action",
                                Severity.ERROR,
                                f"CanonicalAction variant {vk!r} missing required "
                                f"field {req_field!r}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=_join_path(_join_path(path, vk), req_field),
                            )

        elif special in ("step_metrics", "granular_usage"):
            _check_token_inclusivity(
                obj,
                prefix=path,
                input_key="input_tokens",
                output_key="output_tokens",
                cache_read_key="cache_read_tokens",
                cache_write_key="cache_write_tokens",
                reasoning_key="reasoning_tokens",
                line=line,
                trajectory_id=tid,
                step_id=sid,
                action_id=aid,
                emit=emit,
            )

        elif special == "final_metrics":
            _check_token_inclusivity(
                obj,
                prefix=path,
                input_key="total_input_tokens",
                output_key="total_output_tokens",
                cache_read_key="total_cache_read_tokens",
                cache_write_key="total_cache_write_tokens",
                reasoning_key="total_reasoning_tokens",
                line=line,
                trajectory_id=tid,
                step_id=sid,
                action_id=aid,
                emit=emit,
            )

        elif special == "session_obj":
            _check_time_order(
                obj.get("start_time"),
                obj.get("end_time"),
                end_path=_join_path(path, "end_time"),
                label="Session",
                line=line,
                trajectory_id=tid,
                step_id=None,
                action_id=None,
                emit=emit,
            )

        elif special == "trajectory_obj":
            _check_environments(
                obj.get("environments"),
                path=_join_path(path, "environments"),
                line=line,
                trajectory_id=tid,
                emit=emit,
            )
            _check_time_order(
                obj.get("start_time"),
                obj.get("end_time"),
                end_path=_join_path(path, "end_time"),
                label="Trajectory",
                line=line,
                trajectory_id=tid,
                step_id=None,
                action_id=None,
                emit=emit,
            )

        elif special == "step_obj":
            _check_time_order(
                obj.get("start_time"),
                obj.get("end_time"),
                end_path=_join_path(path, "end_time"),
                label="Step",
                line=line,
                trajectory_id=tid,
                step_id=sid,
                action_id=None,
                emit=emit,
            )

        elif special == "action_obj":
            _check_time_order(
                obj.get("start_time"),
                obj.get("end_time"),
                end_path=_join_path(path, "end_time"),
                label="Action",
                line=line,
                trajectory_id=tid,
                step_id=sid,
                action_id=aid,
                emit=emit,
            )

        # Field-level validation & child descent (push reversed to preserve natural order).
        next_children: list[
            tuple[dict[Any, Any], str, str, str | None, int | None, str | None, int]
        ] = []
        for key, fspec in spec.fields.items():
            if key not in obj:
                continue
            val = obj[key]
            fpath = _join_path(path, key)
            fkind = fspec.kind

            if fkind in ("str", "int", "num", "bool"):
                _validate_scalar_field(
                    val,
                    fspec,
                    known_version=ctx.known_version,
                    path=fpath,
                    line=line,
                    trajectory_id=tid,
                    step_id=sid,
                    action_id=aid,
                    emit=emit,
                )
            elif fkind == "obj":
                if val is None:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Explicit null is not allowed for object field {fpath!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif type(val) is not dict:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Expected object at {fpath!r}, got {type(val).__name__}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                else:
                    assert fspec.ref is not None
                    child_depth = (
                        cdepth + 1
                        if fspec.ref
                        in (
                            "CanonicalMultiActionStrict",
                            "CanonicalMultiAction",
                            "CanonicalMultiActionPartial",
                        )
                        else cdepth
                    )
                    next_children.append((val, fspec.ref, fpath, tid, sid, aid, child_depth))
            elif fkind == "list":
                if val is None:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Explicit null is not allowed for array field {fpath!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif type(val) is not list:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Expected array at {fpath!r}, got {type(val).__name__}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                else:
                    if fspec.min_items is not None and len(val) < fspec.min_items:
                        emit(
                            "schema-violation",
                            Severity.ERROR,
                            f"Array {fpath!r} requires at least {fspec.min_items} item(s).",
                            line=line,
                            trajectory_id=tid,
                            step_id=sid,
                            action_id=aid,
                            field_path=fpath,
                        )
                    item_spec = fspec.item
                    assert item_spec is not None
                    for idx, item in enumerate(val):
                        ipath = f"{fpath}[{idx}]"
                        if item_spec.kind == "obj":
                            if item is None:
                                emit(
                                    "schema-violation",
                                    Severity.ERROR,
                                    f"Explicit null is not allowed in array {ipath!r}.",
                                    line=line,
                                    trajectory_id=tid,
                                    step_id=sid,
                                    action_id=aid,
                                    field_path=ipath,
                                )
                            elif type(item) is not dict:
                                emit(
                                    "schema-violation",
                                    Severity.ERROR,
                                    f"Expected object at {ipath!r}, got {type(item).__name__}.",
                                    line=line,
                                    trajectory_id=tid,
                                    step_id=sid,
                                    action_id=aid,
                                    field_path=ipath,
                                )
                            else:
                                assert item_spec.ref is not None
                                next_children.append(
                                    (item, item_spec.ref, ipath, tid, sid, aid, cdepth)
                                )
                        else:
                            _validate_scalar_field(
                                item,
                                item_spec,
                                known_version=ctx.known_version,
                                path=ipath,
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                emit=emit,
                            )
            elif fkind == "json_obj":
                if val is None:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Explicit null is not allowed for object field {fpath!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif type(val) is not dict:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Expected JSON object at {fpath!r}, got {type(val).__name__}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif check_freeform_floats:
                    _check_freeform_finite(
                        val,
                        path=fpath,
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        emit=emit,
                    )
            elif fkind == "extensions":
                if val is None:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Explicit null is not allowed for extensions map {fpath!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif type(val) is not dict:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Expected extensions object at {fpath!r}, got {type(val).__name__}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                else:
                    for ns, payload in val.items():
                        ns_path = _join_path(fpath, str(ns))
                        if type(ns) is not str or len(ns) < 1:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Extension namespace key in {fpath!r} must be a non-empty string.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=fpath,
                            )
                        elif not _is_valid_extension_namespace(ns):
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Invalid extension namespace key {ns!r} in {fpath!r}; expected a "
                                "reverse-DNS domain (e.g. 'com.example.ext') or RFC 3986 URI.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=ns_path,
                            )
                        if payload is None:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Explicit null is not allowed for extension payload {ns_path!r}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=ns_path,
                            )
                        elif type(payload) is not dict:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Extension payload {ns_path!r} must be a JSON object, got "
                                f"{type(payload).__name__}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=ns_path,
                            )
                        elif check_freeform_floats:
                            _check_freeform_finite(
                                payload,
                                path=ns_path,
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                emit=emit,
                            )
            elif fkind == "modified_fields":
                if val is None:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Explicit null is not allowed for modified_fields map {fpath!r}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                elif type(val) is not dict:
                    emit(
                        "schema-violation",
                        Severity.ERROR,
                        f"Expected object at {fpath!r}, got {type(val).__name__}.",
                        line=line,
                        trajectory_id=tid,
                        step_id=sid,
                        action_id=aid,
                        field_path=fpath,
                    )
                else:
                    for mkey, minfo in val.items():
                        mpath = _join_path(fpath, str(mkey))
                        if minfo is None:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Explicit null is not allowed for FieldModification {mpath!r}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=mpath,
                            )
                        elif type(minfo) is not dict:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Expected FieldModification object at {mpath!r}, got "
                                f"{type(minfo).__name__}.",
                                line=line,
                                trajectory_id=tid,
                                step_id=sid,
                                action_id=aid,
                                field_path=mpath,
                            )
                        else:
                            next_children.append(
                                (minfo, "FieldModification", mpath, tid, sid, aid, cdepth)
                            )

        if next_children:
            stack.extend(reversed(next_children))


# ---------------------------------------------------------------------------
# Cross-line v2 record state & finish checks (framing, identity, ordering, semantics)
# ---------------------------------------------------------------------------


def _process_v2_raw_record(
    raw: dict[str, Any],
    *,
    ctx: ValidationContext,
    line: int,
    emit: _Emitter,
    custom_rules: Sequence[Rule],
    check_freeform_floats: bool,
    parsed_record: AtifRecord | None = None,
) -> None:
    is_first = ctx.record_count == 0
    ctx.record_count += 1

    rec_type = raw.get("type")
    if is_first and rec_type != "meta":
        emit(
            "invalid-meta-header",
            Severity.ERROR,
            f"Line 1 must be a 'meta' record, got type={rec_type!r}.",
            line=line,
            field_path="type",
        )
        # Infer document_type when header is missing so body checks still run meaningfully.
        if ctx.document_type is None:
            if ctx.expected_format == "v2_events" or rec_type == "event":
                ctx.document_type = "events"
                ctx.format = "v2_events"
            elif ctx.expected_format == "v2_trajectories" or rec_type in (
                "session",
                "trajectory",
                "step",
            ):
                ctx.document_type = "trajectories"
                ctx.format = "v2_trajectories"

    if "type" not in raw:
        emit(
            "schema-violation",
            Severity.ERROR,
            "Missing required record discriminator 'type'.",
            line=line,
            field_path="type",
        )
        return
    if type(rec_type) is not str:
        emit(
            "schema-violation",
            Severity.ERROR,
            f"Record 'type' must be a string, got {type(rec_type).__name__}.",
            line=line,
            field_path="type",
        )
        return

    if rec_type == "meta":
        if ctx.seen_meta or not is_first:
            emit(
                "invalid-meta-header",
                Severity.ERROR,
                "Duplicate 'meta' record is not allowed after line 1.",
                line=line,
                field_path="type",
            )
        meta_obj = raw.get("meta")
        if (is_first or (not ctx.seen_meta and ctx.document_type is None)) and type(
            meta_obj
        ) is dict:
            sv = meta_obj.get("schema_version")
            if type(sv) is str:
                ctx.schema_version = sv
                if V2_SCHEMA_VERSION_RE.match(sv):
                    ctx.known_version = sv == "ATIF-v2.0"
                else:
                    ctx.known_version = True
            dt = meta_obj.get("document_type")
            if type(dt) is str and dt in _ENUM_DOCUMENT_TYPE:
                ctx.document_type = dt
                ctx.format = "v2_events" if dt == "events" else "v2_trajectories"
                if ctx.expected_format is not None and ctx.expected_format != ctx.format:
                    expected_dt = "events" if ctx.expected_format == "v2_events" else "trajectories"
                    emit(
                        "invalid-record-type",
                        Severity.ERROR,
                        f"Expected meta.document_type {expected_dt!r} (for "
                        f"format={ctx.expected_format!r}), got {dt!r}.",
                        line=line,
                        field_path="meta.document_type",
                    )
            elif ctx.expected_format in ("v2_events", "v2_trajectories"):
                ctx.document_type = (
                    "events" if ctx.expected_format == "v2_events" else "trajectories"
                )
                ctx.format = ctx.expected_format
        ctx.seen_meta = True
    elif rec_type not in _KNOWN_RECORD_TYPES:
        emit(
            "invalid-record-type",
            Severity.ERROR if ctx.known_version else Severity.INFO,
            f"Unknown ATIF record type {rec_type!r}.",
            line=line,
            field_path="type",
        )
    elif ctx.document_type is not None:
        allowed = (
            _ALLOWED_EVENTS_BODY if ctx.document_type == "events" else _ALLOWED_TRAJECTORIES_BODY
        )
        if rec_type not in allowed:
            emit(
                "invalid-record-type",
                Severity.ERROR,
                f"Record type {rec_type!r} is not allowed in {ctx.document_type!r} documents.",
                line=line,
                field_path="type",
            )
    elif rec_type == "event":
        # Infer mode when meta.document_type was unrecognized so cross-line rules still run.
        ctx.document_type = "events"
        ctx.format = "v2_events"
    elif rec_type in ("session", "trajectory", "step"):
        ctx.document_type = "trajectories"
        ctx.format = "v2_trajectories"

    raw_tid = raw.get("trajectory_id")
    env_tid = raw_tid if (type(raw_tid) is str and len(raw_tid) > 0) else None
    raw_sid = raw.get("session_id")
    env_sid = raw_sid if (type(raw_sid) is str and len(raw_sid) > 0) else None

    spec_name = _RECORD_TYPE_TO_SPEC.get(rec_type)
    if spec_name is not None:
        _validate_v2_object_tree(
            raw,
            spec_name,
            ctx=ctx,
            line=line,
            trajectory_id=env_tid,
            emit=emit,
            check_freeform_floats=check_freeform_floats,
        )

    # Materialize a typed AtifRecord only when caller-supplied custom Rule hooks are active.
    record_for_rules = parsed_record
    if record_for_rules is None and custom_rules:
        try:
            record_for_rules = _RECORD_ADAPTER.validate_python(raw, extra="allow")
        except (ValidationError, RecursionError):
            record_for_rules = None

    # Update cross-line streaming state and check envelope, identity, ordering, and chronology.
    if rec_type == "event" and ctx.document_type == "events":
        ev = raw.get("event")
        if type(ev) is dict:
            _update_event_state(ev, env_sid=env_sid, env_tid=env_tid, ctx=ctx, line=line, emit=emit)
    elif rec_type == "session" and ctx.document_type == "trajectories":
        if env_sid is not None:
            if env_sid in ctx.seen_sessions:
                emit(
                    "duplicate-record-id",
                    Severity.ERROR,
                    f"Duplicate session_id {env_sid!r} in trajectories document.",
                    line=line,
                    field_path="session_id",
                )
            if env_sid in ctx.trajectories_seen_for_session:
                emit(
                    "session-after-trajectory",
                    Severity.ERROR,
                    f"'session' record for {env_sid!r} must precede all 'trajectory' records for "
                    "that session.",
                    line=line,
                    field_path="session_id",
                )
            ctx.seen_sessions.add(env_sid)
    elif rec_type == "trajectory" and ctx.document_type == "trajectories":
        if env_sid is not None:
            ctx.trajectories_seen_for_session.add(env_sid)
        traj = raw.get("trajectory")
        traj_dict = traj if type(traj) is dict else {}
        if env_tid is not None:
            if env_tid in ctx.seen_trajectories:
                emit(
                    "duplicate-record-id",
                    Severity.ERROR,
                    f"Duplicate trajectory_id {env_tid!r} in trajectories document.",
                    line=line,
                    trajectory_id=env_tid,
                    field_path="trajectory_id",
                )
            else:
                raw_parent = traj_dict.get("parent_trajectory_id")
                parent_tid = (
                    raw_parent if (type(raw_parent) is str and len(raw_parent) > 0) else None
                )
                parent_step_id = _as_exact_int(traj_dict.get("parent_step_id"))
                excluded = (
                    traj_dict.get("parent_steps_excluded")
                    if type(traj_dict.get("parent_steps_excluded")) is bool
                    else None
                )
                step_count = _as_exact_int(traj_dict.get("step_count"))
                first_step_id = _as_exact_int(traj_dict.get("first_step_id"))

                if "parent_trajectory_id" not in traj_dict:
                    if "trajectory_depth" in traj_dict:
                        depth_val = _as_exact_int(traj_dict.get("trajectory_depth"))
                        if depth_val is not None and depth_val != 0:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Root trajectory {env_tid!r} must have trajectory_depth == 0 "
                                f"when supplied, got {depth_val}.",
                                line=line,
                                trajectory_id=env_tid,
                                field_path="trajectory.trajectory_depth",
                            )
                    if "ancestor_trajectory_ids" in traj_dict:
                        ancestors = traj_dict.get("ancestor_trajectory_ids")
                        if type(ancestors) is list and len(ancestors) > 0:
                            emit(
                                "schema-violation",
                                Severity.ERROR,
                                f"Root trajectory {env_tid!r} must have empty "
                                f"ancestor_trajectory_ids when supplied, got {ancestors!r}.",
                                line=line,
                                trajectory_id=env_tid,
                                field_path="trajectory.ancestor_trajectory_ids",
                            )

                if excluded is True and (
                    parent_tid is None or parent_tid not in ctx.seen_trajectories
                ):
                    emit(
                        "missing-delta-parent",
                        Severity.ERROR,
                        "parent_steps_excluded=true requires parent_trajectory_id "
                        f"{parent_tid!r} earlier in the same file.",
                        line=line,
                        trajectory_id=env_tid,
                        field_path="trajectory.parent_trajectory_id",
                    )
                if step_count == 0 and "first_step_id" in traj_dict:
                    emit(
                        "step-count-mismatch",
                        Severity.ERROR,
                        "first_step_id must be omitted when step_count == 0.",
                        line=line,
                        trajectory_id=env_tid,
                        field_path="trajectory.first_step_id",
                    )
                if parent_tid is not None:
                    ctx.parent_edges[env_tid] = (parent_tid, line)
                ctx.seen_trajectories[env_tid] = TrajectoryState(
                    line=line,
                    session_id=env_sid,
                    step_count=step_count,
                    first_step_id=first_step_id,
                    parent_steps_excluded=excluded,
                    parent_trajectory_id=parent_tid,
                    parent_step_id=parent_step_id,
                )
    elif rec_type == "step" and ctx.document_type == "trajectories" and env_tid is not None:
        state = ctx.seen_trajectories.get(env_tid)
        if state is None:
            emit(
                "step-before-trajectory",
                Severity.ERROR,
                f"'step' record for {env_tid!r} appeared before its 'trajectory' record.",
                line=line,
                trajectory_id=env_tid,
                field_path="trajectory_id",
            )
        else:
            if env_sid is not None and env_sid != state.session_id:
                emit(
                    "invalid-envelope-id",
                    Severity.ERROR,
                    f"StepRecord session_id {env_sid!r} does not match parent trajectory "
                    f"session_id {state.session_id!r}.",
                    line=line,
                    trajectory_id=env_tid,
                    field_path="session_id",
                )
            step_obj = raw.get("step")
            state.serialized_steps += 1
            if type(step_obj) is dict:
                sid = _as_exact_int(step_obj.get("step_id"))
                if sid is not None and sid >= 1:
                    if state.actual_first_step_id is None:
                        state.actual_first_step_id = sid
                        state.first_step_line = line
                    if state.last_step_id is not None:
                        if sid != state.last_step_id + 1:
                            state.step_ids_contiguous = False
                            emit(
                                "non-contiguous-step-id",
                                Severity.ERROR,
                                f"Non-contiguous step_id {sid} after {state.last_step_id} in "
                                f"trajectory {env_tid!r}.",
                                line=line,
                                trajectory_id=env_tid,
                                step_id=sid,
                                field_path="step.step_id",
                            )
                    elif state.first_step_id is not None:
                        if sid != state.first_step_id:
                            state.step_ids_contiguous = False
                            emit(
                                "non-contiguous-step-id",
                                Severity.ERROR,
                                f"First step_id {sid} does not match trajectory.first_step_id "
                                f"{state.first_step_id}.",
                                line=line,
                                trajectory_id=env_tid,
                                step_id=sid,
                                field_path="step.step_id",
                            )
                    elif state.parent_steps_excluded is not True and sid != 1:
                        state.step_ids_contiguous = False
                        emit(
                            "non-contiguous-step-id",
                            Severity.ERROR,
                            f"First step_id must be 1 for non-delta trajectory {env_tid!r}, got "
                            f"{sid}.",
                            line=line,
                            trajectory_id=env_tid,
                            step_id=sid,
                            field_path="step.step_id",
                        )
                    state.last_step_id = sid
                    if state.step_ids_contiguous:
                        state.contiguous_last_step_id = sid

                step_start = step_obj.get("start_time")
                if type(step_start) is str:
                    if state.last_step_start_time is not None:
                        try:
                            if ts_key(step_start) < ts_key(state.last_step_start_time):
                                emit(
                                    "chronology-inversion",
                                    Severity.WARNING,
                                    f"Step start_time ({step_start!r}) precedes previous step "
                                    f"start_time ({state.last_step_start_time!r}).",
                                    line=line,
                                    trajectory_id=env_tid,
                                    step_id=sid,
                                    field_path="step.start_time",
                                )
                        except ValueError:
                            pass
                    try:
                        ts_key(step_start)
                        state.last_step_start_time = step_start
                    except ValueError:
                        pass

                step_action_ids: set[str] = set()
                actions = step_obj.get("actions")
                if type(actions) is list:
                    for idx, act in enumerate(actions):
                        if type(act) is not dict:
                            continue
                        act_id = act.get("action_id")
                        if type(act_id) is str and len(act_id) > 0:
                            if act_id in state.seen_action_ids:
                                emit(
                                    "duplicate-action-id",
                                    Severity.ERROR,
                                    f"Duplicate action_id {act_id!r} within trajectory "
                                    f"{env_tid!r}.",
                                    line=line,
                                    trajectory_id=env_tid,
                                    step_id=sid,
                                    action_id=act_id,
                                    field_path=f"step.actions[{idx}].action_id",
                                )
                            state.seen_action_ids.add(act_id)
                            step_action_ids.add(act_id)

                content = step_obj.get("content")
                if type(content) is list:
                    for idx, part in enumerate(content):
                        if type(part) is not dict:
                            continue
                        ref_aid = part.get("action_id")
                        if (
                            type(ref_aid) is str
                            and len(ref_aid) > 0
                            and ref_aid not in step_action_ids
                        ):
                            emit(
                                "unresolved-action-ref",
                                Severity.ERROR,
                                f"ContentPart action_id {ref_aid!r} does not match any Action in "
                                "step.actions.",
                                line=line,
                                trajectory_id=env_tid,
                                step_id=sid,
                                action_id=ref_aid,
                                field_path=f"step.content[{idx}].action_id",
                            )
    # Invoke custom user-supplied Rule hooks when a typed AtifRecord is available.
    if custom_rules and record_for_rules is not None:
        for rule in custom_rules:
            emit.findings.extend(rule.check_record(ctx, line, record_for_rules))


_R9_ALLOWED_STEP_KEYS: frozenset[str] = frozenset(
    {"source", "metrics", "stop_reason", "step_id", "event_ids"}
)
_R9_EMPTY_LIST_OK_KEYS: frozenset[str] = frozenset({"content", "actions", "citations"})


def _is_r9_late_metrics_or_stop_dict(step_ev: dict[str, Any]) -> bool:
    """Return ``True`` when an ``agent`` ``StepEvent`` carries ONLY ``metrics``/``stop_reason``."""
    if step_ev.get("source") != "agent":
        return False
    if step_ev.get("metrics") is None and step_ev.get("stop_reason") is None:
        return False
    for k, v in step_ev.items():
        if k in _R9_ALLOWED_STEP_KEYS:
            continue
        if k in _R9_EMPTY_LIST_OK_KEYS and isinstance(v, list) and len(v) == 0:
            continue
        return False
    return True


def _find_displaced_tip_for_event(ev_state: _EventTrajectoryState, decl_id: str) -> int | None:
    """Return the index into ``ev_state.displaced_tips`` owning ``decl_id``, or ``None``.

    Mirrors consolidation's routing: walks active trunk ancestors first, then displaced tips
    in chronological order so nested branches route late ``{ action }`` updates to the exact
    branch owning ``decl_id``.
    """
    visited: set[str] = set()
    curr = ev_state.head_event_id
    while curr is not None and curr not in visited:
        visited.add(curr)
        snap = ev_state.snapshots.get(curr)
        if snap is None:
            break
        curr = snap.parent_event_id

    for idx, leaf_id in enumerate(ev_state.displaced_tips):
        curr = leaf_id
        while curr is not None and curr not in visited:
            if curr == decl_id:
                return idx
            visited.add(curr)
            snap = ev_state.snapshots.get(curr)
            if snap is None:
                break
            curr = snap.parent_event_id
    return None


def _restore_branch_state(ev_state: _EventTrajectoryState, after_id: str | None) -> None:
    """Finalize displaced branch refs and restore step/action/response state as of ``after_id``."""
    # Freeze any unresolved action refs on the just-displaced branch before switching views
    # so abandoned branches are still validated against their own declared actions.
    for ref_line, ref_step_token, ref_aid, ref_path in ev_state.pending_action_refs:
        if ref_aid not in ev_state.step_declared_actions.get(ref_step_token, set()):
            ev_state.frozen_unresolved_refs.append((ref_line, ref_aid, ref_path))

    target_snap_id = after_id if (after_id is not None and after_id in ev_state.snapshots) else None
    if ev_state.head_event_id is not None and ev_state.head_event_id != target_snap_id:
        ev_state.displaced_tips.append(ev_state.head_event_id)

    ev_state.action_owner_step.clear()
    ev_state.step_declared_actions.clear()
    ev_state.response_id_to_step.clear()
    ev_state.pending_action_refs.clear()
    if after_id is None:
        ev_state.current_step_token = None
        ev_state.current_step_source = None
        ev_state.current_step_response_id = None
        ev_state.current_step_has_stop_reason = False
        ev_state.current_step_observed = False
        ev_state.last_agent_step_token = None
        ev_state.head_event_id = None
        return
    snap = ev_state.snapshots.get(after_id)
    if snap is None:
        ev_state.current_step_token = None
        ev_state.current_step_source = None
        ev_state.current_step_response_id = None
        ev_state.current_step_has_stop_reason = False
        ev_state.current_step_observed = False
        ev_state.last_agent_step_token = None
        ev_state.head_event_id = None
        return
    ev_state.current_step_token = snap.current_step_token
    ev_state.current_step_source = snap.current_step_source
    ev_state.current_step_response_id = snap.current_step_response_id
    ev_state.current_step_has_stop_reason = snap.current_step_has_stop_reason
    ev_state.current_step_observed = snap.current_step_observed
    ev_state.last_agent_step_token = snap.last_agent_step_token
    ev_state.head_event_id = after_id

    chain: list[_EventStepSnapshot] = []
    cur_id: str | None = after_id
    seen_ids: set[str] = set()
    while cur_id is not None and cur_id not in seen_ids:
        seen_ids.add(cur_id)
        cur_snap = ev_state.snapshots.get(cur_id)
        if cur_snap is None:
            break
        chain.append(cur_snap)
        cur_id = cur_snap.parent_event_id
    for node in reversed(chain):
        for aid, tok in node.added_actions:
            ev_state.action_owner_step[aid] = tok
            ev_state.step_declared_actions.setdefault(tok, set()).add(aid)
        if node.added_response is not None:
            rid, tok = node.added_response
            ev_state.response_id_to_step[rid] = tok
        for ref in node.added_action_refs:
            ev_state.pending_action_refs.append(ref)


def _update_event_state(
    ev: dict[str, Any],
    *,
    env_sid: str | None,
    env_tid: str | None,
    ctx: ValidationContext,
    line: int,
    emit: _Emitter,
) -> None:
    # Monotonic stream-wide event.seq check (SPEC.md: 1-based monotonic sequence number).
    # Enforces non-decreasing order (`seq >= last_event_seq`), including across intervening
    # events that omit `seq`, so at-least-once duplicate deliveries carrying identical `seq`
    # remain `duplicate-event-id` WARNINGs while decreasing `seq` emits `schema-violation` ERROR.
    seq_val = _as_exact_int(ev.get("seq"))
    if seq_val is not None and 1 <= seq_val <= _INT64_MAX:
        if ctx.last_event_seq is not None and seq_val < ctx.last_event_seq:
            emit(
                "schema-violation",
                Severity.ERROR,
                f"event.seq ({seq_val}) decreases below previous event.seq "
                f"({ctx.last_event_seq}); seq must be monotonically non-decreasing.",
                line=line,
                trajectory_id=env_tid,
                field_path="event.seq",
            )
        else:
            ctx.last_event_seq = seq_val

    is_session_ev = "session" in ev
    scope_key = (
        f"__session__:{env_sid}"
        if (is_session_ev and env_sid is not None)
        else (env_tid if env_tid is not None else None)
    )
    ev_id = ev.get("event_id")
    ev_id_str = ev_id if (type(ev_id) is str and len(ev_id) > 0) else None
    is_duplicate_ev = False

    if scope_key is not None:
        seen_evs = ctx.seen_events.setdefault(scope_key, set())
        branchable_evs = ctx.branchable_events.setdefault(scope_key, set())
        branch = ev.get("branch")
        if type(branch) is dict and "after_event_id" in branch:
            after_id = branch.get("after_event_id")
            if type(after_id) is str and len(after_id) > 0 and after_id not in branchable_evs:
                emit(
                    "invalid-branch",
                    Severity.ERROR,
                    f"event.branch.after_event_id {after_id!r} does not reference an earlier "
                    f"step/action/branch event in {env_tid or env_sid!r}.",
                    line=line,
                    trajectory_id=env_tid,
                    field_path="event.branch.after_event_id",
                )
        if ev_id_str is not None:
            if ev_id_str in seen_evs:
                is_duplicate_ev = True
                emit(
                    "duplicate-event-id",
                    Severity.WARNING,
                    f"Duplicate event_id {ev_id_str!r} in scope {env_tid or env_sid!r} "
                    "(deduplicated during consolidation).",
                    line=line,
                    trajectory_id=env_tid,
                    field_path="event.event_id",
                )
            else:
                seen_evs.add(ev_id_str)
                if "trajectory" not in ev and "session" not in ev:
                    branchable_evs.add(ev_id_str)

    if env_tid is None:
        return

    traj_patch = ev.get("trajectory")
    if type(traj_patch) is dict:
        raw_parent = traj_patch.get("parent_trajectory_id")
        if type(raw_parent) is str and len(raw_parent) > 0:
            ctx.parent_edges[env_tid] = (raw_parent, line)

    ev_state = ctx.event_trajectories.setdefault(env_tid, _EventTrajectoryState())
    if "branch" in ev and "action" not in ev and "trajectory" not in ev and "session" not in ev:
        branch_obj = ev.get("branch")
        target_after_id: str | None = None
        if type(branch_obj) is dict and "after_event_id" in branch_obj:
            raw_after = branch_obj.get("after_event_id")
            if type(raw_after) is str and len(raw_after) > 0:
                target_after_id = raw_after
        _restore_branch_state(ev_state, target_after_id)

    parent_for_snap = ev_state.head_event_id
    added_actions: list[tuple[str, int]] = []
    added_response: tuple[str, int] | None = None
    added_action_refs: list[tuple[int | None, int, str, str]] = []

    raw_resp_id = ev.get("response_id")
    resp_id = raw_resp_id if (type(raw_resp_id) is str and len(raw_resp_id) > 0) else None

    def _resolve_agent_step_token(step_source: str = "agent") -> int:
        nonlocal added_response
        if resp_id is not None and resp_id in ev_state.response_id_to_step:
            return ev_state.response_id_to_step[resp_id]
        if (
            ev_state.current_step_token is not None
            and ev_state.current_step_source == "agent"
            and not ev_state.current_step_observed
            and (
                (resp_id is not None and resp_id == ev_state.current_step_response_id)
                or (resp_id is None and not ev_state.current_step_has_stop_reason)
            )
        ):
            return ev_state.current_step_token
        token = ev_state.next_step_token
        ev_state.next_step_token += 1
        ev_state.current_step_token = token
        ev_state.current_step_source = step_source
        ev_state.current_step_response_id = resp_id
        ev_state.current_step_has_stop_reason = False
        ev_state.current_step_observed = False
        if step_source == "agent":
            ev_state.last_agent_step_token = token
        if resp_id is not None:
            ev_state.response_id_to_step[resp_id] = token
            added_response = (resp_id, token)
        return token

    step_ev = ev.get("step")
    if type(step_ev) is dict:
        source = step_ev.get("source")
        step_token: int | None
        if source in ("user", "system"):
            step_token = ev_state.next_step_token
            ev_state.next_step_token += 1
            ev_state.current_step_token = None
            ev_state.current_step_source = None
            ev_state.current_step_response_id = None
            ev_state.current_step_has_stop_reason = False
            ev_state.current_step_observed = False
        elif resp_id is not None and resp_id in ev_state.response_id_to_step:
            step_token = ev_state.response_id_to_step[resp_id]
            if (
                step_token == ev_state.current_step_token
                and type(step_ev.get("stop_reason")) is str
            ):
                ev_state.current_step_has_stop_reason = True
        elif _is_r9_late_metrics_or_stop_dict(step_ev):
            # R9: late agent metrics/stop_reason attaches to the most recent agent step
            # without opening a new step token and aliases its response_id to that step.
            step_token = ev_state.last_agent_step_token
            if step_token is not None:
                if resp_id is not None and resp_id not in ev_state.response_id_to_step:
                    ev_state.response_id_to_step[resp_id] = step_token
                    added_response = (resp_id, step_token)
                if (
                    step_token == ev_state.current_step_token
                    and type(step_ev.get("stop_reason")) is str
                ):
                    ev_state.current_step_has_stop_reason = True
        else:
            step_source = source if type(source) is str else "agent"
            step_token = _resolve_agent_step_token(step_source=step_source)
            if resp_id is not None:
                if resp_id not in ev_state.response_id_to_step:
                    ev_state.response_id_to_step[resp_id] = step_token
                    added_response = (resp_id, step_token)
                if (
                    step_token == ev_state.current_step_token
                    and ev_state.current_step_response_id is None
                ):
                    ev_state.current_step_response_id = resp_id
            if (
                step_token == ev_state.current_step_token
                and type(step_ev.get("stop_reason")) is str
            ):
                ev_state.current_step_has_stop_reason = True

        if step_token is not None:
            all_acts = ctx.event_all_action_ids.setdefault(env_tid, set())
            step_acts = ev_state.step_declared_actions.setdefault(step_token, set())
            seen_in_event: set[str] = set()
            actions = step_ev.get("actions")
            if type(actions) is list:
                for idx, act in enumerate(actions):
                    if type(act) is not dict:
                        continue
                    act_id = act.get("action_id")
                    if type(act_id) is str and len(act_id) > 0:
                        owner = ev_state.action_owner_step.get(act_id)
                        if act_id in seen_in_event or (owner is not None and owner != step_token):
                            emit(
                                "duplicate-action-id",
                                Severity.ERROR,
                                f"Duplicate action_id {act_id!r} declared across distinct steps "
                                f"in trajectory {env_tid!r}.",
                                line=line,
                                trajectory_id=env_tid,
                                action_id=act_id,
                                field_path=f"event.step.actions[{idx}].action_id",
                            )
                        else:
                            if owner is None:
                                added_actions.append((act_id, step_token))
                            ev_state.action_owner_step[act_id] = step_token
                            step_acts.add(act_id)
                        seen_in_event.add(act_id)
                        all_acts.add(act_id)
            content = step_ev.get("content")
            if type(content) is list:
                for idx, part in enumerate(content):
                    if type(part) is not dict:
                        continue
                    ref_aid = part.get("action_id")
                    if type(ref_aid) is str and len(ref_aid) > 0 and ref_aid not in step_acts:
                        ref_entry = (
                            line,
                            step_token,
                            ref_aid,
                            f"event.step.content[{idx}].action_id",
                        )
                        ev_state.pending_action_refs.append(ref_entry)
                        added_action_refs.append(ref_entry)

    is_displaced_action_update = False
    displaced_action_id: str | None = None
    act_ev = ev.get("action")
    if type(act_ev) is dict:
        act_id = act_ev.get("action_id")
        if type(act_id) is str and len(act_id) > 0:
            all_acts = ctx.event_all_action_ids.setdefault(env_tid, set())
            owner = ev_state.action_owner_step.get(act_id)
            if owner is not None:
                if owner == ev_state.current_step_token:
                    ev_state.current_step_observed = True
                ev_state.step_declared_actions.setdefault(owner, set()).add(act_id)
            elif act_id in all_acts:
                # Late { action } update for an action declared on a displaced branch:
                # consolidation routes it onto the displaced branch's tip without moving
                # the active trunk head or opening a phantom trunk step.
                is_displaced_action_update = True
                displaced_action_id = act_id
            else:
                act_step_token = _resolve_agent_step_token(step_source="agent")
                ev_state.action_owner_step[act_id] = act_step_token
                ev_state.step_declared_actions.setdefault(act_step_token, set()).add(act_id)
                added_actions.append((act_id, act_step_token))
            all_acts.add(act_id)

    is_off_prev_patch = (
        ("trajectory" in ev or "session" in ev)
        and "step" not in ev
        and "action" not in ev
        and "branch" not in ev
    )
    if (
        not is_off_prev_patch
        and not is_displaced_action_update
        and ev_id_str is not None
        and not is_duplicate_ev
        and ev_id_str not in ev_state.snapshots
    ):
        ev_state.snapshots[ev_id_str] = _EventStepSnapshot(
            parent_event_id=parent_for_snap,
            current_step_token=ev_state.current_step_token,
            current_step_source=ev_state.current_step_source,
            current_step_response_id=ev_state.current_step_response_id,
            current_step_has_stop_reason=ev_state.current_step_has_stop_reason,
            current_step_observed=ev_state.current_step_observed,
            last_agent_step_token=ev_state.last_agent_step_token,
            added_actions=tuple(added_actions),
            added_response=added_response,
            added_action_refs=tuple(added_action_refs),
        )
        for aid, tok in added_actions:
            ev_state.action_decl_event[aid] = (ev_id_str, tok)
        ev_state.head_event_id = ev_id_str
    elif (
        is_displaced_action_update
        and displaced_action_id is not None
        and ev_id_str is not None
        and not is_duplicate_ev
        and ev_id_str not in ev_state.snapshots
    ):
        decl_info = ev_state.action_decl_event.get(displaced_action_id)
        if decl_info is not None:
            decl_ev_id, decl_step_token = decl_info
            tip_idx = _find_displaced_tip_for_event(ev_state, decl_ev_id)
            if tip_idx is not None:
                tip_id = ev_state.displaced_tips[tip_idx]
                tip_snap = ev_state.snapshots[tip_id]
                ev_state.snapshots[ev_id_str] = _EventStepSnapshot(
                    parent_event_id=tip_id,
                    current_step_token=tip_snap.current_step_token,
                    current_step_source=tip_snap.current_step_source,
                    current_step_response_id=tip_snap.current_step_response_id,
                    current_step_has_stop_reason=tip_snap.current_step_has_stop_reason,
                    current_step_observed=(
                        tip_snap.current_step_observed
                        or decl_step_token == tip_snap.current_step_token
                    ),
                    last_agent_step_token=tip_snap.last_agent_step_token,
                    added_actions=(),
                    added_response=None,
                    added_action_refs=(),
                )
                ev_state.displaced_tips[tip_idx] = ev_id_str


def _finish_v2(ctx: ValidationContext, emit: _Emitter, custom_rules: Sequence[Rule]) -> None:
    # unresolved-action-ref: event.step.content[].action_id must resolve within the same step
    # (checked across both finalized displaced branches and the final active branch).
    for tid, ev_state in ctx.event_trajectories.items():
        emitted_refs: set[tuple[int | None, str, str]] = set()
        for ref_line, ref_aid, ref_path in ev_state.frozen_unresolved_refs:
            key = (ref_line, ref_aid, ref_path)
            if key in emitted_refs:
                continue
            emitted_refs.add(key)
            emit(
                "unresolved-action-ref",
                Severity.ERROR,
                f"ContentPart action_id {ref_aid!r} does not resolve to any Action in the "
                f"same logical step of trajectory {tid!r}.",
                line=ref_line,
                trajectory_id=tid,
                action_id=ref_aid,
                field_path=ref_path,
            )
        for ref_line, ref_step_token, ref_aid, ref_path in ev_state.pending_action_refs:
            step_acts = ev_state.step_declared_actions.get(ref_step_token, set())
            if ref_aid not in step_acts:
                key = (ref_line, ref_aid, ref_path)
                if key in emitted_refs:
                    continue
                emitted_refs.add(key)
                emit(
                    "unresolved-action-ref",
                    Severity.ERROR,
                    f"ContentPart action_id {ref_aid!r} does not resolve to any Action in the "
                    f"same logical step of trajectory {tid!r}.",
                    line=ref_line,
                    trajectory_id=tid,
                    action_id=ref_aid,
                    field_path=ref_path,
                )

    # step-count-mismatch: declared step_count vs serialized step rows.
    for tid, state in ctx.seen_trajectories.items():
        if state.step_count is not None and state.step_count != state.serialized_steps:
            emit(
                "step-count-mismatch",
                Severity.ERROR,
                f"Trajectory {tid!r} declared step_count ({state.step_count}) != serialized step "
                f"count ({state.serialized_steps}).",
                line=state.line,
                trajectory_id=tid,
                field_path="trajectory.step_count",
            )

    # lineage-cycle: cycle detection in parent_trajectory_id lineage edges (iterative 3-color DFS).
    color: dict[str, int] = {}
    cyclic_nodes: set[str] = set()
    for start_node in sorted(ctx.parent_edges):
        if color.get(start_node, 0) != 0:
            continue
        path_nodes: list[str] = []
        path_index: dict[str, int] = {}
        cur: str | None = start_node
        while cur is not None and cur in ctx.parent_edges:
            state_c = color.get(cur, 0)
            if state_c == 2:
                break
            if state_c == 1:
                cycle_start = path_index[cur]
                cycle = path_nodes[cycle_start:]
                cyclic_nodes.update(cycle)
                cycle_str = " -> ".join((*cycle, cur))
                anchor = min(
                    cycle,
                    key=lambda n: (
                        ctx.parent_edges[n][1]
                        if ctx.parent_edges[n][1] is not None
                        else sys.maxsize,
                        n,
                    ),
                )
                emit(
                    "lineage-cycle",
                    Severity.ERROR,
                    f"Cycle detected in parent_trajectory_id lineage: {cycle_str}.",
                    line=ctx.parent_edges[anchor][1],
                    trajectory_id=anchor,
                    field_path="trajectory.parent_trajectory_id",
                )
                break
            color[cur] = 1
            path_index[cur] = len(path_nodes)
            path_nodes.append(cur)
            cur = ctx.parent_edges[cur][0]
        for node in path_nodes:
            color[node] = 2

    # non-contiguous-step-id (Delta prefix coverage): verify every Delta child's effective
    # parent chain supplies contiguous steps 1..prefix_end (without forbidding valid late-tool
    # forks where first_step_id > parent_step_id + 1 as long as parent supplies 1..prefix_end).
    eff_max_cache: dict[str, int] = {}
    eff_visiting: set[str] = set()

    def _effective_contiguous_max(tid: str) -> int:
        if tid in eff_max_cache:
            return eff_max_cache[tid]
        if tid in eff_visiting or tid in cyclic_nodes:
            return 0
        state = ctx.seen_trajectories.get(tid)
        if state is None:
            return 0
        eff_visiting.add(tid)
        try:
            if state.parent_steps_excluded is not True:
                if (
                    state.serialized_steps > 0
                    and state.actual_first_step_id == 1
                    and state.contiguous_last_step_id is not None
                ):
                    result = state.contiguous_last_step_id
                else:
                    result = 0
            else:
                parent_id = state.parent_trajectory_id
                if (
                    parent_id is None
                    or parent_id not in ctx.seen_trajectories
                    or parent_id in cyclic_nodes
                ):
                    result = 0
                else:
                    parent_max = _effective_contiguous_max(parent_id)
                    if state.actual_first_step_id is not None:
                        prefix_end = state.actual_first_step_id - 1
                    elif state.first_step_id is not None:
                        prefix_end = state.first_step_id - 1
                    else:
                        prefix_end = state.parent_step_id or 0
                    if prefix_end <= parent_max:
                        if (
                            state.serialized_steps > 0
                            and state.actual_first_step_id == prefix_end + 1
                            and state.contiguous_last_step_id is not None
                        ):
                            result = state.contiguous_last_step_id
                        else:
                            result = prefix_end
                    else:
                        result = parent_max
            eff_max_cache[tid] = result
            return result
        finally:
            eff_visiting.remove(tid)

    for tid, state in ctx.seen_trajectories.items():
        if state.parent_steps_excluded is not True or tid in cyclic_nodes:
            continue
        parent_id = state.parent_trajectory_id
        if parent_id is None or parent_id not in ctx.seen_trajectories or parent_id in cyclic_nodes:
            continue
        if state.actual_first_step_id is not None:
            prefix_end = state.actual_first_step_id - 1
        elif state.first_step_id is not None:
            prefix_end = state.first_step_id - 1
        else:
            prefix_end = state.parent_step_id or 0
        if prefix_end <= 0:
            continue
        parent_max = _effective_contiguous_max(parent_id)
        if prefix_end > parent_max:
            emit(
                "non-contiguous-step-id",
                Severity.ERROR,
                f"Delta trajectory {tid!r} requires inherited steps 1..{prefix_end} from parent "
                f"{parent_id!r}, but parent chain only supplies steps 1..{parent_max}.",
                line=state.first_step_line or state.line,
                trajectory_id=tid,
                step_id=state.actual_first_step_id or state.first_step_id,
                field_path="step.step_id" if state.first_step_line else "trajectory.first_step_id",
            )

    for rule in custom_rules:
        emit.findings.extend(rule.finish(ctx))


# ---------------------------------------------------------------------------
# ATIF v1.x archival spec validator (v1-* rules, parity with validate-spec.mjs)
# ---------------------------------------------------------------------------

_V1_SCHEMA_VERSION_RE = re.compile(r"^ATIF-v1\.([0-8])\Z", re.ASCII)
_V1_URL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://.+")
_V1_ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\Z",
    re.ASCII,
)

_V1_TRAJECTORY_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "session_id",
        "trajectory_id",
        "agent",
        "steps",
        "notes",
        "final_metrics",
        "continued_trajectory_ref",
        "extra",
        "subagent_trajectories",
    }
)
_V1_AGENT_KEYS: frozenset[str] = frozenset(
    {"name", "version", "model_name", "tool_definitions", "extra"}
)
_V1_FINAL_METRICS_KEYS: frozenset[str] = frozenset(
    {
        "total_prompt_tokens",
        "total_completion_tokens",
        "total_cached_tokens",
        "total_cost_usd",
        "total_steps",
        "extra",
    }
)
_V1_STEP_KEYS: frozenset[str] = frozenset(
    {
        "step_id",
        "timestamp",
        "source",
        "model_name",
        "reasoning_effort",
        "message",
        "reasoning_content",
        "tool_calls",
        "observation",
        "metrics",
        "is_copied_context",
        "llm_call_count",
        "extra",
    }
)
_V1_AGENT_ONLY_STEP_FIELDS: tuple[str, ...] = (
    "model_name",
    "reasoning_effort",
    "reasoning_content",
    "tool_calls",
    "metrics",
)
_V1_TOOL_CALL_KEYS: frozenset[str] = frozenset(
    {"tool_call_id", "function_name", "arguments", "extra"}
)
_V1_METRICS_KEYS: frozenset[str] = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "cost_usd",
        "prompt_token_ids",
        "completion_token_ids",
        "logprobs",
        "extra",
    }
)
_V1_OBSERVATION_KEYS: frozenset[str] = frozenset({"results"})
_V1_OBSERVATION_RESULT_KEYS: frozenset[str] = frozenset(
    {"source_call_id", "content", "subagent_trajectory_ref", "extra"}
)
_V1_SUBAGENT_REF_KEYS: frozenset[str] = frozenset(
    {"trajectory_id", "session_id", "trajectory_path", "extra"}
)
_V1_CONTENT_PART_KEYS: frozenset[str] = frozenset({"type", "text", "source"})
_V1_IMAGE_SOURCE_KEYS: frozenset[str] = frozenset({"media_type", "path"})
_V1_AUDIO_SOURCE_KEYS: frozenset[str] = frozenset({"media_type", "path", "duration_sec"})
_V1_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)
_V1_AUDIO_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "audio/wav",
        "audio/mpeg",
        "audio/mp4",
        "audio/aac",
        "audio/ogg",
        "audio/flac",
        "audio/webm",
        "audio/aiff",
    }
)
_V1_AUDIO_MEDIA_TYPE_ALIASES: frozenset[str] = frozenset(
    {
        "audio/mp3",
        "audio/mpga",
        "audio/x-mpeg",
        "audio/x-wav",
        "audio/wave",
        "audio/vnd.wave",
        "audio/x-m4a",
        "audio/m4a",
        "audio/x-aac",
        "audio/x-flac",
        "audio/x-aiff",
    }
)


def _v1_is_int(value: Any) -> bool:
    return type(value) is int or (
        type(value) is float and math.isfinite(value) and value.is_integer()
    )


def _v1_is_num(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _v1_is_valid_media_path(value: Any) -> bool:
    if type(value) is not str or len(value) == 0:
        return False
    if "://" in value:
        return bool(_V1_URL_SCHEME_RE.match(value))
    return True


def _v1_is_valid_timestamp(value: Any) -> bool:
    if type(value) is not str or not _V1_ISO_TIMESTAMP_RE.match(value):
        return False
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def _v1_check_allowed_keys(
    obj: dict[Any, Any], allowed: frozenset[str], path: str, emit: _Emitter
) -> None:
    for key in obj:
        if key not in allowed:
            fp = _join_path(path, str(key))
            emit(
                "v1-invalid-trajectory",
                Severity.ERROR,
                f"Unexpected field {fp!r} (extra fields are forbidden in ATIF v1.x).",
                field_path=fp,
            )


def _v1_check_opt_str(
    obj: dict[Any, Any], key: str, path: str, rule_id: str, emit: _Emitter
) -> None:
    val = obj.get(key)
    if val is not None and type(val) is not str:
        fp = _join_path(path, key)
        emit(rule_id, Severity.ERROR, f"{fp}: must be a string if present.", field_path=fp)


def _v1_check_opt_obj(
    obj: dict[Any, Any], key: str, path: str, rule_id: str, emit: _Emitter
) -> None:
    val = obj.get(key)
    if val is not None and type(val) is not dict:
        fp = _join_path(path, key)
        emit(rule_id, Severity.ERROR, f"{fp}: must be a JSON object if present.", field_path=fp)


def _v1_check_opt_int(
    obj: dict[Any, Any],
    key: str,
    path: str,
    rule_id: str,
    emit: _Emitter,
    *,
    min_val: int | None = None,
) -> None:
    val = obj.get(key)
    if val is None:
        return
    fp = _join_path(path, key)
    if not _v1_is_int(val):
        emit(rule_id, Severity.ERROR, f"{fp}: must be an integer, got {val!r}.", field_path=fp)
    elif min_val is not None and val < min_val:
        emit(rule_id, Severity.ERROR, f"{fp}: must be >= {min_val}, got {val!r}.", field_path=fp)


def _v1_check_opt_num(
    obj: dict[Any, Any],
    key: str,
    path: str,
    rule_id: str,
    emit: _Emitter,
    *,
    min_val: int | float | None = None,
) -> None:
    val = obj.get(key)
    if val is None:
        return
    fp = _join_path(path, key)
    if not _v1_is_num(val):
        emit(
            rule_id,
            Severity.ERROR,
            f"{fp}: must be a finite number, got {val!r}.",
            field_path=fp,
        )
    elif min_val is not None and val < min_val:
        emit(rule_id, Severity.ERROR, f"{fp}: must be >= {min_val}, got {val!r}.", field_path=fp)


def _v1_validate_content_parts(
    parts: list[Any], minor: int, sv: Any, path: str, emit: _Emitter
) -> None:
    valid_types = ("text", "image", "audio") if minor >= 8 else ("text", "image")
    for idx, part in enumerate(parts):
        pp = f"{path}[{idx}]"
        if type(part) is not dict:
            emit(
                "v1-invalid-content-part", Severity.ERROR, f"{pp}: expected object.", field_path=pp
            )
            continue
        _v1_check_allowed_keys(part, _V1_CONTENT_PART_KEYS, pp, emit)
        ptype = part.get("type")
        if type(ptype) is not str or ptype not in valid_types:
            emit(
                "v1-invalid-content-part",
                Severity.ERROR,
                f"{pp}.type: invalid ContentPart type {ptype!r} for {sv!r}.",
                field_path=f"{pp}.type",
            )
            continue
        if ptype == "text":
            if type(part.get("text")) is not str:
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{pp}.text: required string when type='text'.",
                    field_path=f"{pp}.text",
                )
            if part.get("source") is not None:
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{pp}.source: not allowed when type='text'.",
                    field_path=f"{pp}.source",
                )
            continue
        if part.get("text") is not None:
            emit(
                "v1-invalid-content-part",
                Severity.ERROR,
                f"{pp}.text: not allowed when type={ptype!r}.",
                field_path=f"{pp}.text",
            )
        src = part.get("source")
        sp = f"{pp}.source"
        if type(src) is not dict:
            emit(
                "v1-invalid-content-part",
                Severity.ERROR,
                f"{sp}: required object when type={ptype!r}.",
                field_path=sp,
            )
            continue
        if ptype == "image":
            _v1_check_allowed_keys(src, _V1_IMAGE_SOURCE_KEYS, sp, emit)
            mt = src.get("media_type")
            if type(mt) is not str or mt not in _V1_IMAGE_MEDIA_TYPES:
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{sp}.media_type: unsupported image media_type {mt!r}.",
                    field_path=f"{sp}.media_type",
                )
            if not _v1_is_valid_media_path(src.get("path")):
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{sp}.path: required non-empty path or valid URL.",
                    field_path=f"{sp}.path",
                )
        else:
            _v1_check_allowed_keys(src, _V1_AUDIO_SOURCE_KEYS, sp, emit)
            mt = src.get("media_type")
            normalized = mt.strip().lower() if type(mt) is str else ""
            if (
                normalized not in _V1_AUDIO_MEDIA_TYPES
                and normalized not in _V1_AUDIO_MEDIA_TYPE_ALIASES
            ):
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{sp}.media_type: unsupported audio media_type {mt!r}.",
                    field_path=f"{sp}.media_type",
                )
            if not _v1_is_valid_media_path(src.get("path")):
                emit(
                    "v1-invalid-content-part",
                    Severity.ERROR,
                    f"{sp}.path: required non-empty path or valid URL.",
                    field_path=f"{sp}.path",
                )
            _v1_check_opt_num(src, "duration_sec", sp, "v1-invalid-content-part", emit, min_val=0)


def _v1_collect_embedded_ids(root: Any) -> set[str]:
    out: set[str] = set()
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > _MAX_V1_SUBAGENT_DEPTH or type(cur) is not dict:
            continue
        tid = cur.get("trajectory_id")
        if type(tid) is str and len(tid) > 0:
            out.add(tid)
        subs = cur.get("subagent_trajectories")
        if type(subs) is list:
            for sub in subs:
                stack.append((sub, depth + 1))
    return out


def _validate_v1_dict(
    doc: Any,
    emit: _Emitter,
    *,
    path_prefix: str = "",
    known_subagent_ids: set[str] | None = None,
    depth: int = 0,
) -> None:
    if depth > _MAX_V1_SUBAGENT_DEPTH:
        emit(
            "invalid-json",
            Severity.ERROR,
            "ATIF v1 subagent_trajectories nesting exceeds maximum depth "
            f"({_MAX_V1_SUBAGENT_DEPTH}).",
            field_path=path_prefix or None,
        )
        return
    if type(doc) is not dict:
        emit(
            "invalid-document-framing" if not path_prefix else "v1-invalid-subagent-ref",
            Severity.ERROR,
            f"{path_prefix or 'root'}: expected JSON object.",
            field_path=path_prefix or None,
        )
        return

    _v1_check_allowed_keys(doc, _V1_TRAJECTORY_KEYS, path_prefix, emit)

    sv = doc.get("schema_version")
    sv_match = _V1_SCHEMA_VERSION_RE.match(sv) if type(sv) is str else None
    if sv_match is None:
        fp = _join_path(path_prefix, "schema_version")
        emit(
            "v1-invalid-schema-version",
            Severity.ERROR,
            f"{fp}: expected ATIF-v1.0..ATIF-v1.8, got {sv!r}.",
            field_path=fp,
        )
    minor = int(sv_match.group(1)) if sv_match is not None else 8

    if minor <= 6:
        sid = doc.get("session_id")
        if type(sid) is not str or len(sid) == 0:
            fp = _join_path(path_prefix, "session_id")
            emit(
                "v1-invalid-session-id",
                Severity.ERROR,
                f"{fp}: required non-empty string in {sv!r}.",
                field_path=fp,
            )
    else:
        _v1_check_opt_str(doc, "session_id", path_prefix, "v1-invalid-session-id", emit)

    _v1_check_opt_str(doc, "trajectory_id", path_prefix, "v1-invalid-session-id", emit)
    _v1_check_opt_str(doc, "notes", path_prefix, "v1-invalid-trajectory", emit)
    _v1_check_opt_str(doc, "continued_trajectory_ref", path_prefix, "v1-invalid-trajectory", emit)
    _v1_check_opt_obj(doc, "extra", path_prefix, "v1-invalid-trajectory", emit)

    # Agent
    agent = doc.get("agent")
    ap = _join_path(path_prefix, "agent")
    if type(agent) is not dict:
        emit("v1-invalid-trajectory", Severity.ERROR, f"{ap}: required object.", field_path=ap)
    else:
        _v1_check_allowed_keys(agent, _V1_AGENT_KEYS, ap, emit)
        if type(agent.get("name")) is not str or len(agent["name"]) == 0:
            emit(
                "v1-invalid-trajectory",
                Severity.ERROR,
                f"{ap}.name: required non-empty string.",
                field_path=f"{ap}.name",
            )
        if type(agent.get("version")) is not str or len(agent["version"]) == 0:
            emit(
                "v1-invalid-trajectory",
                Severity.ERROR,
                f"{ap}.version: required non-empty string.",
                field_path=f"{ap}.version",
            )
        _v1_check_opt_str(agent, "model_name", ap, "v1-invalid-trajectory", emit)
        tool_defs = agent.get("tool_definitions")
        if tool_defs is not None:
            if type(tool_defs) is not list:
                emit(
                    "v1-invalid-trajectory",
                    Severity.ERROR,
                    f"{ap}.tool_definitions: must be an array if present.",
                    field_path=f"{ap}.tool_definitions",
                )
            else:
                for ti, td in enumerate(tool_defs):
                    if type(td) is not dict:
                        emit(
                            "v1-invalid-trajectory",
                            Severity.ERROR,
                            f"{ap}.tool_definitions[{ti}]: expected object.",
                            field_path=f"{ap}.tool_definitions[{ti}]",
                        )
        _v1_check_opt_obj(agent, "extra", ap, "v1-invalid-trajectory", emit)

    # FinalMetrics
    fm = doc.get("final_metrics")
    if fm is not None:
        fp = _join_path(path_prefix, "final_metrics")
        if type(fm) is not dict:
            emit("v1-invalid-trajectory", Severity.ERROR, f"{fp}: expected object.", field_path=fp)
        else:
            _v1_check_allowed_keys(fm, _V1_FINAL_METRICS_KEYS, fp, emit)
            _v1_check_opt_int(fm, "total_prompt_tokens", fp, "v1-invalid-trajectory", emit)
            _v1_check_opt_int(fm, "total_completion_tokens", fp, "v1-invalid-trajectory", emit)
            _v1_check_opt_int(fm, "total_cached_tokens", fp, "v1-invalid-trajectory", emit)
            _v1_check_opt_num(fm, "total_cost_usd", fp, "v1-invalid-trajectory", emit)
            _v1_check_opt_int(fm, "total_steps", fp, "v1-invalid-trajectory", emit, min_val=0)
            _v1_check_opt_obj(fm, "extra", fp, "v1-invalid-trajectory", emit)

    embedded_ids = (
        known_subagent_ids if known_subagent_ids is not None else _v1_collect_embedded_ids(doc)
    )

    # Steps
    steps = doc.get("steps")
    steps_path = _join_path(path_prefix, "steps")
    if type(steps) is not list or len(steps) == 0:
        emit(
            "v1-invalid-step",
            Severity.ERROR,
            f"{steps_path}: required non-empty array.",
            field_path=steps_path,
        )
    else:
        for i, step in enumerate(steps):
            sp = f"{steps_path}[{i}]"
            if type(step) is not dict:
                emit("v1-invalid-step", Severity.ERROR, f"{sp}: expected object.", field_path=sp)
                continue
            _v1_check_allowed_keys(step, _V1_STEP_KEYS, sp, emit)

            raw_sid = step.get("step_id")
            if type(raw_sid) is bool or not _v1_is_int(raw_sid) or raw_sid != i + 1:
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.step_id: expected sequential {i + 1}, got {raw_sid!r}.",
                    field_path=f"{sp}.step_id",
                )

            if step.get("timestamp") is not None and not _v1_is_valid_timestamp(
                step.get("timestamp")
            ):
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.timestamp: invalid ISO 8601 timestamp {step.get('timestamp')!r}.",
                    field_path=f"{sp}.timestamp",
                )

            source = step.get("source")
            if type(source) is not str or source not in _ENUM_STEP_SOURCE:
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.source: expected 'system'|'user'|'agent', got {source!r}.",
                    field_path=f"{sp}.source",
                )

            _v1_check_opt_str(step, "model_name", sp, "v1-invalid-step", emit)
            reff = step.get("reasoning_effort")
            if reff is not None and type(reff) is not str and not _v1_is_num(reff):
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.reasoning_effort: must be a string or finite number if present.",
                    field_path=f"{sp}.reasoning_effort",
                )
            _v1_check_opt_str(step, "reasoning_content", sp, "v1-invalid-step", emit)
            icc = step.get("is_copied_context")
            if icc is not None and type(icc) is not bool:
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.is_copied_context: must be a boolean if present.",
                    field_path=f"{sp}.is_copied_context",
                )
            _v1_check_opt_int(
                step, "llm_call_count", sp, "v1-invalid-llm-call-count", emit, min_val=0
            )
            _v1_check_opt_obj(step, "extra", sp, "v1-invalid-step", emit)

            if source != "agent":
                for field_name in _V1_AGENT_ONLY_STEP_FIELDS:
                    if step.get(field_name) is not None:
                        emit(
                            "v1-invalid-step",
                            Severity.ERROR,
                            f"{sp}.{field_name}: only allowed when source is 'agent'.",
                            field_path=f"{sp}.{field_name}",
                        )
            elif (
                type(step.get("llm_call_count")) is not bool
                and _v1_is_int(step.get("llm_call_count"))
                and step.get("llm_call_count") == 0
            ):
                for field_name in ("metrics", "reasoning_content"):
                    if step.get(field_name) is not None:
                        emit(
                            "v1-invalid-llm-call-count",
                            Severity.ERROR,
                            f"{sp}.{field_name}: must be absent when llm_call_count is 0 on an "
                            "agent step.",
                            field_path=f"{sp}.{field_name}",
                        )

            msg = step.get("message")
            if type(msg) is not str and type(msg) is not list:
                emit(
                    "v1-invalid-step",
                    Severity.ERROR,
                    f"{sp}.message: required string or ContentPart[].",
                    field_path=f"{sp}.message",
                )
            elif type(msg) is list:
                _v1_validate_content_parts(msg, minor, sv, f"{sp}.message", emit)

            step_tool_call_ids: set[str] = set()
            tool_calls = step.get("tool_calls")
            if tool_calls is not None:
                if type(tool_calls) is not list:
                    emit(
                        "v1-invalid-tool-or-observation",
                        Severity.ERROR,
                        f"{sp}.tool_calls: expected array.",
                        field_path=f"{sp}.tool_calls",
                    )
                else:
                    for ti, tc in enumerate(tool_calls):
                        tcp = f"{sp}.tool_calls[{ti}]"
                        if type(tc) is not dict:
                            emit(
                                "v1-invalid-tool-or-observation",
                                Severity.ERROR,
                                f"{tcp}: expected object.",
                                field_path=tcp,
                            )
                            continue
                        _v1_check_allowed_keys(tc, _V1_TOOL_CALL_KEYS, tcp, emit)
                        tc_id = tc.get("tool_call_id")
                        if type(tc_id) is not str:
                            emit(
                                "v1-invalid-tool-or-observation",
                                Severity.ERROR,
                                f"{tcp}.tool_call_id: required string.",
                                field_path=f"{tcp}.tool_call_id",
                            )
                        else:
                            step_tool_call_ids.add(tc_id)
                        if type(tc.get("function_name")) is not str:
                            emit(
                                "v1-invalid-tool-or-observation",
                                Severity.ERROR,
                                f"{tcp}.function_name: required string.",
                                field_path=f"{tcp}.function_name",
                            )
                        if type(tc.get("arguments")) is not dict:
                            emit(
                                "v1-invalid-tool-or-observation",
                                Severity.ERROR,
                                f"{tcp}.arguments: required JSON object.",
                                field_path=f"{tcp}.arguments",
                            )
                        _v1_check_opt_obj(tc, "extra", tcp, "v1-invalid-tool-or-observation", emit)

            metrics = step.get("metrics")
            if metrics is not None:
                mp = f"{sp}.metrics"
                if type(metrics) is not dict:
                    emit(
                        "v1-invalid-step", Severity.ERROR, f"{mp}: expected object.", field_path=mp
                    )
                else:
                    _v1_check_allowed_keys(metrics, _V1_METRICS_KEYS, mp, emit)
                    _v1_check_opt_int(metrics, "prompt_tokens", mp, "v1-invalid-step", emit)
                    _v1_check_opt_int(metrics, "completion_tokens", mp, "v1-invalid-step", emit)
                    _v1_check_opt_int(metrics, "cached_tokens", mp, "v1-invalid-step", emit)
                    _v1_check_opt_num(metrics, "cost_usd", mp, "v1-invalid-step", emit)
                    for arr_key in ("prompt_token_ids", "completion_token_ids"):
                        arr = metrics.get(arr_key)
                        if arr is not None and (
                            type(arr) is not list or not all(_v1_is_int(v) for v in arr)
                        ):
                            emit(
                                "v1-invalid-step",
                                Severity.ERROR,
                                f"{mp}.{arr_key}: must be an array of integers.",
                                field_path=f"{mp}.{arr_key}",
                            )
                    logprobs = metrics.get("logprobs")
                    if logprobs is not None and (
                        type(logprobs) is not list or not all(_v1_is_num(v) for v in logprobs)
                    ):
                        emit(
                            "v1-invalid-step",
                            Severity.ERROR,
                            f"{mp}.logprobs: must be an array of finite numbers.",
                            field_path=f"{mp}.logprobs",
                        )
                    _v1_check_opt_obj(metrics, "extra", mp, "v1-invalid-step", emit)

            obs = step.get("observation")
            if obs is not None:
                op = f"{sp}.observation"
                if type(obs) is not dict:
                    emit(
                        "v1-invalid-tool-or-observation",
                        Severity.ERROR,
                        f"{op}: expected object.",
                        field_path=op,
                    )
                else:
                    _v1_check_allowed_keys(obs, _V1_OBSERVATION_KEYS, op, emit)
                    results = obs.get("results")
                    if type(results) is not list:
                        emit(
                            "v1-invalid-tool-or-observation",
                            Severity.ERROR,
                            f"{op}.results: required array.",
                            field_path=f"{op}.results",
                        )
                    else:
                        for ri, res in enumerate(results):
                            rp = f"{op}.results[{ri}]"
                            if type(res) is not dict:
                                emit(
                                    "v1-invalid-tool-or-observation",
                                    Severity.ERROR,
                                    f"{rp}: expected object.",
                                    field_path=rp,
                                )
                                continue
                            _v1_check_allowed_keys(res, _V1_OBSERVATION_RESULT_KEYS, rp, emit)
                            _v1_check_opt_str(
                                res, "source_call_id", rp, "v1-invalid-tool-or-observation", emit
                            )
                            scid = res.get("source_call_id")
                            if type(scid) is str and scid not in step_tool_call_ids:
                                emit(
                                    "v1-invalid-tool-or-observation",
                                    Severity.ERROR,
                                    f"{rp}.source_call_id: {scid!r} not found in {sp}.tool_calls.",
                                    field_path=f"{rp}.source_call_id",
                                )
                            rc = res.get("content")
                            if rc is not None:
                                if type(rc) is not str and type(rc) is not list:
                                    emit(
                                        "v1-invalid-tool-or-observation",
                                        Severity.ERROR,
                                        f"{rp}.content: expected string or ContentPart[].",
                                        field_path=f"{rp}.content",
                                    )
                                elif type(rc) is list:
                                    _v1_validate_content_parts(rc, minor, sv, f"{rp}.content", emit)
                            _v1_check_opt_obj(
                                res, "extra", rp, "v1-invalid-tool-or-observation", emit
                            )
                            refs = res.get("subagent_trajectory_ref")
                            if refs is not None:
                                if type(refs) is not list:
                                    emit(
                                        "v1-invalid-subagent-ref",
                                        Severity.ERROR,
                                        f"{rp}.subagent_trajectory_ref: expected array.",
                                        field_path=f"{rp}.subagent_trajectory_ref",
                                    )
                                else:
                                    for sri, ref in enumerate(refs):
                                        srp = f"{rp}.subagent_trajectory_ref[{sri}]"
                                        if type(ref) is not dict:
                                            emit(
                                                "v1-invalid-subagent-ref",
                                                Severity.ERROR,
                                                f"{srp}: expected object.",
                                                field_path=srp,
                                            )
                                            continue
                                        _v1_check_allowed_keys(
                                            ref, _V1_SUBAGENT_REF_KEYS, srp, emit
                                        )
                                        _v1_check_opt_str(
                                            ref,
                                            "trajectory_id",
                                            srp,
                                            "v1-invalid-subagent-ref",
                                            emit,
                                        )
                                        _v1_check_opt_str(
                                            ref, "session_id", srp, "v1-invalid-subagent-ref", emit
                                        )
                                        _v1_check_opt_str(
                                            ref,
                                            "trajectory_path",
                                            srp,
                                            "v1-invalid-subagent-ref",
                                            emit,
                                        )
                                        _v1_check_opt_obj(
                                            ref, "extra", srp, "v1-invalid-subagent-ref", emit
                                        )
                                        ref_tid = ref.get("trajectory_id")
                                        ref_path = ref.get("trajectory_path")
                                        if minor >= 7 and ref_tid is None and ref_path is None:
                                            emit(
                                                "v1-invalid-subagent-ref",
                                                Severity.ERROR,
                                                f"{srp}: must specify at least one of "
                                                "trajectory_id or trajectory_path.",
                                                field_path=srp,
                                            )
                                        if (
                                            minor >= 7
                                            and type(ref_tid) is str
                                            and len(ref_tid) > 0
                                            and ref_path is None
                                            and ref_tid not in embedded_ids
                                        ):
                                            emit(
                                                "v1-invalid-subagent-ref",
                                                Severity.ERROR,
                                                f"{srp}: trajectory_id {ref_tid!r} not found in "
                                                "subagent_trajectories.",
                                                field_path=f"{srp}.trajectory_id",
                                            )

    # Embedded subagent_trajectories
    subs = doc.get("subagent_trajectories")
    if subs is not None:
        subs_path = _join_path(path_prefix, "subagent_trajectories")
        if type(subs) is not list:
            emit(
                "v1-invalid-subagent-ref",
                Severity.ERROR,
                f"{subs_path}: expected array.",
                field_path=subs_path,
            )
        else:
            seen_sub_ids: set[str] = set()
            for idx, sub in enumerate(subs):
                sub_path = f"{subs_path}[{idx}]"
                if type(sub) is dict:
                    sub_tid = sub.get("trajectory_id")
                    if type(sub_tid) is not str or len(sub_tid) == 0:
                        emit(
                            "v1-invalid-subagent-ref",
                            Severity.ERROR,
                            f"{sub_path}.trajectory_id: required non-empty string for embedded "
                            "subagents.",
                            field_path=f"{sub_path}.trajectory_id",
                        )
                    elif sub_tid in seen_sub_ids:
                        emit(
                            "v1-invalid-subagent-ref",
                            Severity.ERROR,
                            f"{sub_path}.trajectory_id: duplicate trajectory_id {sub_tid!r} "
                            "within subagent_trajectories.",
                            field_path=f"{sub_path}.trajectory_id",
                        )
                    else:
                        seen_sub_ids.add(sub_tid)
                _validate_v1_dict(
                    sub,
                    emit,
                    path_prefix=sub_path,
                    known_subagent_ids=embedded_ids,
                    depth=depth + 1,
                )


# ---------------------------------------------------------------------------
# Tolerant streaming NDJSON / JSON readers
# ---------------------------------------------------------------------------


def _iter_raw_iterable_lines(
    lines: Iterable[bytes | str], *, limits: ReadLimits
) -> Iterator[tuple[int, bytes]]:
    """Yield ``(line_no, cleaned_bytes)`` from an ``Iterable[bytes | str]`` under ``limits``."""
    total_bytes = 0
    bom_checked = False
    for line_no, item in enumerate(lines, start=1):
        if isinstance(item, bytes):
            raw = item
        elif isinstance(item, str):
            raw = _encode_text_preserving_surrogates(item)
        else:
            raise TypeError(
                f"Expected bytes or str from line iterable at line {line_no}, got "
                f"{type(item).__name__}"
            )
        total_bytes += len(raw)
        _raise_if_over_budget(total_bytes, limits)
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        cleaned = _strip_optional_cr(raw)
        if not bom_checked:
            bom_checked = True
            if cleaned.startswith(_UTF8_BOM):
                cleaned = cleaned[len(_UTF8_BOM) :]
        if len(cleaned) > limits.max_line_bytes:
            raise LimitExceededError(
                f"line {line_no}: line length ({len(cleaned)} bytes) exceeds "
                f"max_line_bytes ({limits.max_line_bytes})"
            )
        if cleaned.strip():
            yield line_no, cleaned


def _parse_finite_json_float(token: str) -> float:
    """Parse a JSON float token and reject IEEE-754 overflow (e.g. ``1e400`` -> ``inf``)."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite or overflowed float {token!r} is not permitted (RFC 8259)")
    return value


def _parse_json_strict(raw: bytes) -> tuple[Any, str | None]:
    """Decode UTF-8 and parse RFC 8259 JSON strictly, returning ``(value, error_message)``."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"Invalid UTF-8: {exc}"
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_json_float,
        )
    except RecursionError as exc:
        return None, f"JSON nesting depth exceeded: {exc}"
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"Invalid JSON: {exc}"
    return parsed, None


def _read_all_strip_bom(reader: _ByteReader, limits: ReadLimits) -> bytes:
    """Read a bounded document from ``reader``, converting gzip errors and stripping UTF-8 BOM."""
    try:
        full_bytes = _read_bounded_all(reader, limits)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise AtifDecodeError(f"Truncated or corrupt gzip stream: {exc}", line=1) from exc
    return full_bytes[len(_UTF8_BOM) :] if full_bytes.startswith(_UTF8_BOM) else full_bytes


def _iter_lines_from_reader(reader: _ByteReader, limits: ReadLimits) -> Iterator[tuple[int, bytes]]:
    """Yield ``(line_no, raw_line)`` from ``reader`` strictly under ``limits``."""
    for line_no, raw_line, _ in _iter_physical_lines(
        reader,
        limits=limits,
        allow_truncated_gzip=False,
        on_finding=None,
    ):
        yield line_no, raw_line


def _run_v2_line_stream(
    line_iter: Iterable[tuple[int, bytes]],
    *,
    ctx: ValidationContext,
    emit: _Emitter,
    custom_rules: Sequence[Rule],
) -> None:
    saw_any = False
    for line_no, raw_line in line_iter:
        saw_any = True
        parsed, err = _parse_json_strict(raw_line)
        if err is not None:
            emit("invalid-json", Severity.ERROR, err, line=line_no)
            if ctx.record_count == 0:
                ctx.record_count = 1
                if ctx.document_type is None and ctx.expected_format is not None:
                    ctx.document_type = (
                        "events" if ctx.expected_format == "v2_events" else "trajectories"
                    )
                    ctx.format = ctx.expected_format
            continue
        if type(parsed) is not dict:
            emit(
                "invalid-document-framing",
                Severity.ERROR,
                f"Expected JSON object record, got {type(parsed).__name__}.",
                line=line_no,
            )
            if ctx.record_count == 0:
                ctx.record_count = 1
            continue
        _process_v2_raw_record(
            parsed,
            ctx=ctx,
            line=line_no,
            emit=emit,
            custom_rules=custom_rules,
            check_freeform_floats=False,
        )
    if not saw_any:
        emit("invalid-document-framing", Severity.ERROR, "Empty ATIF document.", line=1)
        return
    _finish_v2(ctx, emit, custom_rules)


def _validate_from_byte_reader(
    reader: _ByteReader,
    *,
    expected_format: FormatKind | None,
    limits: ReadLimits,
    emit: _Emitter,
    custom_rules: Sequence[Rule],
) -> None:
    ctx = ValidationContext(expected_format=expected_format)

    if expected_format == "v1_trajectory":
        ctx.format = "v1_trajectory"
        stripped = _read_all_strip_bom(reader, limits)
        if not stripped.strip():
            emit("invalid-document-framing", Severity.ERROR, "Empty ATIF document.", line=1)
            return
        parsed, err = _parse_json_strict(stripped)
        if err is not None:
            emit("invalid-json", Severity.ERROR, err, line=1)
            return
        if type(parsed) is not dict:
            emit(
                "invalid-document-framing",
                Severity.ERROR,
                "Expected top-level JSON object for ATIF v1 document, got "
                f"{type(parsed).__name__}.",
                line=1,
            )
            return
        _validate_v1_dict(parsed, emit)
        for rule in custom_rules:
            emit.findings.extend(rule.finish(ctx))
        return

    if expected_format in ("v2_events", "v2_trajectories"):
        ctx.format = expected_format
        _run_v2_line_stream(
            _iter_lines_from_reader(reader, limits),
            ctx=ctx,
            emit=emit,
            custom_rules=custom_rules,
        )
        return

    # Auto-detect format tolerantly without raising on invalid document headers.
    first_raw, trailing, exceeded_line_limit, deferred_err = _read_first_line_for_detect(
        reader, limits
    )
    replay_inner: _ByteReader = _FailingReader(deferred_err) if deferred_err is not None else reader
    replay = _PrefixedByteReader(first_raw + trailing, replay_inner)

    if exceeded_line_limit:
        if limits.max_document_bytes > limits.max_line_bytes:
            stripped = _read_all_strip_bom(replay, limits)
            parsed, err = _parse_json_strict(stripped)
            if (
                err is None
                and type(parsed) is dict
                and (
                    (
                        type(parsed.get("schema_version")) is str
                        and parsed["schema_version"].startswith("ATIF-v1")
                    )
                    or "steps" in parsed
                    or "agent" in parsed
                )
            ):
                ctx.format = "v1_trajectory"
                _validate_v1_dict(parsed, emit)
                for rule in custom_rules:
                    emit.findings.extend(rule.finish(ctx))
                return
        raise LimitExceededError(f"line 1: line exceeds max_line_bytes ({limits.max_line_bytes})")

    line1 = _strip_optional_cr(first_raw[:-1] if first_raw.endswith(b"\n") else first_raw)
    if line1.startswith(_UTF8_BOM):
        line1 = line1[len(_UTF8_BOM) :]

    if not line1.strip():
        stripped = _read_all_strip_bom(replay, limits)
        if not stripped.strip():
            emit("invalid-document-framing", Severity.ERROR, "Empty ATIF document.", line=1)
            return
        parsed, err = _parse_json_strict(stripped)
        if err is None:
            _validate_single_json_doc(parsed, ctx=ctx, emit=emit, custom_rules=custom_rules)
            return
        _run_v2_line_stream(
            _iter_lines_from_reader(_PrefixedByteReader(stripped, _EmptyReader()), limits),
            ctx=ctx,
            emit=emit,
            custom_rules=custom_rules,
        )
        return

    parsed_l1, err_l1 = _parse_json_strict(line1)
    if err_l1 is None:
        if type(parsed_l1) is dict:
            if parsed_l1.get("type") == "meta":
                _run_v2_line_stream(
                    _iter_lines_from_reader(replay, limits),
                    ctx=ctx,
                    emit=emit,
                    custom_rules=custom_rules,
                )
                return
            sv = parsed_l1.get("schema_version")
            if (type(sv) is str and sv.startswith("ATIF-v1")) or (
                parsed_l1.get("type") is None and ("steps" in parsed_l1 or "agent" in parsed_l1)
            ):
                # Read remainder to confirm single JSON document (reject trailing garbage).
                stripped = _read_all_strip_bom(replay, limits)
                full_doc, full_err = _parse_json_strict(stripped)
                if full_err is not None:
                    emit("invalid-json", Severity.ERROR, full_err, line=1)
                    return
                ctx.format = "v1_trajectory"
                _validate_v1_dict(full_doc, emit)
                for rule in custom_rules:
                    emit.findings.extend(rule.finish(ctx))
                return
            # Otherwise treat as v2 NDJSON (e.g. headerless stream starting with type='event').
            _run_v2_line_stream(
                _iter_lines_from_reader(replay, limits),
                ctx=ctx,
                emit=emit,
                custom_rules=custom_rules,
            )
            return

        # Non-object JSON on line 1: run line stream so collect-all catches any later lines too.
        _run_v2_line_stream(
            _iter_lines_from_reader(replay, limits),
            ctx=ctx,
            emit=emit,
            custom_rules=custom_rules,
        )
        return

    # Line 1 failed single-line JSON parse: distinguish pretty-printed single JSON from broken
    # NDJSON line 1 without buffering the entire stream when line 2 is already an NDJSON record.
    if not line1.lstrip().startswith((b"{", b"[")):
        _run_v2_line_stream(
            _iter_lines_from_reader(replay, limits),
            ctx=ctx,
            emit=emit,
            custom_rules=custom_rules,
        )
        return

    peeked_chunks: list[bytes] = [first_raw]
    peeked_bytes = len(first_raw)
    peek_trailing = trailing
    peek_err: BaseException | None = deferred_err
    peek_is_v2_stream = False

    while True:
        _raise_if_over_budget(peeked_bytes, limits)
        step_inner: _ByteReader = _FailingReader(peek_err) if peek_err is not None else reader
        step_reader = _PrefixedByteReader(peek_trailing, step_inner)
        next_raw, next_trailing, exceeded_next, next_err = _read_first_line_for_detect(
            step_reader, limits
        )
        peek_trailing = next_trailing
        peek_err = next_err
        if not next_raw:
            break
        peeked_chunks.append(next_raw)
        peeked_bytes += len(next_raw)
        if exceeded_next:
            break
        next_line = _strip_optional_cr(next_raw[:-1] if next_raw.endswith(b"\n") else next_raw)
        if not next_line.strip():
            continue
        parsed_next, err_next = _parse_json_strict(next_line)
        if (
            err_next is None
            and type(parsed_next) is dict
            and parsed_next.get("type") in _KNOWN_RECORD_TYPES
        ):
            peek_is_v2_stream = True
        break

    replay2_inner: _ByteReader = _FailingReader(peek_err) if peek_err is not None else reader
    replay2 = _PrefixedByteReader(b"".join(peeked_chunks) + peek_trailing, replay2_inner)
    if peek_is_v2_stream:
        _run_v2_line_stream(
            _iter_lines_from_reader(replay2, limits),
            ctx=ctx,
            emit=emit,
            custom_rules=custom_rules,
        )
        return

    stripped = _read_all_strip_bom(replay2, limits)
    full_doc, full_err = _parse_json_strict(stripped)
    if full_err is None:
        _validate_single_json_doc(full_doc, ctx=ctx, emit=emit, custom_rules=custom_rules)
        return
    emit("invalid-json", Severity.ERROR, err_l1, line=1)


def _validate_single_json_doc(
    parsed: Any,
    *,
    ctx: ValidationContext,
    emit: _Emitter,
    custom_rules: Sequence[Rule],
) -> None:
    if type(parsed) is not dict:
        emit(
            "invalid-document-framing",
            Severity.ERROR,
            f"Expected top-level JSON object for ATIF document, got {type(parsed).__name__}.",
            line=1,
        )
        return
    if parsed.get("type") == "meta":
        emit(
            "invalid-document-framing",
            Severity.ERROR,
            "Pretty-printed ATIF v2 JSON is not valid; ATIF v2 documents must use single-line "
            "NDJSON records.",
            line=1,
        )
        return
    ctx.format = "v1_trajectory"
    _validate_v1_dict(parsed, emit)
    for rule in custom_rules:
        emit.findings.extend(rule.finish(ctx))


# ---------------------------------------------------------------------------
# Public Validator class & module-level convenience functions
# ---------------------------------------------------------------------------


def _validate_format_arg(format_arg: FormatKind | None) -> None:
    if format_arg is not None and format_arg not in _VALID_FORMAT_KINDS:
        raise ValueError(
            f"Invalid format {format_arg!r}; expected 'v1_trajectory', 'v2_events', or "
            "'v2_trajectories'."
        )


class Validator:
    """Configurable ATIF v1.x / v2.0 wire-level and in-memory document validator."""

    def __init__(self, rules: Sequence[Rule] | None = None) -> None:
        resolved = list(default_rules()) if rules is None else list(rules)
        for rule in resolved:
            if not isinstance(rule, Rule):
                raise TypeError(
                    f"Validation rule {rule!r} does not satisfy the atif.validation.Rule protocol."
                )
        self._rules: tuple[Rule, ...] = tuple(resolved)
        self._active_builtin_ids: frozenset[str] = frozenset(
            r.id for r in self._rules if isinstance(r, _BuiltinRule) and r.id in _BUILTIN_RULE_IDS
        )
        self._custom_rules: tuple[Rule, ...] = tuple(
            r for r in self._rules if not isinstance(r, _BuiltinRule)
        )

    @property
    def rules(self) -> tuple[Rule, ...]:
        """Immutable tuple of active :class:`Rule` instances configured on this validator."""
        return self._rules

    def validate(
        self,
        source: ValidationSource,
        *,
        format: FormatKind | None = None,
        limits: ReadLimits = DEFAULT_LIMITS,
    ) -> list[Finding]:
        """Validate a raw ATIF path, stream, bytes buffer, or iterable of NDJSON lines.

        ``str`` arguments are **always** treated as filesystem paths (matching
        :func:`atif.load`); use :meth:`validate_bytes` for raw in-memory JSON strings.
        ``bytes`` / ``bytearray`` buffers are accepted directly as raw document bytes.

        Document content defects are returned as :class:`~atif.findings.Finding` objects in
        deterministic document-position-first order. Unreadable or unsupported transport
        inputs (missing files, zstd/tar wrappers, corrupt/truncated gzip streams, or inputs
        exceeding ``limits``) raise the corresponding exception.
        """
        _validate_format_arg(format)
        emit = _Emitter(self._active_builtin_ids)

        if isinstance(source, (bytes, bytearray)):
            with _open_source(io.BytesIO(bytes(source)), restore_seekable=False) as (raw_reader, _):
                unwrapped, _ = _unwrap_compression(raw_reader, limits)
                _validate_from_byte_reader(
                    unwrapped,
                    expected_format=format,
                    limits=limits,
                    emit=emit,
                    custom_rules=self._custom_rules,
                )
            return _sort_findings(emit.findings)

        if isinstance(source, (str, Path)) or hasattr(source, "read"):
            stream_source: Any = source
            with _open_source(stream_source, restore_seekable=False) as (raw_reader, _):
                unwrapped, _ = _unwrap_compression(raw_reader, limits)
                _validate_from_byte_reader(
                    unwrapped,
                    expected_format=format,
                    limits=limits,
                    emit=emit,
                    custom_rules=self._custom_rules,
                )
            return _sort_findings(emit.findings)

        if isinstance(source, Iterable):
            if format == "v1_trajectory":
                # Buffer raw lines bounded by ReadLimits and validate as single v1 JSON doc.
                buf = bytearray()
                for line_no, item in enumerate(source, start=1):
                    if isinstance(item, bytes):
                        chunk = item
                    elif isinstance(item, str):
                        chunk = _encode_text_preserving_surrogates(item)
                    else:
                        raise TypeError(
                            f"Expected bytes or str from line iterable at line {line_no}, got "
                            f"{type(item).__name__}"
                        )
                    buf.extend(chunk)
                    if not chunk.endswith(b"\n"):
                        buf.append(10)
                    _raise_if_over_budget(len(buf), limits)
                _validate_from_byte_reader(
                    _PrefixedByteReader(bytes(buf), _EmptyReader()),
                    expected_format="v1_trajectory",
                    limits=limits,
                    emit=emit,
                    custom_rules=self._custom_rules,
                )
                return _sort_findings(emit.findings)

            ctx = ValidationContext(
                format=format,
                expected_format=format,
            )
            _run_v2_line_stream(
                _iter_raw_iterable_lines(source, limits=limits),
                ctx=ctx,
                emit=emit,
                custom_rules=self._custom_rules,
            )
            return _sort_findings(emit.findings)

        raise TypeError(
            f"Unsupported validation source type {type(source).__name__}; expected Path, str path, "
            "bytes, binary/text stream, or Iterable[bytes | str]."
        )

    def validate_bytes(
        self,
        data: bytes | bytearray | str,
        *,
        format: FormatKind | None = None,
        limits: ReadLimits = DEFAULT_LIMITS,
    ) -> list[Finding]:
        """Validate an in-memory ``bytes``, ``bytearray``, or raw JSON/NDJSON ``str`` payload."""
        if isinstance(data, str):
            raw = _encode_text_preserving_surrogates(data)
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raise TypeError(f"validate_bytes() expects bytes or str, got {type(data).__name__}")
        return self.validate(raw, format=format, limits=limits)

    def validate_document(self, doc: ValidatableDocument) -> list[Finding]:
        """Validate an in-memory v1.x or v2.0 ATIF document object.

        For ATIF v2 documents, records are evaluated in ``doc.to_records()`` order with
        1-based logical record positions assigned to ``Finding.line``.
        """
        emit = _Emitter(self._active_builtin_ids)

        if isinstance(doc, (AtifEventsDocument, AtifTrajectoriesDocument)):
            expected: FormatKind = (
                "v2_events" if isinstance(doc, AtifEventsDocument) else "v2_trajectories"
            )
            ctx = ValidationContext(format=expected, expected_format=expected)
            records = doc.to_records()
            if not records:
                emit("invalid-document-framing", Severity.ERROR, "Empty ATIF document.", line=1)
                return _sort_findings(emit.findings)
            for idx, record in enumerate(records, start=1):
                try:
                    raw_dict = record.model_dump(mode="python", exclude_none=True)
                except (PydanticSerializationError, RecursionError) as exc:
                    emit(
                        "invalid-json",
                        Severity.ERROR,
                        f"Nesting depth or serialization limit exceeded: {exc}",
                        line=idx,
                        trajectory_id=getattr(record, "trajectory_id", None),
                    )
                    if ctx.record_count == 0:
                        ctx.record_count = 1
                    continue
                _process_v2_raw_record(
                    raw_dict,
                    ctx=ctx,
                    line=idx,
                    emit=emit,
                    custom_rules=self._custom_rules,
                    check_freeform_floats=True,
                    parsed_record=record,
                )
            _finish_v2(ctx, emit, self._custom_rules)
            return _sort_findings(emit.findings)

        # Lazy import keeps `atif.v1` unimported when validating only v2 documents.
        from atif.v1.trajectory import Trajectory as V1Trajectory

        if isinstance(doc, V1Trajectory):
            ctx = ValidationContext(format="v1_trajectory", expected_format="v1_trajectory")
            try:
                raw_v1 = doc.model_dump(mode="python", exclude_none=True)
            except (PydanticSerializationError, RecursionError) as exc:
                emit(
                    "invalid-json",
                    Severity.ERROR,
                    f"Nesting depth or serialization limit exceeded: {exc}",
                )
                return _sort_findings(emit.findings)
            _check_freeform_finite(
                raw_v1,
                path="",
                line=None,
                trajectory_id=None,
                step_id=None,
                action_id=None,
                emit=emit,
            )
            _validate_v1_dict(raw_v1, emit)
            for rule in self._custom_rules:
                emit.findings.extend(rule.finish(ctx))
            return _sort_findings(emit.findings)

        raise TypeError(
            f"Unsupported document type {type(doc).__name__}; expected atif.v1.Trajectory, "
            "atif.v2.AtifEventsDocument, or atif.v2.AtifTrajectoriesDocument."
        )


def validate(
    source: ValidationSource,
    *,
    rules: Sequence[Rule] | None = None,
    format: FormatKind | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> list[Finding]:
    """Validate a raw ATIF path, stream, bytes buffer, or line iterable and return all findings."""
    return Validator(rules=rules).validate(source, format=format, limits=limits)


def validate_bytes(
    data: bytes | bytearray | str,
    *,
    rules: Sequence[Rule] | None = None,
    format: FormatKind | None = None,
    limits: ReadLimits = DEFAULT_LIMITS,
) -> list[Finding]:
    """Validate an in-memory ``bytes`` or raw JSON/NDJSON ``str`` payload and return all
    findings."""
    return Validator(rules=rules).validate_bytes(data, format=format, limits=limits)


def validate_document(
    doc: ValidatableDocument,
    *,
    rules: Sequence[Rule] | None = None,
) -> list[Finding]:
    """Validate an in-memory ATIF v1 or v2 document and return all findings."""
    return Validator(rules=rules).validate_document(doc)


__all__ = [
    "Rule",
    "TrajectoryState",
    "ValidatableDocument",
    "ValidationContext",
    "ValidationSource",
    "Validator",
    "default_rules",
    "validate",
    "validate_bytes",
    "validate_document",
]
